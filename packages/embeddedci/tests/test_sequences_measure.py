"""Measured runs (capture=): the option, reading the capture back, matching steps to edges and frames,
the checks, verdicts, tolerances, retry and saved runs. A fake pod returns synthetic captures; the
planned requests are put in place of the sequence engine's plan, so these tests need no wasmtime."""

from __future__ import annotations

import warnings

import pytest

from embeddedci.benchpod import (BenchPod, BenchPodFaultWarning, SequenceFaultError, SequenceResult, ms, on_pod,
                                 sleep, us)
from embeddedci.benchpod.errors import TransportError, UnsupportedFeatureError
from embeddedci.benchpod.sequences import (SequenceBenchError, SequenceTimingError, falling, line, rising, step,
                                           timing)
from embeddedci.benchpod.sequences import core as seq_core
from seq_capture import ADC_RATE, RATE, T0, adc_counts, i2c_events, merge, report, spi_events, words
from seq_fake import SeqPod

WIRING = {"version": 2, "la_mv": 3300, "i2c_sda": 1, "i2c_scl": 2, "spi_sclk": 4, "spi_mosi": 5, "spi_cs": 6,
          "signals": [{"name": "WAKE", "la": 3, "direction": "output"},
                      {"name": "HB", "la": 7, "direction": "input"}]}
N = 4000


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="", wiring=WIRING)


def gpio(la, level):
    return {"cmd": "gpio", "la": la, "mode": "output", "level": level}


def plan(*reqs, section="body"):
    out = []
    for i, r in enumerate(reqs):
        out.append({"i": i, "line": 0, "builtin": r.get("builtin", r["cmd"]), "section": section,
                    "planned_us": 0, "effect_us": None, "request": {k: v for k, v in r.items() if k != "builtin"}})
    return out


@pytest.fixture(autouse=True)
def _no_collection():
    """The pytest plugin would turn an inconclusive run into a FAILED test: these tests look at verdicts."""
    seq_core.collect_results(None)
    yield


@pytest.fixture
def with_plan(monkeypatch):
    def put(*reqs):
        monkeypatch.setattr(seq_core, "_plan_steps", lambda *a, **k: plan(*reqs))
    return put


@on_pod(capture=True)
def pulse(bp):
    bp.gpio("WAKE").high()
    sleep(1 * ms)
    bp.gpio("WAKE").low()


def arm(pod, ch_changes, *, n=N, adc=None, **kw):
    pod.capture_words = words(n, ch_changes)
    pod.capture_report = report(n, adc_n=len(adc) if adc else 0, **kw)
    if adc:
        pod.capture_counts = adc


def bounded(pod, effects_us):
    for i, e in enumerate(effects_us):
        pod.step_overrides[i] = {"level": "bounded", "effect_us": e, "resource": "fpga"}


# -- the option ----------------------------------------------------------------------------------

def test_capture_true_sends_the_channels_the_program_drives(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    arm(pod, {3: [(0.0, 1), (0.001, 0)]})
    pulse(bp)
    assert pod.capture_requests[0]["la"] == ["LA3"]


def test_capture_dict_options(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))

    @on_pod(capture={"la": ["WAKE", 7], "adc": "ext", "pre": 200 * us, "post": 2 * ms, "rate": 4_000_000})
    def f(bp):
        bp.gpio("WAKE").high()
    arm(pod, {})
    f(bp)
    assert pod.capture_requests[0] == {"la": ["WAKE", "LA7"], "adc": "ext", "rate_hz": 4000000, "pre_us": 200,
                                       "post_us": 2000}


def test_bad_capture_options():
    with pytest.raises(ValueError, match="unknown capture option"):
        on_pod(capture={"x": 1})
    with pytest.raises(ValueError, match="adc source"):
        on_pod(capture={"adc": "nope"})


def test_capture_refused_without_the_feature():
    pod, bp = make(features_rev=31)
    with pytest.raises(UnsupportedFeatureError, match="capture="):
        pulse(bp)
    assert pod.runs == 0


def test_no_capture_no_object():
    pod, bp = make()

    @on_pod
    def f(bp):
        bp.gpio("WAKE").high()
    r = f(bp)
    assert r.capture is None and "capture" not in [k for q in pod.requests for k in q]


# -- edges ---------------------------------------------------------------------------------------

def test_edges_are_matched_to_steps(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, {3: [(0.0, 1), (0.001003, 0)]})
    r = pulse(bp)
    s0, s1 = r.steps
    assert s0.measured == pytest.approx(0.0, abs=1.5e-6) and s1.measured == pytest.approx(0.001003, abs=1.5e-6)
    assert s1.measured_offset == pytest.approx(s1.measured - 0.001, abs=1e-12) and 2e-6 < s1.measured_offset < 5e-6
    assert r.capture.la_rate_hz == RATE and r.capture.la.t0 == pytest.approx(T0 / RATE)
    assert "measured" in r.table()


def test_pulse_width_and_trigger_out(with_plan):
    pod, bp = make()

    @on_pod(capture=True)
    def f(bp):
        bp.gpio("WAKE").pulse(100 * us)
        sleep(1 * ms)
        bp.trigger_out("WAKE", 10 * us)
    with_plan({"cmd": "la_step", "la": 3, "steps": 1, "delay_us": 100, "builtin": "gpio.pulse"},
              {"cmd": "gpio", "la": 3, "trigger": True, "pulse_us": 10, "polarity": "high",
               "builtin": "trigger_out"})
    bounded(pod, [0, 1000])
    arm(pod, {3: [(0.0, 1), (0.0001, 0), (0.001, 1), (0.00101, 0)]})
    r = f(bp)
    assert r.steps[0].measured_width == pytest.approx(100e-6, abs=2e-6)
    assert r.steps[0].measured_end == pytest.approx(100e-6, abs=2e-6)
    assert r.steps[1].measured == pytest.approx(0.001, abs=2e-6) and r.steps[1].measured_width == pytest.approx(10e-6, abs=2e-6)


def test_no_edge_means_not_measured(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, {})
    r = pulse(bp)
    assert r.steps[0].measured is None and r.steps[1].measured_offset is None


def test_best_effort_step_matches_after_its_issue_time(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    pod.late_us = 800
    arm(pod, {3: [(0.0008, 1), (0.0018, 0)]})
    r = pulse(bp)
    assert r.steps[0].measured == pytest.approx(0.0008, abs=2e-6) and r.steps[0].measured_offset == pytest.approx(0.0008, abs=2e-6)


def test_each_edge_is_used_once(with_plan):
    pod, bp = make()

    @on_pod(capture=True)
    def f(bp):
        bp.gpio("WAKE").high()
        bp.gpio("WAKE").high()
    with_plan(gpio(3, 1), gpio(3, 1))
    bounded(pod, [0, 5])
    arm(pod, {3: [(0.0, 1)]})
    r = f(bp)
    assert r.steps[0].measured is not None and r.steps[1].measured is None


# -- frames --------------------------------------------------------------------------------------

I2C = {"cmd": "i2c_xfer", "addr": 0x48, "write": [0x10, 0x20], "builtin": "i2c.write"}
SPI = {"cmd": "spi_xfer", "tx": [0xA5, 0x3C], "cs": "release", "builtin": "spi.xfer"}


@on_pod(capture=True)
def bus(bp):
    bp.i2c.write(0x48, b"\x10\x20")


@on_pod(capture=True)
def spi(bp):
    bp.spi.xfer(b"\xa5\x3c")


@pytest.mark.parametrize("data,ok", [(b"\x10\x20", True), (b"\x10\x21", False)])
def test_i2c_frame_start_end_and_bytes(with_plan, data, ok):
    pod, bp = make()
    with_plan(I2C)
    bounded(pod, [500])
    arm(pod, i2c_events(0.0005, 0x48, data, scl=2, sda=1), n=6000)
    r = bus(bp)
    s = r.steps[0]
    assert s.measured == pytest.approx(0.0005, abs=2e-6)
    assert s.measured_end > s.measured + 400e-6
    assert s.measured_ok is ok


@pytest.mark.parametrize("tx,ok", [(b"\xa5\x3c", True), (b"\xa5\x3d", False)])
def test_spi_frame(with_plan, tx, ok):
    pod, bp = make()
    with_plan(SPI)
    bounded(pod, [300])
    arm(pod, spi_events(0.0003, tx, sck=4, mosi=5, cs=6), n=3000)
    r = spi(bp)
    s = r.steps[0]
    assert s.measured == pytest.approx(0.0003, abs=2e-6) and s.measured_end > 0.0003 + 60e-6
    assert s.measured_ok is ok


def test_uart_frame(with_plan):
    pod, bp = make()
    wiring = dict(WIRING, uart_tx=8, uart_baud=100000)
    bp = BenchPod(transport=pod, lease=False, api_key="", api_base="", wiring=wiring)

    @on_pod(capture=True)
    def f(bp):
        bp.uart.write(b"A")
    with_plan({"cmd": "uart_write", "data": [0x41], "builtin": "uart.write"})
    bounded(pod, [200])
    bit = 1 / 100000
    ev = [(-1, 1), (0.0002, 0)]                                  # start bit, 'A' = 0x41 LSB first, stop
    for k in range(8):
        ev.append((0.0002 + (k + 1) * bit, (0x41 >> k) & 1))
    ev.append((0.0002 + 9 * bit, 1))
    arm(pod, {8: ev}, n=2000)
    r = f(bp)
    assert r.steps[0].measured == pytest.approx(0.0002, abs=2e-6) and r.steps[0].measured_ok is True


def test_shared_uart_and_supply_clock(with_plan, monkeypatch):
    pod, _ = make(features_rev=48)
    bp = BenchPod(transport=pod, lease=False, api_key="", api_base="",
                  wiring=dict(WIRING, uart_rx=8, uart_baud=100000))

    @on_pod(capture={"uart": True, "power": "5v"})
    def boot(bp):
        bp.gpio("WAKE").high()
    with_plan(gpio(3, 1))
    ev = [(-1, 1)]
    for j, byte in enumerate(b"A\nB"):
        bits = [0] + [(byte >> n) & 1 for n in range(8)] + [1]
        ev.extend(((200 + 120 * j + 10 * k) * us, bit) for k, bit in enumerate(bits))
    arm(pod, {8: ev, 3: [(0, 1)]})
    pod.capture_report["power"] = "5v"

    def chunks(req):
        assert req == {"cmd": "power_profile", "action": "stop", "run_id": 1}
        yield {"t_us": [100], "current_ua": [200], "bus_mv": [5000]}
        yield {"t_us": [400], "current_ua": [300000], "bus_mv": [4900],
               "stats": {"supply": "5v", "run_id": 1, "start_us": -200, "n": 2}}
    monkeypatch.setattr(bp, "_power_profile_chunks", chunks)
    r = boot(bp)
    assert pod.capture_requests == [{"la": ["LA3", "LA8"], "power": "5v", "rate_hz": 800000}]
    for cap in (r.capture, type(r.capture).from_saved(r.capture.to_saved())):
        lines = cap.uart_log()
        assert [line for _, line in lines] == [b"A\n", b"B"]
        assert lines[0][0] == pytest.approx(199.5 * us)
        t, amps, volts = cap.power_trace()
        assert t == pytest.approx([-100 * us, 200 * us])
        assert amps == [0.0002, 0.3] and volts == [5, 4.9]
        cap.ppm = 100
        assert cap.uart_log()[0][0] == pytest.approx(199.5 * us / 1.0001)
        assert cap.power_trace()[0] == t


def test_meter_refuses_older_firmware_before_run():
    pod, bp = make(features_rev=47)

    @on_pod(capture={"power": "external"})
    def boot(bp):
        bp.gpio("WAKE").high()

    with pytest.raises(UnsupportedFeatureError, match="sequence_power_capture"):
        boot(bp)
    assert pod.runs == 0


@pytest.mark.parametrize("run_id,n,issue", [(42, 1, "mismatched"), (1, 0, "no supply readings")])
def test_bad_supply_readback_preserves_logic_trace(with_plan, monkeypatch, run_id, n, issue):
    pod, bp = make(features_rev=48)

    @on_pod(capture={"power": "external"})
    def boot(bp):
        bp.gpio("WAKE").high()

    with_plan(gpio(3, 1))
    arm(pod, {3: [(0, 1)]})
    pod.capture_report["power"] = "external"
    chunk = {"stats": {"supply": "external", "run_id": run_id, "n": n, "start_us": 15},
             "t_us": [45] * n, "current_ua": [100] * n, "bus_mv": [4900] * n}
    monkeypatch.setattr(bp, "_power_profile_chunks", lambda req: iter([chunk]))
    with pytest.warns(BenchPodFaultWarning, match=issue):
        r = boot(bp)
    assert r.capture.has_la and not r.capture.read_error
    assert (r.capture.power is None) == (run_id != 1)


def test_capture_meter_and_uart_validation():
    with pytest.raises(ValueError, match="clock rounding"):
        seq_core.parse_capture({"uart": {"rx": 4, "baud": 4500000}, "rate": 9000000}).uart_settings({}, None)
    with pytest.raises(ValueError, match="metered"):
        on_pod(capture={"power": "3v3"})
    with pytest.raises(ValueError, match="uart_rx"):
        seq_core.parse_capture({"uart": True}).uart_settings({}, None)
    with pytest.raises(ValueError, match="samples per bit"):
        seq_core.parse_capture({"uart": {"rx": 4}, "rate": 100000}).uart_settings({}, None)


# -- analog --------------------------------------------------------------------------------------

def test_dac_step_crosses_fifty_percent(with_plan):
    pod, bp = make()

    @on_pod(capture={"la": [3], "adc": "ext"})
    def f(bp):
        bp.dac_output("5v", volts=2.0)
        sleep(3 * ms)
        bp.gpio("WAKE").low()
    with_plan({"cmd": "dac_out", "path": "5v", "v": 2000, "builtin": "dac_output"}, gpio(3, 0))
    bounded(pod, [0, 3000])
    ramp = [(0.0, 0), (0.0004, 40), (0.0005, 100), (0.0006, 160), (0.0007, 200)]
    arm(pod, {}, n=4500, adc=adc_counts(400, ramp))
    r = f(bp)
    assert r.steps[0].measured == pytest.approx(0.0005, abs=2e-5)
    assert r.capture.has_adc and r.capture.adc.t0 == pytest.approx(10 / ADC_RATE)


# -- reading back ----------------------------------------------------------------------------------

def test_a_failed_read_back_is_a_capture_fault(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    arm(pod, {})
    pod.capture_read_error = TransportError("gone")
    with pytest.warns(BenchPodFaultWarning, match="reading the capture back failed"):
        r = pulse(bp)
    assert any(f.category == "capture" and f.owner == "bench" for f in r.faults) and r.capture.read_error


def test_pod_capture_error_is_a_capture_fault(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    arm(pod, {}, error={"reason": "overflow", "message": "PSRAM too slow"})
    with pytest.warns(BenchPodFaultWarning):
        r = pulse(bp)
    assert r.faults[0].category == "capture" and r.capture.kept is False and r.verdict == "passed"


def test_without_the_engine_the_capture_is_kept_but_steps_are_not_measured(monkeypatch):
    pod, bp = make()
    monkeypatch.setattr(seq_core, "_plan_steps", lambda *a, **k: [])
    arm(pod, {3: [(0.0, 1)]})
    with pytest.warns(BenchPodFaultWarning, match="sequence engine"):
        r = pulse(bp)
    assert r.capture.has_la and r.steps[0].measured is None


# -- the checks ----------------------------------------------------------------------------------

def hb_run(pod, bp, with_plan, changes, **kw):
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, changes, **kw)
    return pulse(bp)


def test_assert_timing_uses_the_measured_error(with_plan):
    pod, bp = make()
    r = hb_run(pod, bp, with_plan, {3: [(0.0, 1), (0.0010003, 0)]})
    assert r.assert_timing(tol=5 * us) and r.assert_timing(5 * us).measured < 5e-6
    with pytest.raises(SequenceTimingError, match="from plan"):
        r.assert_timing(tol=0.1 * us)
    assert r.verdict == "error" and r.faults[-1].category == "timing" and r.faults[-1].tol == pytest.approx(1e-7)
    assert r.capture_checks[-1].status == "failed"


@on_pod(capture=True)
def slow_1s(bp):
    bp.gpio("WAKE").high()
    sleep(1000 * ms)
    bp.gpio("WAKE").low()


@on_pod(capture=True)
def slow_half(bp):
    bp.gpio("WAKE").high()
    sleep(500 * ms)
    bp.gpio("WAKE").low()


def slow_run(pod, bp, with_plan, seconds, drift_ppm, **kw):
    """A run with a `seconds` sleep whose capture clock runs `drift_ppm` fast: the second edge is seen late."""
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, int(seconds * 1e6)])
    n = int(seconds * RATE * (1 + drift_ppm * 1e-6)) + 2000
    arm(pod, {3: [(0.0, 1), (seconds * (1 + drift_ppm * 1e-6), 0)]}, n=n, **kw)
    return (slow_1s if seconds == 1.0 else slow_half)(bp)


def test_a_captured_run_without_the_clock_correction_cannot_pass_assert_timing(with_plan):
    """No hard step, so the pod took no sync edges and sent no ppm: at 39 ppm a 1 s step is 39 us off in the
    capture, outside the match window. It must not pass on the pod's own lateness."""
    pod, bp = make()
    r = slow_run(pod, bp, with_plan, 1.0, 39)
    assert r.capture.ppm is None
    cr = r.assert_timing(5 * us)
    assert cr.status == "inconclusive" and "clock" in cr.message
    assert r.verdict == "inconclusive"


def test_the_capture_window_follows_the_unknown_clock_drift(with_plan):
    pod, bp = make()
    r = slow_run(pod, bp, with_plan, 0.5, 39)
    assert r.steps[1].measured is not None                         # matched although 19 us off
    assert r.assert_timing(5 * us).status == "inconclusive"        # 100 ppm of 0.5 s is more than 5 us
    assert r.assert_timing(100 * us).status == "passed"            # a tolerance above the unknown drift


def test_with_the_pods_ppm_the_same_run_is_judged(with_plan):
    pod, bp = make()
    r = slow_run(pod, bp, with_plan, 1.0, 39, ppm=39.0)
    assert r.steps[1].measured is not None and abs(r.steps[1].measured_offset) < 1e-6
    assert r.assert_timing(5 * us).status == "passed"


def test_a_step_the_capture_should_show_but_did_not_match_is_inconclusive(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, {3: [(0.0, 1)]})                                      # the falling edge never came
    r = pulse(bp)
    assert r.steps[1].measured is None and r.steps[1].capture_missed
    assert r.assert_timing(5 * us).status == "inconclusive"


@on_pod(capture=True)
def slow_tol(bp):
    bp.gpio("WAKE").high()
    sleep(1000 * ms, tol=5 * us)
    bp.gpio("WAKE").low()


def test_sleep_tol_without_the_clock_correction_is_inconclusive_not_passed(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1_000_000])
    arm(pod, {3: [(0.0, 1), (1.000039, 0)]}, n=1_002_100)
    r = slow_tol(bp)
    assert r.verdict == "inconclusive" and "clock correction" in r.verdict_reason
    arm(pod, {3: [(0.0, 1), (1.000039, 0)]}, n=1_002_100, ppm=39.0)
    assert slow_tol(bp).verdict == "passed"


def test_assert_timing_warns_when_the_policy_says_so(with_plan):
    pod, bp = make()
    bp.faults.set(timing="warn")
    r = hb_run(pod, bp, with_plan, {3: [(0.0, 1), (0.0010003, 0)]})
    with pytest.warns(BenchPodFaultWarning):
        cr = r.assert_timing(tol=0.1 * us)
    assert cr.status == "failed"


def test_stays_in_digital_and_strictness(with_plan):
    pod, bp = make()
    r = hb_run(pod, bp, with_plan, {3: [(0.0, 1), (0.0015, 0)], 7: [(-0.00005, 1)]})
    assert r.stays_in("HB", 1, 1, during=(0, 3 * ms))
    bp.faults.set(expect="warn")
    with pytest.warns(BenchPodFaultWarning):
        bad = r.stays_in("WAKE", 1, 1, during=(0, 3 * ms))
    assert bad.status == "failed" and bad.measured == pytest.approx(0.5, abs=0.01) and bad.at == pytest.approx(0.0015, abs=2e-6)
    ok = r.stays_in("WAKE", 1, 1, during=(0, 3 * ms), strictness=0.4)
    assert ok.passed


def test_stays_in_failure_raises_a_dut_fault(with_plan):
    pod, bp = make()
    r = hb_run(pod, bp, with_plan, {3: [(0.0, 1), (0.0015, 0)]})
    with pytest.raises(SequenceFaultError) as e:
        r.stays_in("WAKE", 1, 1, during=(0, 3 * ms))
    assert not isinstance(e.value, SequenceBenchError) and r.verdict == "failed"
    assert r.faults[-1].category == "expect" and r.faults[-1].owner == "dut"


def test_settles_within_on_the_adc(with_plan):
    pod, bp = make()

    @on_pod(capture={"la": [3], "adc": "ext"})
    def f(bp):
        bp.dac_output("5v", volts=2.0)
        sleep(3 * ms)
        bp.gpio("WAKE").low()
    with_plan({"cmd": "dac_out", "path": "5v", "v": 2000, "builtin": "dac_output"}, gpio(3, 0))
    bounded(pod, [0, 3000])
    ramp = [(0.0, 0), (0.0004, 100), (0.0006, 190), (0.0008, 198), (0.001, 200)]
    arm(pod, {}, n=4500, adc=adc_counts(400, ramp))
    r = f(bp)
    v200 = r.capture.adc.volts[-1]
    assert r.settles_within("ext", v200, tol=0.1, within=1.2 * ms, after=step("dac_output")).passed
    bp.faults.set(expect="ignore")
    bad = r.settles_within("ext", v200, tol=0.1, within=0.3 * ms, after=0.0)
    assert bad.status == "failed" and bad.measured > 0.3e-3
    never = r.settles_within("ext", v200 + 1, tol=0.01, within=3 * ms)
    assert never.status == "failed" and "did not settle" in never.message


def test_responds_within(with_plan):
    pod, bp = make()
    r = hb_run(pod, bp, with_plan, {3: [(0.0, 1), (0.001, 0)], 7: [(0.0004, 1)]})
    assert r.responds_within("HB", rising, within=500 * us, after=step(0)).measured == pytest.approx(0.0004, abs=2e-6)
    bp.faults.set(expect="ignore")
    late = r.responds_within("HB", rising, within=100 * us, after=step("gpio.high"))
    assert late.status == "failed"
    none = r.responds_within("HB", falling, within=500 * us, after=0.0)
    assert none.status == "failed" and "no falling edge" in none.message


def test_cycle_time(with_plan):
    pod, bp = make()
    ch = {3: [(0.0, 1), (0.001, 0)], 7: [(0.0, 1), (0.0005, 0), (0.001, 1), (0.0015, 0), (0.002, 1), (0.0025, 0),
                                         (0.00305, 1), (0.0035, 0)]}
    r = hb_run(pod, bp, with_plan, ch)
    assert r.cycle_time("HB", 1 * ms, tol=100 * us, during=(0, 3.4 * ms)).passed
    bp.faults.set(expect="ignore")
    bad = r.cycle_time("HB", 1 * ms, tol=20 * us, during=(0, 3.4 * ms))
    assert bad.status == "failed" and bad.measured == pytest.approx(50e-6, abs=3e-6)
    few = r.cycle_time("HB", 1 * ms, tol=20 * us, during=(0, 1.2 * ms))
    assert few.status == "failed" and "no cycle" in few.message


def test_checks_without_data_are_inconclusive(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    arm(pod, {}, n=500)
    r = pulse(bp)
    with pytest.warns(BenchPodFaultWarning, match="inconclusive"):
        cr = r.stays_in("WAKE", 0, 1, during=(0, 50 * ms))
    assert cr.inconclusive and not cr and r.verdict == "inconclusive" and "not inside the capture" in r.verdict_reason
    with pytest.warns(BenchPodFaultWarning):
        assert r.stays_in("ext", 0, 1).inconclusive                  # no ADC trace in this capture


def test_unknown_signal_and_bad_arguments(with_plan):
    pod, bp = make()
    r = hb_run(pod, bp, with_plan, {3: [(0.0, 1)]})
    with pytest.raises(ValueError, match="unknown signal"):
        r.stays_in("NOPE", 0, 1)
    with pytest.raises(ValueError, match="strictness"):
        r.stays_in("WAKE", 0, 1, strictness=2)
    with pytest.raises(ValueError, match="no step matches"):
        r.settles_within("WAKE", 1, tol=0.1, within=1 * ms, after=step("power_on"))
    with pytest.raises(ValueError, match="rising or falling"):
        r.responds_within("WAKE", "up", within=1 * ms)
    assert line(3).by == "line"


# -- tolerances ------------------------------------------------------------------------------------

@on_pod(capture=True)
def tolerant(bp):
    bp.gpio("WAKE").high()
    sleep(1 * ms, tol=5 * us)
    bp.gpio("WAKE").low()


def test_sleep_tol_is_blanked_out_of_the_source():
    assert "tol=" not in tolerant.source and "sleep(1 * ms" in tolerant.source
    assert tolerant._program.step_tols == {tolerant.line_offset + 4: pytest.approx(5e-6)}


def test_tol_must_be_constant():
    with pytest.raises(Exception, match="constant time"):
        from embeddedci.benchpod import on_pod_source
        on_pod_source("def f(bp, t):\n    sleep(1 * ms, tol=t)\n")


def test_tolerance_checked_after_a_captured_run(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, {3: [(0.0, 1), (0.0010009, 0)]})
    r = tolerant(bp)                                      # 0.9 us error, 5 us tolerance
    assert r.steps[1].tol == pytest.approx(5e-6) and r.verdict == "passed"
    arm(pod, {3: [(0.0, 1), (0.001012, 0)]})
    with pytest.raises(SequenceBenchError, match="tolerance") as e:                   # 12 us error
        tolerant(bp)
    assert e.value.result.verdict == "error" and e.value.faults[0].category == "timing"


def test_max_misses(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, {3: [(0.0, 1), (0.001012, 0)]})
    bp.faults.set(timing=timing(max_misses=1))
    with pytest.warns(BenchPodFaultWarning):
        r = tolerant(bp)
    assert r.verdict == "passed" and "allowed timing misses" in r.faults[0].action
    pod.step_overrides[0] = {"level": "bounded", "effect_us": 0, "resource": "fpga"}

    @on_pod(capture=True)
    def two(bp):
        bp.gpio("WAKE").high()
        sleep(1 * ms, tol=5 * us)
        bp.gpio("WAKE").low()
        sleep(1 * ms, tol=5 * us)
        bp.gpio("WAKE").high()
    with_plan(gpio(3, 1), gpio(3, 0), gpio(3, 1))
    arm(pod, {3: [(0.0, 1), (0.001012, 0), (0.002030, 1)]})
    with pytest.raises(SequenceBenchError, match="more than 1 timing misses"):
        two(bp)


def test_tol_without_capture_warns(with_plan):
    pod, bp = make()

    @on_pod
    def f(bp):
        bp.gpio("WAKE").high()
        sleep(1 * ms, tol=5 * us)
        bp.gpio("WAKE").low()
    with pytest.warns(BenchPodFaultWarning, match="only checked in a measured run"):
        f(bp)


def test_tolerance_without_evidence_is_inconclusive(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    arm(pod, {}, error={"reason": "overflow", "message": "PSRAM too slow"})
    with pytest.warns(BenchPodFaultWarning, match="inconclusive"):
        r = tolerant(bp)
    assert r.verdict == "inconclusive" and "has a tolerance but was not measured" in r.verdict_reason


# -- retry and attempts ------------------------------------------------------------------------------

def test_retry_keeps_every_attempt(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    bp.faults.set(timing="retry(2)")
    arm(pod, {3: [(0.0, 1), (0.001012, 0)]})
    with pytest.warns(BenchPodFaultWarning), pytest.raises(SequenceBenchError):
        tolerant(bp)
    assert pod.runs == 3
    pod.runs = 0
    arm(pod, {3: [(0.0, 1), (0.0010005, 0)]})
    r = tolerant(bp)
    assert r.attempt == 1 and r.attempts == []


def test_retry_then_pass(with_plan, tmp_path):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    bp.faults.set(timing="retry(2)")
    arm(pod, {3: [(0.0, 1), (0.001012, 0)]})
    orig = seq_core._read_capture
    calls = []

    def flaky(b, result):
        calls.append(1)
        if len(calls) == 2:
            pod.capture_words = words(N, {3: [(0.0, 1), (0.0010004, 0)]})
        orig(b, result)
    seq_core._read_capture = flaky
    try:
        with pytest.warns(BenchPodFaultWarning, match="retried"):
            r = tolerant(bp)
    finally:
        seq_core._read_capture = orig
    assert r.attempt == 2 and len(r.attempts) == 1 and r.verdict == "passed"
    assert r.attempts[0].faults[0].category == "timing"
    path = r.save(tmp_path / "run.seq.json.gz")
    back = SequenceResult.load(path)
    assert back.attempt == 2 and len(back.attempts) == 1 and back.attempts[0].faults[0].category == "timing"


# -- save / load -----------------------------------------------------------------------------------

def test_save_load_and_reevaluate(with_plan, tmp_path):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])

    @on_pod(capture={"la": [3], "adc": "ext"})
    def f(bp):
        bp.gpio("WAKE").high()
        sleep(1 * ms)
        bp.gpio("WAKE").low()
    arm(pod, {3: [(0.0, 1), (0.0010004, 0)], 7: [(0.0004, 1)]}, adc=adc_counts(40, [(0.0, 10), (0.0002, 90)]))
    r = f(bp)
    r.assert_timing(5 * us)
    path = r.save(tmp_path / "x.seq.json.gz")
    back = SequenceResult.load(path)
    assert back.reevaluated and back.name == "f" and back.source == r.source and back.firmware == "4.1.0"
    assert back.wiring_names["WAKE"] == "LA3" and back.plan and back.options["capture"]["adc"] == "ext"
    assert back.capture.la.words == r.capture.la.words and back.capture.adc.counts == r.capture.adc.counts
    assert back.capture.la.t0 == r.capture.la.t0
    assert [s.measured for s in back.steps] == [s.measured for s in r.steps]
    cr = back.responds_within("HB", rising, within=500 * us, after=step(0))
    assert cr.passed and cr.reevaluated
    assert back.stays_in("ext", -1, 5).passed
    assert not any(c.reevaluated for c in back.capture_checks[:1])
    assert r.capture_checks[0].reevaluated is False


def test_a_saved_run_keeps_no_absolute_source_path(tmp_path, monkeypatch):
    import os

    from embeddedci.benchpod.sequences.store import dump_result

    pod, bp = make()
    r = pulse(bp)
    assert os.path.isabs(r.filename)
    monkeypatch.chdir(os.path.dirname(r.filename))
    assert dump_result(r)["program"]["filename"] == os.path.basename(r.filename)
    monkeypatch.chdir(tmp_path)
    assert dump_result(r)["program"]["filename"] == os.path.basename(r.filename)      # outside: the name only
    assert r.filename.startswith("/") or ":" in r.filename                              # the result itself keeps it


def test_load_refuses_other_files(tmp_path):
    p = tmp_path / "x.gz"
    p.write_bytes(b"not gzip")
    with pytest.raises(Exception, match="not a saved sequence run"):
        SequenceResult.load(p)
    import gzip
    q = tmp_path / "y.gz"
    q.write_bytes(gzip.compress(b'{"format": "other"}'))
    with pytest.raises(Exception, match="not a saved sequence run"):
        SequenceResult.load(q)


def test_no_warning_noise_on_a_clean_measured_run(with_plan):
    pod, bp = make()
    with_plan(gpio(3, 1), gpio(3, 0))
    bounded(pod, [0, 1000])
    arm(pod, {3: [(0.0, 1), (0.001, 0)]})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert pulse(bp).verdict == "passed"


# -- the engine plan (needs wasmtime) -----------------------------------------------------------

def test_real_plan_drives_the_matching():
    pytest.importorskip("wasmtime")
    pod, bp = make()
    arm(pod, {3: [(0.0, 1), (0.0010004, 0)]})
    bounded(pod, [0, 1000])
    r = pulse(bp)
    assert pod.capture_requests[0]["la"] == ["LA3"]
    assert r.plan and r.steps[0].measured == pytest.approx(0.0, abs=2e-6)
    assert r.steps[1].measured_offset == pytest.approx(0.4e-6, abs=1.5e-6)


# -- capture as a step, fault sets and stimulus in the result ------------------------------------

CAPTURE_STEP = '''def alarm(bp):
    bp.gpio("WAKE").high()
    sleep(10 * ms)
    bp.capture(la=["HB"], trigger=rising("HB"), pre=1 * ms, post=2 * ms, timeout=50 * ms)
    bp.gpio("WAKE").low()
'''


def test_capture_step_needs_the_feature():
    pod, bp = make(features_rev=41)
    from embeddedci.benchpod.sequences import on_pod_source
    fn = on_pod_source(CAPTURE_STEP)
    with pytest.raises(UnsupportedFeatureError, match="bp.capture"):
        fn(bp)


def test_capture_step_result_has_its_window_and_trigger():
    pod, bp = make(features_rev=44)
    from embeddedci.benchpod.sequences import on_pod_source
    pod.capture_words = words(N, {7: [(0.0105, 1)]})
    rep = report(N)
    rep.update({"step": 2, "window_us": [9500.0, 12512.5],
                "trigger": {"kind": "rising", "la": 7, "timeout_us": 50000, "triggered": True, "exact": True,
                            "t_us": 10512.5, "sample": 10612}})
    pod.capture_report = rep
    pod.result_extra = {"capture": rep}
    r = on_pod_source(CAPTURE_STEP)(bp)
    cap = r.capture
    assert cap.step == 2 and cap.window_us == [9500.0, 12512.5]
    assert cap.trigger["triggered"] is True and cap.trigger["t_us"] == 10512.5
    assert not [f for f in r.faults if f.category == "capture"]       # no "step times were not measured"


def test_capture_timeout_is_a_dut_fault_that_fails():
    from embeddedci.benchpod.sequences.faults import DEFAULTS
    from embeddedci.benchpod.sequences.result import SequenceFault
    assert DEFAULTS["capture_timeout"] == "fail"
    assert SequenceFault(category="capture_timeout", message="no edge").owner == "dut"


def test_result_gives_fault_sets_stimuli_and_the_sensor_tick():
    pod, bp = make(features_rev=44)
    pod.result_extra = {
        "fault_sets": [{"name": "bad_link", "line": 3, "switches": [{"on": True, "source": "step", "t_us": 10000.0,
                                                                      "step": 4, "took_us": 310.0}],
                        "switch_count": 1, "noop": 0}],
        "stimuli": [{"target": "env.temperature_c", "name": "warm", "line": 5, "start_us": 0.0, "duration_us": 1e6,
                     "ticks": 20, "late_ticks": 0, "stopped": "run_end", "last": 31.5}],
        "sensor_tick": {"tick_hz": 50, "ticks": 20, "slipped": 0, "max_slip_us": 3, "max_us": 2600,
                        "planned_us": 3200, "errors": 0}}

    @on_pod
    def f(bp):
        bp.gpio("WAKE").high()

    r = f(bp)
    assert r.fault_sets[0]["name"] == "bad_link" and r.stimuli[0]["target"] == "env.temperature_c"
    assert r.sensor_tick["tick_hz"] == 50 and r.sensor_tick["planned_us"] == 3200
    plain = make()[1]
    assert f(plain).fault_sets == [] and f(plain).stimuli == [] and f(plain).sensor_tick is None
