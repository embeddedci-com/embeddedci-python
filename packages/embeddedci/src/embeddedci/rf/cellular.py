"""Preview of the RF agent's NB-IoT and single-channel SDR endpoints."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import time
from typing import Literal

from .client import RF, RFError, LeaseError, WaitTimeout, _id, _ms, _one
from .measurement import sc16_power


class UnsupportedCapability(RFError):
    """The selected radio does not offer this operation."""


class AttachRejected(RFError):
    def __init__(self, device: CellDevice):
        self.device = device
        self.cause = device.cause
        self.reason = device.reason
        detail = f"cause {device.cause}" if device.cause is not None else device.reason
        super().__init__(f"attach rejected for {device.device}, {detail}",
                         "attach_rejected", device.raw)


@dataclass(frozen=True)
class CellDevice:
    device: str
    state: str
    authenticated: bool
    ipv4: str | None
    apn: str | None
    bearer: int | None
    cause: int | None
    raw: dict = field(repr=False)

    @property
    def reason(self) -> str | None:
        return self.raw.get("reason")


@dataclass(frozen=True)
class Datagram:
    device: str
    source_ip: str
    destination_ip: str
    source_port: int
    destination_port: int
    seq: int
    payload: bytes = field(repr=False)


@dataclass(frozen=True)
class IQCapture:
    center_hz: int
    sample_rate_hz: int
    samples: int
    full_scale: int
    simulated: bool
    iq: bytes = field(repr=False)

    def spectrum(self) -> tuple[list[float], list[float]]:
        """Return frequencies in Hz and rectangular-window bin magnitudes in dBFS.

        Requires NumPy. A zero bin has negative infinite magnitude.
        """
        import numpy as np
        pairs = np.frombuffer(self.iq, dtype="<i2").reshape(-1, 2)
        iq = (pairs[:, 0] + 1j * pairs[:, 1]) / self.full_scale
        bins = np.fft.fftshift(np.fft.fft(iq)) / self.samples
        offsets = np.fft.fftshift(np.fft.fftfreq(self.samples, 1 / self.sample_rate_hz))
        with np.errstate(divide="ignore"):
            return (offsets + self.center_hz).tolist(), (20 * np.log10(np.abs(bins))).tolist()

    def measure_power(self) -> dict:
        return sc16_power(self.iq, full_scale=self.full_scale)


class _Radio:
    def __init__(self, rf: RF, radio: dict):
        self.rf = rf
        self.path = "/radios/" + _id(radio["id"])
        self.capabilities = frozenset(radio["capabilities"])

    def _require(self, name):
        if name not in self.capabilities:
            raise UnsupportedCapability(f"radio does not advertise {name}")


class NBIoT(_Radio):
    def cell(self, *, profile: str, backend: Literal["sim", "iq", "conducted"],
             timeout: float = 10) -> Cell:
        """Start a leased, scoped cell. IQ waits for a protocol outcome."""
        _ms(timeout)
        if backend not in ("sim", "iq", "conducted"):
            raise ValueError("select sim, iq or conducted explicitly")
        self._require("nbiot." + backend)
        if backend == "iq" and profile not in ("lab-echo", "lab-reject", "lab-bad-sim"):
            raise ValueError("expected lab-echo, lab-reject or lab-bad-sim")
        if backend == "sim" and profile not in ("lab-echo", "lab-reject"):
            raise ValueError("expected lab-echo or lab-reject")
        path = self.path + "/nbiot/cells"
        session = self.rf._call(path, {"backend": backend, "profile": _id(profile)}, timeout=timeout)
        if session.get("backend") != backend:
            raise RFError("unexpected cell backend")
        return Cell(self.rf, path, session)


class Cell:
    def __init__(self, rf, path, session):
        self.rf = rf
        self.id = _id(session["session"])
        self.path = path + "/" + self.id
        self.backend = session["backend"]
        self.cursor = session["cursor"]
        self._lease = rf._lease
        self._closed = False

    def _check(self):
        if self._closed or not self._lease or self.rf._lease != self._lease:
            raise LeaseError("cell no longer belongs to this lease")

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, exc_type, *_):
        try:
            self.close()
        except RFError:
            if exc_type is None:
                raise

    def close(self) -> None:
        if not self._closed:
            self._check()
            self.rf._call(self.path, method="DELETE")
            self._closed = True

    def status(self) -> dict:
        self._check()
        return self.rf._call(self.path)

    def devices(self) -> list[CellDevice]:
        return self._devices(self.status())

    @staticmethod
    def _devices(status):
        return [CellDevice(d["device"], d["state"], d["authenticated"], d.get("ipv4"),
                           d.get("apn"), d.get("bearer"), d.get("cause"), d)
                for d in status["devices"]]

    def events(self) -> list[dict]:
        """Read this session's lifecycle history from its initial cursor."""
        self._check()
        cursor = self.cursor
        result = []
        while True:
            page = self.rf.events(cursor)
            result.extend(e for e in page["events"] if e["topic"] == "nbiot"
                          and e["data"].get("session") == self.id)
            if len(page["events"]) < 100:
                return result
            cursor = page["next_after"]

    def wait_for(self, event: str, *, timeout: float = 10) -> dict:
        """Find a lifecycle event since this session began, including fast attaches."""
        _id(event)
        cursor = self.cursor

        def read(remaining):
            nonlocal cursor
            page = self.rf._call(f"/events?after={cursor}&limit=100", timeout=remaining)
            cursor = page["next_after"]
            return next((e for e in page["events"] if e["topic"] == "nbiot"
                         and e["data"].get("session") == self.id
                         and e["data"]["type"] == event), None)

        return self._poll(timeout, read)

    def _poll(self, timeout, read):
        _ms(timeout)
        deadline = time.monotonic() + timeout
        while True:
            self._check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WaitTimeout("cell operation timed out", "timeout")
            value = read(remaining)
            if value is not None:
                return value
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))

    def _wait(self, device, state, timeout):
        _id(device)

        def read(remaining):
            for d in self._devices(self.rf._call(self.path, timeout=remaining)):
                if d.device == device:
                    if d.state == state:
                        return d
                    if state == "attached" and d.state == "rejected":
                        raise AttachRejected(d)
            return None

        return self._poll(timeout, read)

    def wait_attached(self, *, device: str, timeout: float = 10) -> CellDevice:
        return self._wait(device, "attached", timeout)

    def wait_detached(self, *, device: str, timeout: float = 10) -> CellDevice:
        return self._wait(device, "detached", timeout)

    def wait_rejected(self, *, device: str, timeout: float = 10) -> CellDevice:
        return self._wait(device, "rejected", timeout)

    def disconnect(self, *, device: str) -> None:
        self._check()
        self.rf._call(self.path + "/disconnect", {"device": _id(device)})

    def _send(self, route, device, payload, port):
        self._check()
        if not isinstance(payload, bytes) or len(payload) > 512 or type(port) is not int or port != 7:
            raise ValueError("expected up to 512 bytes and lab port 7")
        return self.rf._call(self.path + route, {"device": _id(device), "port": port,
                             "payload": base64.b64encode(payload).decode("ascii")},
                             timeout=90 if self.backend == "iq" else None)["sent"]

    def simulate_udp(self, *, device: str, payload: bytes, port: int = 7) -> int:
        """Inject an uplink from the synthetic UE."""
        if self.backend not in ("sim", "iq"):
            raise UnsupportedCapability("simulation only")
        return self._send("/sim/send", device, payload, port)

    def send_udp(self, *, device: str, payload: bytes, port: int = 7) -> int:
        """Queue a downlink from the lab gateway."""
        return self._send("/udp/send", device, payload, port)

    def recv_udp(self, *, device: str, port: int = 7, timeout: float = 5,
                 direction: Literal["uplink", "echo", "downlink"] = "uplink") -> Datagram:
        if type(port) is not int or port != 7 or direction not in ("uplink", "echo", "downlink"):
            raise ValueError("invalid lab port or direction")
        if direction != "uplink" and self.backend not in ("sim", "iq"):
            raise UnsupportedCapability("only a simulated UE reports delivery")
        query = {"device": _id(device), "port": port, "direction": direction}

        def read(remaining):
            packet = self.rf._call(self.path + "/udp/receive", query, timeout=remaining)["packet"]
            if packet is not None:
                return Datagram(**dict(packet, payload=base64.b64decode(packet["payload"], validate=True)))

        return self._poll(timeout, read)

    def wait_echo(self, *, device: str, timeout: float = 5) -> Datagram:
        return self.recv_udp(device=device, direction="echo", timeout=timeout)


class SDR(_Radio):
    def images(self) -> list[dict]:
        self._require("sdr.images")
        return self.rf._call(self.path + "/sdr/images")["images"]

    def image(self) -> dict:
        return _one([i for i in self.images() if i["active"]])

    def capture(self, *, center_hz: int, sample_rate_hz: int, samples: int,
                timeout: float = 5) -> IQCapture:
        self._require("sdr.capture")
        _ms(timeout)
        for value, limit in ((center_hz, 6_000_000_000), (sample_rate_hz, 61_440_000), (samples, 65536)):
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError(f"expected an integer in 1..{limit}")
        data = self.rf._call(self.path + "/sdr/capture",
                             dict(center_hz=center_hz, sample_rate_hz=sample_rate_hz, samples=samples),
                             timeout=timeout)
        iq = base64.b64decode(data["iq"], validate=True)
        if len(iq) != 4 * samples or data["samples"] != samples:
            raise RFError("incomplete SC16 capture")
        return IQCapture(**dict(data, iq=iq))
