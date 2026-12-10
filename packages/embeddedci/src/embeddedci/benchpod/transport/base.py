"""Transport abstraction shared by all BenchPod backends.

A :class:`Transport` exposes the high-level operations every BenchPod backend
must provide. The concrete TCP, serial and cloud transports additionally offer
raw JSON access — ``command`` (one reply), ``samples`` (a chunked sample array)
and ``stream_chunks`` (every chunk object) — which the client builds most
operations on. :class:`RawLink` is the bidirectional byte stream that
``dap_start``/``uart_proxy_start`` hand back.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Mapping, Optional, Protocol, runtime_checkable


#: Commands that only read (or whose repeat changes nothing), so a transport may send one again
#: when the connection dropped before any reply byte: the pod may or may not have seen the first
#: copy. Everything else (every command that drives hardware, uploads, starts or stops something)
#: is sent once; a lost connection then raises an error that says the command may have run.
RESEND_SAFE_CMDS = frozenset({
    "status", "ping", "identity_public", "diag", "target_status", "power_status", "sensor_status",
    "can_status", "i2c_status", "cloud_status", "wiring_list", "wiring_get", "capture_read",
    "lan_clients"})
#: The ``sequence`` ops that are safe to repeat: ``run``, ``abort`` and anything new are not.
#: ``compile`` is an upload by offset (it drives no hardware and a repeated chunk is the same chunk).
RESEND_SAFE_SEQUENCE_OPS = frozenset({"status", "result", "compile"})


def resend_safe(req: Mapping[str, Any]) -> bool:
    """True when sending ``req`` twice is harmless (see :data:`RESEND_SAFE_CMDS`)."""
    cmd = req.get("cmd")
    if cmd == "sequence":
        return req.get("op") in RESEND_SAFE_SEQUENCE_OPS
    return cmd in RESEND_SAFE_CMDS


def request_timeout(req: Mapping[str, Any], base: float) -> float:
    """How long to wait for the reply to ``req``: ``base`` plus the time the pod spends on
    purpose before it answers (a blocking power profile's duration, a trigger's timeout or
    ``sensor_la``'s wait for bus traffic, the
    ``dap_start`` wait for the target, a reset pulse). A fixed timeout would end a 60 s
    ``measure_power`` after 30 s."""
    extra_ms = 0.0
    keys = ["trigger_timeout_ms", "pulse_ms"]
    if req.get("cmd") == "power_profile":
        keys.append("duration_ms")
    if req.get("cmd") == "dap_start":
        keys.append("wait_ms")
    if req.get("cmd") == "sensor_la" or (req.get("cmd") == "usb_hid" and req.get("read")):
        keys.append("timeout_ms")
    if req.get("cmd") == "sequence" and req.get("op") == "run" and not req.get("async"):
        t = req.get("timeout_s")     # a sync run answers when the body is done (the pod's limit: 60 s)
        extra_ms += 1000.0 * (float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0 else 60.0)
    for key in keys:
        v = req.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            extra_ms += float(v)
    return base + extra_ms / 1000.0


@runtime_checkable
class RawLink(Protocol):
    """A raw, bidirectional byte stream (length-framed CMSIS-DAP during a flash).

    ``read`` blocks until at least one byte is available and returns ``b""``
    only when the stream has ended (EOF) or been closed. A link that ended because of an error
    (a reset connection, a dropped tunnel) sets ``error`` to that exception (optional attribute;
    ``None`` or absent after a clean end). ``close`` returns the
    pod to a safe state (TCP: closes the socket; serial: sends the ``Q`` quit
    byte) and unblocks any in-flight ``read``.
    """

    def read(self, n: int) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def close(self) -> None: ...


class Transport(ABC):
    """Backend that can talk to a BenchPod."""

    @abstractmethod
    def status(self) -> Any:
        """Return the pod's status report (a dict)."""

    @abstractmethod
    def target_power(self, efuse: int, on: bool, delay_ms: int = 0) -> None:
        """Enable (``on=True``) or disable a target-power eFuse (1 or 2).

        ``delay_ms`` > 0 schedules the change to fire later (pod-side), so the
        connection can move on to e.g. UART capture meanwhile.
        """

    def dap_start(self, swclk: Optional[int] = None, swdio: Optional[int] = None,
                  packet_size: Optional[int] = None, packet_count: Optional[int] = None,
                  wait_ms: Optional[int] = None, *, tck: Optional[int] = None,
                  tms: Optional[int] = None, tdi: Optional[int] = None, tdo: Optional[int] = None,
                  trst: Optional[int] = None, port: Optional[str] = None) -> RawLink:
        """Arm the SWD engine and return a raw link carrying length-framed
        CMSIS-DAP packets — the batched flash path that OpenOCD's cmsis-dap TCP
        backend drives (see :mod:`embeddedci.benchpod.flash`). This is the only
        SWD flash path; not every backend implements it.

        ``packet_size`` / ``packet_count`` ask the pod to advertise larger CMSIS-DAP packets
        and several in flight (firmware that predates them ignores the fields and stays at
        256 x 1; OpenOCD reads what the pod advertises either way). ``wait_ms`` makes the pod
        wait (up to that long) for the target to answer SWD before it acks, for a target whose
        rail was just switched on.

        JTAG (firmware feature ``jtag``): ``tck``, ``tms``, ``tdi`` and ``tdo`` (and optionally
        ``trst``) are LA channels; pass them with or instead of ``swclk``/``swdio`` (give at least
        one complete set). ``port="jtag"`` arms JTAG first when both sets are given (the default is
        SWD); it only matters then.

        Target reset is not a parameter: since pod rev3 the pod drives NRST from
        its own pin (DUT header J1 pin 22) whenever CMSIS-DAP asks, so there is
        no LA channel to hand over."""
        raise NotImplementedError(
            f"{type(self).__name__} does not support CMSIS-DAP (dap_start)"
        )

    @abstractmethod
    def uart_proxy_start(self, rx: Optional[int], tx: Optional[int], baud: int, parity: str = "none",
                         stop_bits: int = 1, half_duplex: bool = False,
                         entry: Any = None, de: Optional[int] = None,
                         de_active_low: bool = False, port: Optional[str] = None,
                         dtr: bool = True, rts: bool = True,
                         data_bits: Optional[int] = None) -> RawLink:
        """Enter transparent UART-proxy mode and return the raw byte link.

        ``rx``/``tx`` are LA channels: ``rx`` is sampled (wire the DUT's TX
        here), ``tx`` is driven (wire the DUT's RX here). ``parity`` (``"none"``,
        ``"even"``, ``"odd"``) and ``stop_bits`` (1, 2) set the frame format; only
        8N1 is sent as before (older firmware knows nothing else). ``half_duplex`` (one
        wire, ``rx == tx``) and ``entry`` (a :class:`~embeddedci.benchpod.uart.UartEntry`) are
        sent only when set (gateware v57), like ``de`` (an RS-485 transceiver's DE on that LA
        channel, driven by the pod) and ``de_active_low`` (gateware v58). The returned
        link carries raw bytes; ``close()`` leaves the proxy.

        ``port="usb"`` (firmware 4.0.3+, feature ``uart_usb``) carries the serial port of the board
        the pod hosts instead of LA channels: ``rx`` and ``tx`` are then ``None``, and ``dtr``,
        ``rts`` and ``data_bits`` (the control lines and frame) apply. They are sent only for it.
        """

    @abstractmethod
    def close(self) -> None:
        """Release any held resources (sockets, serial port)."""

    def ping(self) -> Any:
        """Lightweight reachability check. Defaults to :meth:`status`."""
        return self.status()

    def __enter__(self) -> "Transport":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
