"""Test fixtures: a fake transport behind a real BenchPod, and a helper that calls tools the way an
MCP client does — through FastMCP's argument validation, error mapping and result conversion."""

from __future__ import annotations

import base64
import json
import math
import os
from typing import Any, Dict, Iterator, List, Optional, Tuple

import anyio
import pytest

from embeddedci.benchpod import Wiring, BenchPod
from embeddedci.benchpod.constants import PULL_TABLE
from embeddedci.benchpod.errors import FirmwareError, firmware_error
from embeddedci.benchpod.transport.base import Transport

import embeddedci_mcp.session as session_mod
from embeddedci_mcp.server import mcp
from embeddedci_mcp.session import SESSION


def pytest_configure(config):
    # test_e2e_mcp.py loads the SDK e2e suite's e2e_bench.py, which defines the bench_needs marks
    # that suite uses; registered here too so loading it does not warn.
    config.addinivalue_line("markers", "bench_needs(*names): SDK e2e bench resources (e2e_bench.py)")


class FakeRawLink:
    """A bounded byte stream: yields ``data`` once, then EOF (``b""``)."""

    def __init__(self, data: bytes = b"") -> None:
        self._buf = bytearray(data)
        self.written = bytearray()
        self.closed = False

    def read(self, n: int) -> bytes:
        if self.closed or not self._buf:
            return b""
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        return chunk

    def write(self, data: bytes) -> int:
        self.written += data
        return len(data)

    def close(self) -> None:
        self.closed = True


def sine_counts(n: int, *, rate_hz: float = 100_000.0, freq_hz: float = 1000.0) -> List[int]:
    """Raw ADC counts that the stm32h563 affine model scales to 2.5 V ± 1 V at ``freq_hz``."""
    return [int(63052 + 996 * math.sin(2 * math.pi * freq_hz * i / rate_hz)) for i in range(n)]


class FakeTransport(Transport):
    """In-memory pod answering the JSON-command and streaming surface the SDK uses."""

    def __init__(self) -> None:
        self.power: Dict[int, bool] = {}
        self.calls: List[tuple] = []
        self.requests: List[dict] = []
        self.uploads: List[dict] = []
        self.uart_data = b"boot\r\nAPP_OK\r\n"
        self.uart_links: List[FakeRawLink] = []
        #: Emulated sensor instances (instance -> state) and upload buffers, as the firmware keeps them.
        self.sensors: Dict[str, Dict[str, Any]] = {}
        self._uploads: Dict[str, bytes] = {}
        self.stimulus: Dict[str, Any] = {"loaded": False, "running": False}
        self.la_mv = 0
        self.reset_asserted = False
        self.can_rx: List[dict] = []
        self.rules = 0
        #: Running gateware image (0 = loop, 1 = deep replay); None = a pod without switchable images.
        self.image = None
        #: Capabilities the pod reports; drop entries to test a pod without a feature.
        self.caps = ["signal", "la", "uart", "dac", "dac_replay", "dac_cotrig",
                     "la_pins", "gpio_read", "capture_trigger", "power_profile", "calibrate",
                     "cal_dmm", "current_out", "sensors"]
        #: The pod's stored `current_in` calibration (the `calibrate` command).
        self.current_in_calibrated = False
        self.current_in_offset_uv = 0
        #: DMM parts: the DAC lines by path and the ADC gains by source (ppm).
        self.dac_lines: Dict[str, Any] = {}
        self.adc_gains: Dict[str, int] = {}
        # -- LA pin ownership (the firmware's table): function, gpio mode and commanded level.
        self.function: Dict[int, str] = {la: "none" for la in range(1, 15)}
        self.mode: Dict[int, Any] = {la: None for la in range(1, 15)}
        self.level: Dict[int, Any] = {la: None for la in range(1, 15)}
        self.pull_on: Dict[int, bool] = {la: False for la in range(1, 9)}
        #: Levels the "DUT" drives on channels the pod is not driving (bitmask, bit la-1).
        self.inputs = 0
        #: Set to a firmware message to make the next streamed capture / power profile fail with it.
        self.error: Any = None
        self.power_profile_running = False
        #: The I2C master session (i2c_start) and the DUT directions (la_dir).
        self.i2c: Optional[Dict[str, Any]] = None
        self.spi: Optional[Dict[str, Any]] = None
        self.dirs: Dict[int, str] = {}
        self.power_efuse = 1
        self.uart_frames: List[Tuple[str, int]] = []   # (parity, stop_bits) per uart_proxy_start
        self.uart_usb: List[Dict[str, Any]] = []       # uart_proxy_start on the USB serial port
        self.uart_gaps: List[Any] = []
        self.uart_lines: List[Tuple[int, int, bool, Any]] = []   # (rx, tx, half_duplex, entry)
        self.uart_des: List[Tuple[Any, bool]] = []               # (de, de_active_low)
        #: The bin-averaged trace a power_profile reply carries (µA / mV, µs since the start).
        self.power_samples: Dict[str, Any] = {
            "t_us": [0, 250_000, 500_000, 750_000],
            "current_ua": [40_000, 180_000, 50_000, 48_000],
            "bus_mv": [5010, 4990, 5000, 5005]}
        #: The statistics its last chunk carries (µA / mV / µJ / µC, as the firmware sends them).
        self.power_stats: Dict[str, Any] = {
            "sample_rate_hz": 364.0, "adc_sample_rate_hz": 950.0, "n": 950, "duration_ms": 1000, "avg_ua": 52_000, "min_ua": 40_000,
            "peak_ua": 180_000, "avg_mv": 5010, "min_mv": 4990, "max_mv": 5030,
            "energy_uj": 260_500, "charge_uc": 52_000, "fault": False, "truncated": False}

    # -- Transport ABC --
    def status(self) -> Any:
        """A firmware 4.0 status: the features table decides from ``gateware``, ``fpga_image``
        and the facts. :attr:`caps` names the gateware-gated features the test wants (the
        gateware follows them) and the facts (``nrst_pin``)."""
        caps = set(self.caps)
        gw = 55
        for name, need in (("uart_frame", 56), ("uart_hd", 57), ("uart_de", 58)):
            if name in caps:
                gw = need
        if "gpio_read" not in caps:
            gw = 34
        image = {0: "loop", 1: "deep"}.get(self.image, "unknown") if self.image is not None else "unknown"
        return {"version": getattr(self, "version", "4.0.0"), "board": "stm32h563", "adc_bits": 16,
                "adc_fullscale_mv": 4096, "api": 2, "min_client_api": 2,
                "features_rev": getattr(self, "features_rev", 10),
                "gateware": getattr(self, "gateware", None) or gw, "fpga_image": image,
                "nrst_pin": "nrst_pin" in caps, "hw": (["supply_3v3_1v8"] if self.switched is not None else []) + (["vref_out"] if self.vref_pod else []), "analog": getattr(self, "analog", True)}

    def ping(self) -> Any:
        return "pong"

    def target_power(self, efuse: int, on: bool, delay_ms: int = 0) -> None:
        self.power[efuse] = on
        self.calls.append(("target_power", efuse, on, delay_ms))

    def dap_start(self, swclk: int, swdio: int):
        return FakeRawLink()

    def uart_proxy_start(self, rx: int, tx: int, baud: int, parity: str = "none", stop_bits: int = 1,
                         half_duplex: bool = False, entry: Any = None, de: Any = None,
                         de_active_low: bool = False, port: Any = None, dtr: bool = True,
                         rts: bool = True, data_bits: Any = None, tx_gap_us: Any = None):
        if port is not None:     # the board's USB serial port: no LA channel is involved
            self.uart_usb.append({"rx": rx, "tx": tx, "baud": baud, "port": port, "parity": parity,
                                  "stop_bits": stop_bits, "dtr": dtr, "rts": rts})
            link = FakeRawLink(self.uart_data)
            self.uart_links.append(link)
            return link
        self.uart_frames.append((parity, stop_bits))
        self.uart_des.append((de, de_active_low))
        self.uart_lines.append((rx, tx, half_duplex, entry))
        self.uart_gaps.append(tx_gap_us)
        for la, fn in list(self.function.items()):  # a new proxy replaces the previous one
            if fn in ("uart_rx", "uart_tx", "uart_hd"):
                self.function[la] = "none"
        for la in (rx, tx):
            if self.function[la] != "none":
                raise self._conflict(la, "uart_proxy_start")
        if half_duplex:
            self.function[rx] = "uart_hd"
        else:
            self.function[rx], self.function[tx] = "uart_rx", "uart_tx"
        link = FakeRawLink(self.uart_data)
        self.uart_links.append(link)
        return link

    def close(self) -> None:
        self.calls.append(("close",))

    # -- JSON commands --
    def command(self, req: dict) -> Any:
        self.requests.append(req)
        cmd = req["cmd"]
        self.calls.append(("command", cmd))
        handler = getattr(self, f"_cmd_{cmd}", None)
        return handler(req) if handler else {}

    def _cmd_status(self, req):
        return self.status()

    #: A fake BenchPod v4 with pin 21 from the DUT (set to True; features_rev 28 and the hw fact vref_out).
    vref_pod = False
    vref_dut = False

    def _cmd_la_voltage(self, req):
        if "mv" in req:
            self.la_mv = req["mv"]
        if req.get("vref") in ("pod", "dut"):
            self.vref_dut = req["vref"] == "dut"
        out = {"mv": self.la_mv, "st": 1, "readback_mv": self.la_mv}
        if self.vref_pod:
            out["vref_out"] = ({"source": "dut", "set_mv": 0, "mv": 3280, "state": "ok", "up": True} if self.vref_dut else
                               {"source": "bank", "set_mv": self.la_mv, "mv": self.la_mv, "state": "ok", "up": True})
        return out

    def _cmd_target_status(self, req):
        return {"efuse1": {"enabled": int(self.power.get(1, False)), "fault": 0, "valid": 1},
                "efuse2": {"enabled": 0, "fault": 1, "valid": 1}, "status_supported": True,
                "supplies": {
                    "5v": {"enabled": int(self.power.get(1, False)), "fault": 0, "valid": 1},
                    "external": {"enabled": 0, "fault": 1, "valid": 1},
                    **({k: {"enabled": v} for k, v in self.switched.items()} if self.switched is not None else {})}}

    #: Set to {"3v3": False, "1v8": False} to fake a BenchPod v4 with the switched 3.3 V and 1.8 V supplies. As in the
    #: firmware, only one may be switched on, unless the pod's active profile enables both (allow_both).
    switched = None
    allow_both = False

    def _cmd_target_power(self, req):
        if "supply" in req and self.switched is not None:
            other = {"3v3": "1v8", "1v8": "3v3"}.get(req["supply"])
            if req["enabled"] and other and not self.allow_both and self.switched[other] and not self.switched[req["supply"]]:
                raise firmware_error("", cmd="target_power", code="BP0122", values={"supply": req["supply"], "other": other})
            self.switched[req["supply"]] = req["enabled"]
        return {"supply": req.get("supply"), "enabled": req["enabled"]}

    #: Set to a pod reading to fake a board with the pod's own current monitor.
    pod_power = None

    def _cmd_power_status(self, req):
        r = {"internal": {"ok": True, "bus_mv": 5010, "current_ua": 42000},
             "external": {"ok": False, "bus_mv": 0, "current_ua": 0}}
        if self.pod_power is not None:
            r["pod"] = self.pod_power
        return r

    def _cmd_nrst(self, req):
        if "assert" in req:
            self.reset_asserted = bool(req["assert"])
        return {"supported": True, "asserted": self.reset_asserted}

    def _upload(self, req, key):
        buf = self._uploads.get(key, b"") if req["offset"] else b""
        if req["offset"] != len(buf):
            raise FirmwareError(f"chunk at offset {req['offset']}, expected {len(buf)}", cmd=req["cmd"])
        buf += base64.b64decode(req["data_b64"])
        self._uploads[key] = buf
        return json.loads(buf) if len(buf) >= req["total"] else None

    def _cmd_sensor_define(self, req):
        doc = self._upload(req, req["instance"])
        if doc is None:
            return {"instance": req["instance"], "received": len(self._uploads[req["instance"]])}
        regs = doc.get("registers") or []
        bad = next((r for r in regs if isinstance(r, dict) and "bogus" in str(r.get("u8", ""))), None)
        if bad is not None:
            raise FirmwareError("invalid definition: registers[0].u8: unknown name 'bogus' at 0",
                                cmd="sensor_define")
        info = {"instance": req["instance"], "kind": doc["kind"], "name": doc["name"],
                "label": doc.get("label", ""), "program_bytes": 512, "params": doc.get("params", [])}
        if not req.get("dry_run"):
            self.sensors[req["instance"]] = {
                **info, "running": False,
                "values": {p["key"]: p.get("default", 0) for p in doc.get("params", [])}}
        return info

    def _cmd_sensor_start(self, req):
        st = self.sensors[req["instance"]]
        st.update(running=True, pins=req["pins"], faults=[], slot="i2c0",
                  bus={"writes": 3, "transfers": None, "log_lost": 0})
        st["values"].update(req.get("values", {}))
        return {"instance": req["instance"], "slot": "i2c0", "image": "emulation",
                "image_loaded": True, "unavailable": ["dac_control_loop", "deep_replay"]}

    def _cmd_sensor_set(self, req):
        st = self._sensor(req)
        st["values"].update(req["values"])
        return {"instance": req["instance"], "values": req["values"]}

    def _sensor(self, req):
        if req["instance"] not in self.sensors:
            raise firmware_error("", cmd=req["cmd"], code="BP0055", values={"instance": req["instance"]})
        return self.sensors[req["instance"]]

    def _cmd_sensor_fault(self, req):
        self._sensor(req)["faults"].append({"type": req["type"], "left_s": req.get("duration_s")})
        return {"instance": req["instance"], "fault": req["type"]}

    def _cmd_sensor_fault_clear(self, req):
        self.sensors[req["instance"]]["faults"] = []
        return {"instance": req["instance"], "faults": []}

    def _cmd_sensor_stimulus(self, req):
        doc = self._upload(req, "_stimulus")
        if doc is None:
            return {"received": len(self._uploads["_stimulus"])}
        self.stimulus = {"loaded": True, "running": False, "name": doc["name"]}
        return {"name": doc["name"], "signals": len(doc.get("signals") or {})}

    def _cmd_sensor_stimulus_start(self, req):
        self.stimulus.update(running=True, t_s=req.get("at_s", 0))
        return dict(self.stimulus)

    def _cmd_sensor_stimulus_stop(self, req):
        self.stimulus["running"] = False
        return dict(self.stimulus)

    def _cmd_sensor_stop(self, req):
        if req.get("all"):
            names = list(self.sensors)
            self.sensors.clear()
        else:
            self._sensor(req)
            names = [req["instance"]]
            self.sensors.pop(req["instance"])
        return {"stopped": names}

    def _cmd_sensor_status(self, req):
        # One instance per page, so the tools read every page.
        items = [dict(v, instance=k) for k, v in self.sensors.items()]
        first = int(req.get("first", 0))
        out = {"image": "emulation", "stimulus": dict(self.stimulus), "instances": items[first:first + 1]}
        if first + 1 < len(items):
            out["next"] = first + 1
        return out

    def _cmd_sensor_regs(self, req):
        self._sensor(req)
        n = int(req["len"])
        return {"instance": req["instance"], "start": req["start"], "len": n,
                "data_b64": base64.b64encode(bytes(range(n))).decode()}

    def _cmd_la_step(self, req):
        return {"la": req["la"], "steps": req["steps"], "delay_us": req["delay_us"],
                "status": "started"}

    def _cmd_la_pull(self, req):
        if "la" not in req:
            return {"la_pullup_mask": 3, "pullups_available": True}
        la = req["la"]
        hw = PULL_TABLE.get(la)
        want = req.get("pull")
        if want in ("up", "down") and (not hw or want not in hw.dirs):
            from embeddedci.benchpod.errors import firmware_error
            raise firmware_error("", cmd="la_pull", code="BP0024" if hw else "BP0023",
                                 values={"la": la, "want": want, "have": hw.default if hw else ""})
        if want is not None:
            self.pull_on[la] = want != "off"
        on = self.pull_on.get(la, False)
        return {"la": la, "state": (hw.default if on else "off") if hw else "off",
                "dirs": list(hw.dirs) if hw else [], "pullups_available": True}

    # -- LA pin ownership + GPIO (the firmware's la_pins / gpio contract) --
    def _conflict(self, la: int, cmd: str) -> FirmwareError:
        """The firmware's BP0031 (la_pin_in_use): a code and args, no text."""
        fn = self.function[la]
        return firmware_error("", cmd=cmd, code="BP0031",
                              values={"la": la, "owner": fn, "function": fn, "instance": ""})

    def _pin(self, la: int) -> Dict[str, Any]:
        pull = None
        if la in PULL_TABLE:
            pull = {"dir": PULL_TABLE[la].default, "ohms": PULL_TABLE[la].ohms,
                    "on": self.pull_on[la]}
        e = {"la": la, "function": self.function[la], "gpio": self.mode[la],
             "level": self.level[la], "pull": pull}
        if self.dirs.get(la, "unknown") != "unknown":
            e["dir"] = self.dirs[la]
        return e

    # -- bus master (i2c_*, spi_start, la_dir) --
    def _cmd_i2c_start(self, req):
        if self.i2c is not None:
            raise firmware_error("", cmd="i2c_start", code="BP0003")
        self.i2c = req
        self.function[req["sda"]], self.function[req["scl"]] = "i2cm_sda", "i2cm_scl"
        return {"sda": req["sda"], "scl": req["scl"], "clock_hz": req["clock_hz"], "pullups": req["pullups"]}

    def _cmd_i2c_stop(self, req):
        if self.i2c is not None:
            self.function[self.i2c["sda"]] = self.function[self.i2c["scl"]] = "none"
        self.i2c = None
        return "i2c stopped"

    def _i2c_xfer(self, addr, write, read):
        if self.i2c is None:
            raise firmware_error("", cmd="i2c_xfer", code="BP0062")
        if addr == 0x20:  # a TCA9555 expander: input 0-1, output 2-3, polarity 4-5, config 6-7
            if not hasattr(self, "tca"):
                self.tca, self.tca_ptr, self.tca_in = [0, 0, 0, 0, 0, 0, 0xFF, 0xFF], 0, 0
            data = base64.urlsafe_b64decode(write + "=" * (-len(write) % 4)) if write else b""
            if data:
                self.tca_ptr = data[0]
                for b in data[1:]:
                    self.tca[self.tca_ptr] = b
                    self.tca_ptr ^= 1
            out = []
            for _ in range(read):
                p = self.tca_ptr
                if p < 2:
                    cfg = self.tca[6 + p]
                    out.append((self.tca[2 + p] & ~cfg | (self.tca_in >> 8 * p) & cfg) & 0xFF)
                else:
                    out.append(self.tca[p])
                self.tca_ptr ^= 1
            rx = base64.urlsafe_b64encode(bytes(out)).decode().rstrip("=")
            return {"addr": addr, "ack": True, "rx": rx}
        if addr == 0x40:  # an INA226 across a 10 ohm shunt: 1 uA, 3.3 V
            if not hasattr(self, "ina"):
                self.ina, self.ina_ptr = {0xFE: 0x5449, 0xFF: 0x2260, 1: 4, 2: 2640}, 0
            data = base64.urlsafe_b64decode(write + "=" * (-len(write) % 4)) if write else b""
            if data:
                self.ina_ptr = data[0]
                if len(data) == 3:
                    self.ina[self.ina_ptr] = int.from_bytes(data[1:], "big")
            out = b""
            while len(out) < read:
                out += self.ina.get(self.ina_ptr, 0).to_bytes(2, "big")
                self.ina_ptr += 1
            rx = base64.urlsafe_b64encode(out[:read]).decode().rstrip("=")
            return {"addr": addr, "ack": True, "rx": rx}
        if addr != 0x76:
            return {"addr": addr, "ack": False, "nack_at": 0, "rx": ""}
        rx = base64.urlsafe_b64encode(bytes([0x58] * read)).decode().rstrip("=")
        return {"addr": addr, "ack": True, "rx": rx}

    def _cmd_i2c_xfer(self, req):
        return self._i2c_xfer(req["addr"], req.get("write", ""), req.get("read", 0))

    def _cmd_i2c_scan(self, req):
        if self.i2c is None:
            raise firmware_error("", cmd="i2c_scan", code="BP0062")
        return {"from": req.get("from", 8), "to": req.get("to", 119), "found": [0x76]}

    def _cmd_spi_start(self, req):
        self.spi = req
        return {k: req[k] for k in ("sck", "mosi", "miso", "cs", "clock_hz", "mode")}

    def _cmd_spi_xfer(self, req):
        return {"rx": req["tx"], "cs": "released"}

    def _cmd_spi_stop(self, req):
        self.spi = None
        return "spi stopped"

    def _cmd_la_dir(self, req):
        if "la" not in req:
            return {"pins": [self._pin(la) for la in range(1, 15)]}
        raw = req["la"]
        las = list(range(1, 15)) if raw == "all" else (raw if isinstance(raw, list) else [raw])
        for la in las:
            self.dirs[la] = req["dir"]
        return {"pins": [self._pin(la) for la in las]}

    def _levels(self) -> int:
        mask = self.inputs
        for la in range(1, 15):
            if self.mode[la] in ("output", "open_drain") and self.level[la] is not None:
                mask = (mask & ~(1 << (la - 1))) | (self.level[la] << (la - 1))
        return mask

    def _cmd_la_pins(self, req):
        return {"pins": [self._pin(la) for la in range(1, 15)], "levels": self._levels()}

    def _cmd_gpio(self, req):
        if "mode" not in req and "level" not in req:  # read live levels
            return {"levels": self._levels(), "pins": [self._pin(la) for la in range(1, 15)]}
        raw = req["la"]
        las = list(range(1, 15)) if raw == "all" else (raw if isinstance(raw, list) else [raw])
        mode = req.get("mode")
        if mode == "off":
            for la in las:
                if self.function[la] == "gpio":
                    self.function[la], self.mode[la], self.level[la] = "none", None, None
            return {"pins": [self._pin(la) for la in las]}
        if mode is not None:
            for la in las:  # validate everything before changing anything
                if self.function[la] not in ("none", "gpio"):
                    raise self._conflict(la, "gpio")
                if mode == "open_drain" and la in (7, 8) and self.pull_on[la]:
                    raise firmware_error("", cmd="gpio", code="BP0032", values={
                        "la": la, "ohms": "10k", "function": "gpio open_drain",
                        "reason": "a released line would read low"})
            for la in las:
                self.function[la], self.mode[la] = "gpio", mode
                self.level[la] = (None if mode == "input"
                                  else req.get("level", 1 if mode == "open_drain" else 0))
            return {"pins": [self._pin(la) for la in las]}
        for la in las:
            if self.mode[la] not in ("output", "open_drain"):
                raise firmware_error("", cmd="gpio", code="BP0036",
                                     values={"la": la, "function": self.function[la]})
            self.level[la] = req["level"]
        return {"pins": [self._pin(la) for la in las]}

    # -- power profile (start/status come through `command`; the result streams in chunks) --
    def _cmd_power_profile(self, req):
        if self.error:
            raise FirmwareError(self.error, cmd="power_profile")
        if req.get("action") == "status":
            return {"running": self.power_profile_running, "efuse": self.power_efuse,
                    "elapsed_ms": 100, "n": 95}
        self.power_profile_running = True
        self.power_efuse = int(req.get("efuse", 1))
        return {"started": True, "efuse": self.power_efuse, "sample_rate_hz": 950.0}

    def _cmd_analog_path(self, req):
        return {"path": req["path"], "u55": 3, "u58": 9}

    def _cmd_dac_out(self, req):
        has_v = "v" in req
        return ({"path": req["path"], "mv": int(round(req["v"] * 1000)), "code16": 32768}
                if has_v else {"path": req["path"]})

    def _cmd_current_out(self, req):
        rng = {"min_ua": 4016, "max_ua": 20078}
        if "ua" not in req:
            return rng
        if not 4000 <= req["ua"] <= 20078:
            raise FirmwareError(
                f"current_out: {req['ua']} uA is out of range. The output can do 4016 to 20078 uA: "
                "it cannot go below the 4 mA live zero or above the top of the DAC", cmd="current_out")
        code = max(0, round((req["ua"] - 4015.686) / 0.245098))
        return {"ua": round(4015.686 + 0.245098 * code), "code": code, **rng}

    adc_range_state = "normal"

    def _cmd_adc_range(self, req):
        # analog module v3r4 (firmware 3.9.5+): normal / low, and the self-test.
        if req.get("test"):
            self.adc_range_state = "normal"
            return {"points": [{"set_mv": 1000, "normal_mv": 1001, "low_mv": 999, "ok": True},
                               {"set_mv": 3500, "normal_mv": 3502, "low_mv": 3497, "ok": True}],
                    "pass": True, "range": "normal"}
        if "range" in req:
            self.adc_range_state = req["range"]
        low = self.adc_range_state == "low"
        return {"range": self.adc_range_state, "supported": True, "fullscale_mv": 5462 if low else 32856,
                "normal_fullscale_mv": 32856, "low_fullscale_mv": 5462,
                "adc_cal_a_uv": 10923784 if low else 65708158, "adc_cal_b_nv": -166687 if low else -1002644}

    def _cmd_adc_read(self, req):
        if "range" in req:
            self.adc_range_state = req["range"]
        reply = {"source": req.get("source", "ext"), "mv": 3301, "count": 63049, "span": 2}
        if "range" in req:
            reply.update({"range": self.adc_range_state, "fullscale_mv": 5462, "overrange": False})
        if reply["source"] == "current_in":
            reply["offset_mv"] = round(self.current_in_offset_uv / 1000)
            reply["ua"] = round(reply["mv"] * 1000 / 249)
            reply["sense_mohm"] = 249000
        return reply

    def _cmd_calibrate(self, req):
        measured = None
        clear = req.get("clear")
        if clear in ("dac", "adc", "offset"):
            if clear == "dac":
                self.dac_lines = {}
            elif clear == "adc":
                self.adc_gains = {}
            else:
                self.current_in_offset_uv, self.current_in_calibrated = 0, False
        elif clear:
            self.current_in_offset_uv = 0
            self.current_in_calibrated = False
            self.dac_lines, self.adc_gains = {}, {}
        elif "dac" in req:
            if self.error:
                raise FirmwareError(self.error, cmd="calibrate")
            self.dac_lines[req["dac"]] = {"a_uv": -609, "b_pv": 76249841, "offset_uv": -3127, "gain_ppm": -996,
                                          "_req": dict(req)}
        elif "adc" in req:
            self.adc_gains[req["adc"]] = 1850
            measured = {"v1_uv": 995900, "v2_uv": 3992900, "r1_uv": 994100, "r2_uv": 3985500, "residual_uv": 1200}
        elif "source" in req:
            if self.error:
                raise FirmwareError(self.error, cmd="calibrate")
            self.current_in_offset_uv = 4356
            self.current_in_calibrated = True
        reply = {"source": "current_in", "calibrated": self.current_in_calibrated,
                 "offset_mv": round(self.current_in_offset_uv / 1000), "offset_uv": self.current_in_offset_uv,
                 "a_uv": 65832397 - self.current_in_offset_uv, "b_nv": -1004471,
                 "dac": {p: ({k: v for k, v in self.dac_lines[p].items() if k != "_req"} if p in self.dac_lines else None)
                         for p in ("3v3", "5v", "12v")},
                 "adc_gain_ppm": {s: self.adc_gains.get(s) for s in ("cal1", "cal2", "ext")},
                 "dmm": bool(self.dac_lines or self.adc_gains)}
        if "source" in req:
            reply.update(count=65535, span=6, samples=512)
        if measured:
            reply["measured"] = measured
        return reply

    def _cmd_generate(self, req):
        return {"cotrig": bool(req.get("on_capture"))}

    def _cmd_fpga_image(self, req):
        if self.image is not None:
            self.image = req["image"]
        return {"image": req["image"], "version": 30, "features": 1 if req["image"] == 0 else 2}

    def _cmd_dac_control_loop(self, req):
        return {"armed": True, "k": req["k"], "vmin": req["vmin"], "vmax": req["vmax"],
                "tick_div": req["tick_div"], "curve_pts": 256, "source": req.get("source"),
                "input": req.get("input", 0), "step": req.get("step", 0)}

    def _cmd_dac_loop_input(self, req):
        return {"source": req.get("source", "fixed"), "input": req.get("input", 0),
                "step": req.get("step", 0), "code16": 1234}

    def _cmd_dac_loop_probe(self, req):
        return {"i": 64000, "in": 32768, "source": "fixed", "code16": 20000}

    def _cmd_can_fault(self, req):
        rules = self.__dict__.setdefault("can_faults", [])
        if req.get("clear"):
            rules.clear()
        elif req.get("remove"):
            rules[:] = [r for r in rules if (r["id"], r["ext"], r["action"]) !=
                        (req["id"], bool(req.get("ext", False)), req["action"])]
        else:
            rules.append({"id": req["id"], "ext": bool(req.get("ext", False)), "action": req["action"],
                          "byte": req.get("byte", 0), "xor": req.get("xor", 255), "left": req.get("count", 0) or None,
                          "matched": 0, "applied": 0})
        return {"rules": len(rules)}

    def _apply_can_fault(self, frame_id, ext, data):
        """The pod's fault rules on a frame it sends: the data to send, or None when it is skipped."""
        for r in self.__dict__.get("can_faults", []):
            if r["id"] != frame_id or r["ext"] != ext or r["left"] == 0:
                continue
            r["matched"] += 1
            r["applied"] += 1
            if r["left"]:
                r["left"] -= 1
            if r["action"] == "skip":
                return None
            data = list(data)
            if r["byte"] < len(data):
                data[r["byte"]] ^= r["xor"]
            return data
        return data

    def _cmd_can_write(self, req):
        sent = self._apply_can_fault(req["id"], req["ext"], req["data"])
        if sent is None:
            return {"queued": True}
        req = dict(req, data=sent)
        fd = len(req["data"]) > 8 or req.get("fd", False)
        self.can_rx.append({"id": req["id"], "data": req["data"], "ext": req["ext"],
                            "rtr": req["rtr"], "fd": fd, "brs": fd and req.get("brs", True),
                            "ts_ms": 100 + len(self.can_rx)})
        return {"queued": True}

    def _cmd_can_read(self, req):
        frames, self.can_rx = self.can_rx[: req["max"]], self.can_rx[req["max"]:]
        return {"frames": frames, "overflow": 0}

    def _cmd_can_respond(self, req):
        if req.get("clear"):
            self.rules = 0
            return {"rules": 0}
        self.rules += 1
        return {"rule": self.rules - 1, "rules": self.rules}

    def _cmd_can_status(self, req):
        return {"mode": "internal", "bitrate": 500000, "bus_off": False,
                "faults": [{"rule": i, "id": r["id"], "action": r["action"], "matched": r["matched"],
                            "applied": r["applied"]} for i, r in enumerate(self.__dict__.get("can_faults", []))]}

    # -- chunked / streaming --
    def samples(self, req: dict) -> list:
        self.requests.append(req)
        return []

    def stream_chunks(self, req: dict) -> Iterator[Dict[str, Any]]:
        self.requests.append(req)
        cmd = req["cmd"]
        if self.error:
            if isinstance(self.error, tuple):   # a coded refusal: (code, args)
                raise firmware_error("", cmd=cmd, code=self.error[0], values=self.error[1])
            raise FirmwareError(self.error, cmd=cmd)
        if cmd == "power_profile":
            self.power_profile_running = False
            if "efuse" in req:
                self.power_efuse = int(req["efuse"])
            yield {"status": "ok", **self.power_samples, "more": True}
            yield {"status": "ok", "t_us": [], "current_ua": [], "bus_mv": [],
                   "stats": dict(self.power_stats, efuse=self.power_efuse), "more": False}
        elif cmd == "capture":
            yield {"status": "ok", "data": sine_counts(req["samples"]), "adc_sample_rate_hz": 100_000.0,
                   "more": False}
        elif cmd == "la_capture":
            n = req["samples"]
            # LA1 toggles every 50 samples (10 kHz at 1 MS/s); LA3 stays high.
            edges = [[i, (0b100 | ((i // 50) % 2))] for i in range(0, n, 50)]
            last = {"status": "ok", "la": True, "la_edges": edges, "la_upto": n,
                    "la_sample_rate_hz": 1_000_000.0, "more": False}
            send = req.get("send")
            if send and send["bus"] == "i2c":
                r = self._i2c_xfer(send["addr"], send.get("write", ""), send.get("read", 0))
                last["send"] = {"bus": "i2c", **{k: v for k, v in r.items() if k != "addr"}}
            elif send and send["bus"] == "spi":
                last["send"] = {"bus": "spi", "rx": send["tx"]}
            elif send:
                last["send"] = dict(send)
            yield last
        elif cmd == "capture_dual":
            yield {"status": "ok", "data": sine_counts(req["adc_samples"]),
                   "adc_sample_rate_hz": 100_000.0, "la_sample_rate_hz": 1_000_000.0, "more": True}
            yield {"status": "ok", "la": True, "la_edges": [[0, 1]], "la_upto": req["la_samples"],
                   "more": False}

    def load_replay(self, *, data: bytes, replay: dict, psram: bool = False) -> Any:
        self.uploads.append({"len": len(data), "replay": replay, "psram": psram})
        return {"samples": replay["samples"], "cotrig": bool(replay.get("on_capture"))}


def without_caps(transport: "FakeTransport", *caps: str) -> None:
    """Make the connected pod report firmware without ``caps`` (capabilities are cached on connect)."""
    transport.caps = [c for c in transport.caps if c not in caps]
    SESSION.require().refresh_capabilities()


def call(tool: str, /, **arguments: Any) -> Any:
    """Call a tool through FastMCP and return its structured result."""
    async def run() -> Any:
        return await mcp.call_tool(tool, arguments)

    result = anyio.run(run)
    if isinstance(result, tuple):
        return result[1]
    return result


@pytest.fixture(autouse=True)
def _reset_session(monkeypatch):
    """Each test starts with a clean, disconnected session and no environment defaults."""
    for var in ("BENCHPOD_CONNECTION", "BENCHPOD_LA_VOLTAGE", "BENCHPOD_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    SESSION.disconnect()
    SESSION.default_connection = None
    SESSION.default_la_voltage = None
    SESSION.idle_timeout = 600.0
    yield
    SESSION.disconnect()


@pytest.fixture
def fake_transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def fake_open(monkeypatch, fake_transport):
    """Make ``connect`` build a BenchPod over the fake transport; records the requested args."""
    seen: Dict[str, Any] = {}

    def factory(connection, **kwargs):
        seen["connection"] = connection
        seen.update(kwargs)
        # The fake bench is wired on the old default pins (version 2 profiles leave nothing wired
        # by default); a test that names a stored profile gets the pod's lookup instead.
        if kwargs.get("wiring_profile"):
            return BenchPod(transport=fake_transport, lease=False, la_voltage=kwargs.get("la_voltage"),
                            wiring_profile=kwargs["wiring_profile"])
        return BenchPod(transport=fake_transport, lease=False, la_voltage=kwargs.get("la_voltage"),
                        wiring=Wiring.preset())

    monkeypatch.setattr(session_mod, "BenchPod", factory)
    return seen


@pytest.fixture
def connected(fake_open, fake_transport) -> FakeTransport:
    """A session connected (via the connect tool) to the fake pod, LA bank at 3.3 V."""
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    return fake_transport


@pytest.fixture(autouse=True)
def _isolated_benchpod_cli_config(request, tmp_path_factory, monkeypatch):
    """Unit tests never see this machine's benchpod-cli config (its saved connection) or its
    `benchpod login` session: both change what BenchPod() connects to and where its wiring comes
    from. Hardware tests (e2e, examples) keep them."""
    path = str(request.node.fspath)
    if "e2e" in os.path.basename(path) or os.sep + "e2e" + os.sep in path \
            or os.sep + "examples" + os.sep in path:
        return
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg")))
