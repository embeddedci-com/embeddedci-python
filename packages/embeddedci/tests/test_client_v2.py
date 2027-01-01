"""The v2 client surface: typed device state, units, validation, connection-time LA voltage."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from embeddedci import benchpod
from embeddedci.benchpod import Wiring, BenchPod, BenchPodError
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.capabilities import Capabilities
from embeddedci.benchpod.state import (
    AdcReading,
    InputAlert,
    AnalogPathState,
    Calibration,
    DacLine,
    CurrentOutput,
    DacOutput,
    LaVoltage,
    PowerStatus,
    PullState,
    ResetState,
    TargetStatus,
    UsbCcStatus,
)


class FakeTransport:
    """Records every command and power call; replies are looked up by ``cmd``."""

    def __init__(self, replies: Dict[str, Any] | None = None, analog: bool = True) -> None:
        self.commands: List[dict] = []
        self.power: List[tuple] = []
        self.replies = replies or {}
        self.closed = False
        self.analog = analog

    def status(self) -> Any:
        return {"board": "stm32h563", "adc_bits": 16, "adc_fullscale_mv": 4096,
                **({} if self.analog else {"analog": False})}

    def ping(self) -> Any:
        return "pong"

    def command(self, req: dict) -> Any:
        self.commands.append(req)
        reply = self.replies.get(req["cmd"], {})
        return reply(req) if callable(reply) else reply

    def samples(self, req: dict) -> List[int]:
        self.commands.append(req)
        return [40000, 40001]

    def target_power(self, efuse: int, on: bool, delay_ms: int = 0) -> None:
        self.power.append((efuse, on, delay_ms))

    def close(self) -> None:
        self.closed = True


def _bp(replies: Dict[str, Any] | None = None, **kwargs: Any) -> "tuple[BenchPod, FakeTransport]":
    t = FakeTransport(replies)
    kwargs.setdefault("wiring", Wiring.preset())
    return BenchPod(transport=t, lease=False, **kwargs), t


# -- LA voltage ----------------------------------------------------------------

def test_la_voltage_is_set_on_connect(monkeypatch):
    monkeypatch.delenv("BENCHPOD_LA_VOLTAGE", raising=False)
    _, t = _bp({"la_voltage": {"mv": 3300, "st": 1}}, la_voltage=3.3)
    assert t.commands == [{"cmd": "la_voltage", "mv": 3300}]


def test_la_voltage_falls_back_to_the_environment(monkeypatch):
    monkeypatch.setenv("BENCHPOD_LA_VOLTAGE", "1.8")
    _, t = _bp({"la_voltage": {"mv": 1800}})
    assert t.commands == [{"cmd": "la_voltage", "mv": 1800}]


def test_a_bad_la_voltage_closes_the_connection(monkeypatch):
    monkeypatch.setenv("BENCHPOD_LA_VOLTAGE", "5")
    t = FakeTransport()
    with pytest.raises(ValueError, match="1.8 or 3.3"):
        BenchPod(transport=t, lease=False)
    assert t.closed and t.commands == []


def test_no_la_voltage_sends_nothing(monkeypatch):
    monkeypatch.delenv("BENCHPOD_LA_VOLTAGE", raising=False)
    _, t = _bp()
    assert t.commands == []


def test_set_la_voltage_takes_volts_only(monkeypatch):
    monkeypatch.delenv("BENCHPOD_LA_VOLTAGE", raising=False)
    bp, t = _bp({"la_voltage": {"mv": 3300, "st": 1, "readback_mv": 3291}})
    state = bp.set_la_voltage(3.3)
    assert state == LaVoltage(voltage=3.3, readback=3.291) and state.is_set
    for bad in (3300, 5.0, 0, 2.5):
        with pytest.raises(ValueError):
            bp.set_la_voltage(bad)
    assert len(t.commands) == 1


def test_get_la_voltage_reports_unset():
    bp, _ = _bp({"la_voltage": {"mv": 0, "st": 0}})
    state = bp.get_la_voltage()
    assert state.voltage is None and not state.is_set


def test_la_voltage_readback_zero_means_unknown():
    # A v2 board has no readback divider and reports readback_mv 0 while the bank is at 3.3 V.
    assert LaVoltage.from_reply({"mv": 3300, "st": 1, "readback_mv": 0}).readback is None


def test_api_base_environment_reaches_the_transport(monkeypatch):
    seen: Dict[str, Any] = {}

    def fake_open(spec, **kwargs):
        seen.update(kwargs)
        return FakeTransport()

    monkeypatch.setenv("BENCHPOD_API_BASE", "https://staging.example")
    monkeypatch.delenv("BENCHPOD_LA_VOLTAGE", raising=False)
    monkeypatch.setattr("embeddedci.benchpod.client.open_transport", fake_open)
    BenchPod("192.168.1.2", lease=False)
    assert seen["api_base"] == "https://staging.example"


# -- power, reset, eFuse state ---------------------------------------------------

def test_power_delay_is_seconds():
    bp, t = _bp()
    bp.power_on(benchpod.EXTERNAL, delay=1.5)
    bp.power_off()
    assert t.power == [(2, True, 1500), (1, False, 0)]
    with pytest.raises(ValueError):
        bp.power_on(delay=-1)
    with pytest.raises(ValueError):
        bp.power_on(3)


def test_target_status_and_power_status_are_typed():
    bp, _ = _bp({
        "target_status": {"efuse1": {"enabled": 1, "fault": 0, "valid": 1},
                          "efuse2": {"enabled": 0, "fault": 1, "valid": 1},
                          "status_supported": True},
        "power_status": {"internal": {"ok": True, "bus_mv": 5012, "current_ua": 123400},
                         "external": {"ok": False, "bus_mv": 0, "current_ua": 0}},
    })
    ts = bp.target_status()
    assert isinstance(ts, TargetStatus)
    assert ts.supply("5v").enabled and not ts.supply("5v").fault and ts.supply(benchpod.EXTERNAL).fault
    ps = bp.power_status()
    assert isinstance(ps, PowerStatus)
    assert ps.supply("5v").bus_voltage == pytest.approx(5.012)
    assert ps.supplies["5v"].current == pytest.approx(0.1234)
    assert not ps.supplies["external"].ok
    assert ps.pod is None and ps.total_current is None


def test_power_status_pod_draw():
    bp, _ = _bp({
        "power_status": {"internal": {"ok": True, "bus_mv": 5012, "current_ua": 123400},
                         "external": {"ok": False, "bus_mv": 0, "current_ua": 0},
                         "pod": {"ok": True, "bus_mv": 4950, "current_ua": 312000,
                                 "total_ua": 435400}},
    })
    ps = bp.power_status()
    assert ps.pod is not None and ps.pod.ok
    assert ps.pod.current == pytest.approx(0.312) and ps.pod.bus_voltage == pytest.approx(4.95)
    assert ps.total_current == pytest.approx(0.4354)
    assert ps.input_alert is None          # not a digital v4 pod


def test_power_status_input_alert():
    bp, _ = _bp({
        "power_status": {"internal": {"ok": True, "bus_mv": 5012, "current_ua": 123400},
                         "external": {"ok": False, "bus_mv": 0, "current_ua": 0},
                         "pod": {"ok": True, "bus_mv": 4950, "current_ua": 312000,
                                 "input_alert": {"limit_mv": 4500, "active": False, "events": 2,
                                                 "before_boot": True, "min_mv": 4310,
                                                 "last_s_ago": 42}}},
    })
    ia = bp.power_status().input_alert
    assert ia is not None and ia.events == 2 and ia.before_boot and not ia.active
    assert ia.limit_voltage == pytest.approx(4.5) and ia.min_voltage == pytest.approx(4.31)
    assert ia.last_seconds_ago == 42
    none_yet = InputAlert.from_reply({"limit_mv": 4500, "active": False, "events": 0,
                                      "before_boot": False, "min_mv": None, "last_s_ago": None})
    assert none_yet.min_voltage is None and none_yet.last_seconds_ago is None and none_yet.events == 0


def test_power_status_pod_temperature():
    rails = {"internal": {"ok": True, "bus_mv": 5012, "current_ua": 0},
             "external": {"ok": False, "bus_mv": 0, "current_ua": 0}}
    bp, _ = _bp({"power_status": {**rails, "temp_c": 38, "heat_off": False}})
    ps = bp.power_status()
    assert ps.pod_temperature_c == 38 and ps.heat_off is False
    bp, _ = _bp({"power_status": rails})          # firmware before 4.2.10
    ps = bp.power_status()
    assert ps.pod_temperature_c is None and ps.heat_off is None


def test_power_status_heat_limit():
    rails = {"internal": {"ok": True, "bus_mv": 5012, "current_ua": 2000000},
             "external": {"ok": True, "bus_mv": 12000, "current_ua": 0}}
    bp, _ = _bp({"power_status": {**rails, "heat_limit": {"state": "off", "trips": 1, "retry_s": 87}}})
    hl = bp.power_status().heat_limit
    assert hl is not None and (hl.state, hl.trips, hl.retry_seconds) == ("off", 1, 87)
    bp, _ = _bp({"power_status": rails})
    assert bp.power_status().heat_limit is None      # every other board, and older firmware


def test_pod_current_capability():
    assert Capabilities.from_status({"features_rev": 10, "hw": ["pod_current"]}).pod_current
    assert not Capabilities.from_status({"features_rev": 10, "hw": []}).pod_current
    assert Capabilities.from_parameters({"cap.features_rev": "10", "cap.pod_current": "true"}).pod_current
    assert not Capabilities.from_parameters({"cap.features_rev": "10", "cap.pod_current": "false"}).pod_current


def test_reset_line():
    bp, t = _bp({"nrst": lambda req: {"supported": True, "asserted": bool(req.get("assert"))}})
    assert bp.reset_target(pulse=0.05) == ResetState(asserted=False)
    assert t.commands[-1] == {"cmd": "nrst", "pulse_ms": 50}
    assert bp.set_reset(True).asserted is True
    assert t.commands[-1] == {"cmd": "nrst", "assert": True}
    bp.reset_state()
    assert t.commands[-1] == {"cmd": "nrst"}
    with pytest.raises(ValueError):
        bp.reset_target(pulse=0)


def test_usb_cc():
    bp, _ = _bp({"usb_cc": {"supported": True, "cc1_mv": 420, "cc2_mv": 0, "orientation": "cc1",
                            "advertised": "1.5A", "advertised_ma": 1500}})
    cc = bp.usb_cc()
    assert isinstance(cc, UsbCcStatus)
    assert cc.orientation == "cc1" and cc.advertised_current == 1.5 and cc.cc1_voltage == 0.42


# -- bias resistors ------------------------------------------------------------

def test_enabled_pulls_decodes_the_mask():
    bp, _ = _bp({"la_pull": {"la_pullup_mask": 0b10000101, "pullups_available": True}})
    assert bp.enabled_pulls() == [1, 3, 8]


# -- analog --------------------------------------------------------------------

def test_analog_paths_take_canonical_names():
    bp, t = _bp({"analog_path": {"path": "dac_5v", "u55": 3, "u58": 0}})
    with pytest.raises(ValueError, match="path"):
        bp.analog_path("5v")  # type: ignore[arg-type]
    state = bp.analog_path("dac_5v")
    assert state == AnalogPathState(path="dac_5v", dac_mux_register=3, cal_relay_register=0)


def test_dac_output_reports_achieved_volts():
    bp, t = _bp({"dac_out": lambda req: ({"path": req["path"], "mv": 2498, "uv": 2498000,
                                           "code16": 32700} if "v" in req else {"path": req["path"]})})
    out = bp.dac_output("5v", volts=2.5)
    assert out == DacOutput(path="5v", voltage=2.498, code=127, code16=32700)
    assert t.commands[-1] == {"cmd": "dac_out", "path": "5v", "v": 2.5}
    routed = bp.dac_output("12v")
    assert routed.voltage is None and routed.code is None
    # The firmware names the analog path (dac_5v); the result uses dac_output's own vocabulary.
    assert DacOutput.from_reply({"path": "dac_5v", "mv": 2502, "code": 128}).path == "5v"
    assert DacOutput.from_reply({"path": "off", "mv": 0, "code": -1}).path == "off"
    # Firmware that drives the full 16 bits answers in microvolts too.
    fine = DacOutput.from_reply({"path": "dac_5v", "mv": 2500, "uv": 2499985, "code": 128, "code16": 32723})
    assert fine.voltage == pytest.approx(2.499985, abs=1e-9) and fine.code == 127 and fine.code16 == 32723
    assert out.code16 == 32700
    with pytest.raises(ValueError):
        bp.dac_output("off", volts=1.0)


def test_adc_read_is_typed():
    bp, t = _bp({"adc_read": {"source": "cal1", "mv": 1234, "count": 40000, "span": 3}})
    reading = bp.adc_read("cal1")
    assert isinstance(reading, AdcReading)
    assert reading.voltage == pytest.approx(1.234) and reading.span == 3
    with pytest.raises(ValueError):
        bp.adc_read("sma")  # type: ignore[arg-type]


def test_adc_read_reports_the_calibration_offset():
    bp, _ = _bp({"adc_read": {"source": "current_in", "mv": 3985, "count": 61562, "span": 6,
                              "offset_mv": 10, "ua": 16004}})
    reading = bp.adc_read("current_in")
    assert reading.voltage == pytest.approx(3.985) and reading.offset == pytest.approx(0.010)
    assert reading.current == pytest.approx(0.016004)
    assert AdcReading.from_reply({"source": "cal1", "mv": 1234, "count": 40000}).current is None
    # A source without one, and older firmware, report none rather than 0.
    assert AdcReading.from_reply({"source": "cal1", "mv": 1234, "count": 40000}).offset is None
    assert AdcReading.from_reply({"source": "current_in", "mv": 4, "count": 65535, "offset_mv": 0}).offset == 0.0


class CurrentPod(FakeTransport):
    """A pod that announces ``current_out`` (the 4-20 mA output, J9)."""

    def status(self) -> Any:
        return {**super().status(), "version": "3.5.0", "caps": ["current_out"]}


def _current_out(req):
    rng = {"min_ua": 4016, "max_ua": 20078}
    if "ua" not in req:
        return rng
    code = max(0, round((req["ua"] - 4015.686) / 0.245098))      # as firmware current_out.c
    return {"ua": round(4015.686 + 0.245098 * code), "code": code, **rng}


def test_current_out_takes_amps_and_sends_microamps():
    t = CurrentPod({"current_out": _current_out})
    bp = BenchPod(transport=t, lease=False)

    out = bp.current_out(0.012)
    assert t.commands[-1] == {"cmd": "current_out", "ua": 12000}
    assert isinstance(out, CurrentOutput)
    assert out.current == pytest.approx(0.012) and out.code == 32576
    assert out.min_current == pytest.approx(0.004016) and out.max_current == pytest.approx(0.020078)

    # 4 mA is under the live zero: the pod gives its lowest current and says so.
    low = bp.current_out(0.004)
    assert t.commands[-1] == {"cmd": "current_out", "ua": 4000}
    assert low.current == pytest.approx(0.004016) and low.code == 0

    rng = bp.current_out_range()
    assert t.commands[-1] == {"cmd": "current_out"}
    assert rng.current is None and rng.code is None and rng.max_current == pytest.approx(0.020078)


def test_current_out_refuses_what_is_not_amps():
    t = CurrentPod({"current_out": _current_out})
    bp = BenchPod(transport=t, lease=False)
    with pytest.raises(ValueError, match="use 0.012 for 12 mA"):
        bp.current_out(12)                          # milliamps by mistake
    for bad in (0, -0.004, float("nan")):
        with pytest.raises(ValueError):
            bp.current_out(bad)
    assert t.commands == []


def test_current_out_needs_the_analog_board():
    t = FakeTransport(analog=False)                 # the digital-only board: no 4-20 mA output
    bp = BenchPod(transport=t, lease=False, wiring=Wiring.preset())
    for call in (lambda: bp.current_out(0.012), bp.current_out_range):
        with pytest.raises(BenchPodError, match="analog front end"):
            call()
    assert t.commands == []
    assert BenchPod(transport=CurrentPod(), lease=False).capabilities.current_out


class CalPod(FakeTransport):
    """A pod that announces ``calibrate`` (firmware after 3.3.0)."""

    def status(self) -> Any:
        return {**super().status(), "version": "3.4.0", "caps": ["calibrate"]}


_CAL = {"source": "current_in", "calibrated": True, "offset_mv": 4, "offset_uv": 4356,
        "a_uv": 65828041, "b_nv": -1004471}


def test_calibrate_runs_reads_and_clears():
    t = CalPod({"calibrate": lambda req: {**_CAL, "count": 65535, "span": 6, "samples": 512}
                if "source" in req else ({**_CAL, "calibrated": False, "offset_mv": 0, "offset_uv": 0,
                                          "a_uv": 65832397} if req.get("clear") else _CAL)})
    bp = BenchPod(transport=t, lease=False)

    done = bp.calibrate()
    assert t.commands[-1] == {"cmd": "calibrate", "source": "current_in"}
    assert isinstance(done, Calibration) and done.calibrated and done.source == "current_in"
    assert done.offset == pytest.approx(4.356e-3)
    assert done.a == pytest.approx(65.828041) and done.b == pytest.approx(-1.004471e-3)
    assert (done.count, done.span, done.samples) == (65535, 6, 512)

    stored = bp.calibration()
    assert t.commands[-1] == {"cmd": "calibrate"}
    assert stored.calibrated and stored.count is None and stored.samples is None

    cleared = bp.clear_calibration()
    assert t.commands[-1] == {"cmd": "calibrate", "clear": True}
    assert not cleared.calibrated and cleared.offset == 0.0 and cleared.a == pytest.approx(65.832397)

    with pytest.raises(ValueError):
        bp.calibrate("ext")  # type: ignore[arg-type]


def test_calibrate_needs_the_analog_board():
    t = FakeTransport(analog=False)
    bp = BenchPod(transport=t, lease=False, wiring=Wiring.preset())
    for call in (bp.calibrate, bp.calibration, bp.clear_calibration):
        with pytest.raises(BenchPodError, match="analog front end"):
            call()
    assert t.commands == []
    assert BenchPod(transport=CalPod(), lease=False).capabilities.calibrate


class DmmCalPod(FakeTransport):
    """A pod that takes the DMM-guided calibration (firmware 3.9.4+)."""

    def status(self) -> Any:
        return {**super().status(), "version": "3.9.4", "caps": ["calibrate", "cal_dmm"]}


_DMM = {**_CAL, "dmm": True, "zero_count_mc": 65585123,
        "dac": {"3v3": None, "5v": {"a_uv": -609, "b_pv": 76249841, "offset_uv": -3127, "gain_ppm": -996},
                "12v": None},
        "adc_gain_ppm": {"cal1": 1850, "cal2": None, "ext": None}}


def test_bipolar_curve_requires_five_confirmed_points():
    reply = {**_DMM, "dac": {"12v": {"points": 5}}}
    t = DmmCalPod({"calibrate": lambda req: reply})
    bp = BenchPod(transport=t, lease=False)
    pts = [(1592, -11.501), (19219, -5.002), (32780, .000123), (46337, 5.001), (63963, 11.498)]
    line = bp.calibrate_dac("12v", pts).dac["12v"]
    assert line and line.points == 5
    assert t.commands[-1] == {"cmd": "calibrate", "dac": "12v5", "code1": 1592, "uv1": -11501000,
                              "code2": 19219, "uv2": -5002000, "code3": 32780, "uv3": 123,
                              "code4": 46337, "uv4": 5001000, "code5": 63963, "uv5": 11498000}
    with pytest.raises(ValueError):
        bp.calibrate_dac("5v", pts)
    with pytest.raises(ValueError):
        bp.calibrate_dac("12v", pts[::-1])
    reply.update(_DMM)
    with pytest.raises(BenchPodError, match="did not confirm"):
        bp.calibrate_dac("12v", pts)


def test_calibrate_dac_sends_both_points_in_microvolts():
    t = DmmCalPod({"calibrate": lambda req: _DMM})
    bp = BenchPod(transport=t, lease=False)
    assert bp.capabilities.cal_dmm
    c = bp.calibrate_dac("5v", [(13069, 0.9959), (52374, 3.9929)])
    assert t.commands[-1] == {"cmd": "calibrate", "dac": "5v", "code1": 13069, "uv1": 995900,
                              "code2": 52374, "uv2": 3992900}
    line = c.dac["5v"]
    assert isinstance(line, DacLine) and c.dac["3v3"] is None and c.dmm
    assert line.a == pytest.approx(-609e-6) and line.b == pytest.approx(76.249841e-6)
    assert line.offset == pytest.approx(-3.127e-3) and line.gain_ppm == -996
    assert c.adc_gain_ppm == {"cal1": 1850, "cal2": None, "ext": None}
    assert c.zero_count == pytest.approx(65585.123)
    with pytest.raises(ValueError):
        bp.calibrate_dac("5v", [(13069, 0.9959)])
    with pytest.raises(ValueError):
        bp.calibrate_dac("off", [(1, 0.0), (2, 1.0)])  # type: ignore[arg-type]
    assert set(bp.DMM_SET_POINTS) == {"3v3", "5v", "12v"}


def test_calibrate_adc_gain_and_partial_clear():
    meas = {"v1_uv": 995900, "v2_uv": 3992900, "r1_uv": 994100, "r2_uv": 3985500, "residual_uv": 1200}
    t = DmmCalPod({"calibrate": lambda req: {**_DMM, "measured": meas} if "adc" in req else _DMM})
    bp = BenchPod(transport=t, lease=False)
    c = bp.calibrate_adc_gain("cal1")
    assert t.commands[-1] == {"cmd": "calibrate", "adc": "cal1"}
    assert c.measured == pytest.approx({"v1": 0.9959, "v2": 3.9929, "r1": 0.9941, "r2": 3.9855, "residual": 0.0012})
    with pytest.raises(ValueError):
        bp.calibrate_adc_gain("current_in")  # type: ignore[arg-type]
    bp.clear_calibration("dac")
    assert t.commands[-1] == {"cmd": "calibrate", "clear": "dac"}
    with pytest.raises(ValueError):
        bp.clear_calibration("everything")  # type: ignore[arg-type]


def test_a_reply_without_dmm_parts():
    t = CalPod({"calibrate": lambda req: _CAL})
    bp = BenchPod(transport=t, lease=False)
    old = bp.calibration()                             # a pod never calibrated with a DMM
    assert old.dac == {} and old.adc_gain_ppm == {} and not old.dmm and old.measured is None
    assert old.zero_count is None


def test_capture_adc_routes_the_source_first():
    bp, t = _bp({"analog_path": {"path": "cal1"}})
    cap = bp.capture_adc(2, source="cal1", sample_rate_hz=100_000)
    assert t.commands[0] == {"cmd": "analog_path", "path": "cal1"}
    assert t.commands[1] == {"cmd": "capture", "samples": 2, "sample_rate_hz": 100000, "enc": "dec"}
    assert cap.source == "cal1" and len(cap) == 2


def test_capture_adc_leaves_routing_alone_by_default():
    bp, t = _bp()
    cap = bp.capture_adc(2)
    assert [c["cmd"] for c in t.commands] == ["capture"] and cap.source == ""


# -- UART, stepper, CAN, low-level ----------------------------------------------

def test_power_cycle_capture_window_must_cover_the_power_on():
    bp, t = _bp()
    with pytest.raises(ValueError, match="exceed delay"):
        bp.power_cycle_and_capture(rx=5, tx=4, delay=2.0, duration=1.0)
    assert t.power == []


def test_la_step_delay_is_seconds():
    bp, t = _bp()
    bp.la_step(3, steps=200, delay=0.0005, dir_la=4, direction=1)
    assert t.commands[-1] == {"cmd": "la_step", "la": 3, "steps": 200, "delay_us": 500,
                              "dir_la": 4, "direction": 1}
    with pytest.raises(ValueError):
        bp.la_step(3, steps=10, delay=0)


def test_la_step_bounds_match_the_16_bit_gateware():
    """More than 65535 steps, or a half-period outside 4 us..65.535 ms, is refused before it reaches
    the pod (the counters are 16-bit), with a message that names the range."""
    bp, t = _bp()
    bp.la_step(3, steps=65535, delay=0.065535)
    assert t.commands[-1]["steps"] == 65535 and t.commands[-1]["delay_us"] == 65535
    bp.la_step(3, steps=1, delay=4e-6)
    assert t.commands[-1]["delay_us"] == 4
    sent = len(t.commands)
    with pytest.raises(ValueError, match=r"steps must be 1\.\.65535"):
        bp.la_step(3, steps=65536, delay=0.001)
    with pytest.raises(ValueError, match="half the step period"):
        bp.la_step(3, steps=10, delay=3e-6)
    with pytest.raises(ValueError, match="half the step period"):
        bp.la_step(3, steps=10, delay=0.0656)
    assert len(t.commands) == sent


def test_can_read_returns_frames():
    bp, t = _bp({"can_read": {"frames": [{"id": 0x123, "data": [1, 2]}], "overflow": 2}})
    res = bp.can_read(max_frames=4)
    assert t.commands[-1] == {"cmd": "can_read", "max": 4}
    assert res.overflow == 2 and res.frames[0].id == 0x123 and res.frames[0].data == b"\x01\x02"
    with pytest.raises(ValueError):
        bp.can_write(0x10, list(range(65)))
    with pytest.raises(ValueError):
        bp.can_config(mode="loopback")  # type: ignore[arg-type]


def test_lowlevel_controls():
    bp, t = _bp()
    bp.lowlevel.dac_mux(ctrl1="5v", ctrl2="off")
    assert t.commands[-1] == {"cmd": "dac_mux", "ctrl1_en": 1, "ctrl1_sel": 1, "ctrl2_en": 0}
    bp.lowlevel.dac_set(200, divider=240)
    assert t.commands[-1] == {"cmd": "dac_set", "value": 200, "divider": 240}
    with pytest.raises(ValueError):
        bp.lowlevel.cal_switch(cal1=True, cal2=True)
    with pytest.raises(ValueError):
        bp.lowlevel.dac_set(256)
    bp.lowlevel.dac_set(code16=40000)
    assert t.commands[-1] == {"cmd": "dac_set", "code16": 40000, "value": 156}
    for bad in ({"code16": 65536}, {"code16": -1}, {}, {"code": 1, "code16": 1}):
        with pytest.raises(ValueError):
            bp.lowlevel.dac_set(**bad)


def test_deep_replay_refused_on_an_image_without_it():
    class ImageFake(FakeTransport):
        def __init__(self, caps):
            super().__init__()
            self.caps = caps
            self.uploads = []

        def status(self):
            return {"board": "stm32h563", "adc_bits": 16, "caps": self.caps}

        def load_replay(self, *, data, replay, psram=False):
            self.uploads.append(psram)
            return {"samples": replay["samples"]}

    loop = ImageFake(["dac", "dac_replay", "dac_control_loop"])
    bp = BenchPod(transport=loop, lease=False)
    bp.replay([1.0] * 2048, dac_path="5v")          # shallow: fine on the loop image
    with pytest.raises(benchpod.BenchPodError, match="DEEP_REPLAY"):
        bp.replay([1.0] * 4096, dac_path="5v", switch_image=False)
    assert loop.uploads == [False]                   # nothing uploaded for the refused replay

    deep = ImageFake(["dac", "dac_replay", "dac_deep_replay"])
    BenchPod(transport=deep, lease=False).replay([1.0] * 4096, dac_path="5v")
    assert deep.uploads == [True]


def test_command_needs_a_cmd():
    bp, _ = _bp()
    with pytest.raises(ValueError):
        bp.command({"samples": 4})


def test_decode_rejects_unknown_protocol():
    bp, _ = _bp()
    with pytest.raises(ValueError, match="protocol"):
        bp.decode([0, 1], "lin")  # type: ignore[arg-type]


def test_a_failed_status_read_does_not_cache_empty_capabilities():
    from embeddedci.benchpod.errors import TransportTimeout

    bp, t = _bp()
    real = t.status
    t.status = lambda: (_ for _ in ()).throw(TransportTimeout("no answer"))
    assert bp.capabilities.adc_bits == 8  # nothing known yet
    t.status = lambda: dict(real(), caps=["power_profile"])
    assert bp.capabilities.adc_bits == 16 and bp.capabilities.power_profile
    t.status = lambda: (_ for _ in ()).throw(AssertionError("cached now: not read again"))
    assert bp.capabilities.power_profile


def test_measure_power_streams_with_its_duration_in_the_request():
    class Streaming(FakeTransport):
        def status(self):
            return dict(super().status(), caps=["power_profile"])

        def stream_chunks(self, req):
            self.commands.append(req)
            yield {"data": {"stats": {"n": 10, "duration_ms": 60000}}, "more": False}

    t = Streaming()
    bp = BenchPod(transport=t, lease=False)
    bp.measure_power(60.0, supply="5v")
    from embeddedci.benchpod.transport.base import request_timeout

    assert request_timeout(t.commands[-1], 30) == 90


# -- MAC addresses -----------------------------------------------------------------

def test_mac_addresses_from_the_status():
    bp, _ = _bp()
    macs = bp.mac_addresses({"eth_mac": "02:35:C7:76:B7:9B", "wifi_mac": None})
    assert macs.eth_mac == "02:35:c7:76:b7:9b" and macs.wifi_mac is None
    assert macs.has_wifi is True and macs.source == "pod"
    macs = bp.mac_addresses({"eth_mac": "02:35:c7:76:b7:9b"})
    assert macs.has_wifi is False


def test_mac_addresses_fall_back_to_the_server(monkeypatch):
    bp, _ = _bp()

    class Api:
        def device_parameters(self, name):
            assert name == "benchpod-30a9f1"
            return {"net.eth_mac": "02:35:c7:76:b7:9b", "net.wifi_mac": "7c:e8:b1:c5:ca:6c"}

    monkeypatch.setattr(bp, "_try_server_api", lambda: Api())
    monkeypatch.setattr(bp, "_device_name", "benchpod-30a9f1")
    macs = bp.mac_addresses({"short_form": True})   # the cloud status has no MACs
    assert (macs.eth_mac, macs.wifi_mac, macs.source) == ("02:35:c7:76:b7:9b", "7c:e8:b1:c5:ca:6c", "server")


def test_mac_addresses_unknown():
    bp, _ = _bp()
    macs = bp.mac_addresses()                        # old firmware, no server access
    assert macs.eth_mac is None and macs.wifi_mac is None and macs.source == ""
