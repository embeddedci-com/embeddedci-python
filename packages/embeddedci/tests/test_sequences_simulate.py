"""``fn.simulate()``: an ``@on_pod`` program run on the host, planned by the pod's compiler and run by the pod's own
executor (the bundled WASM engine, on a virtual clock), on scripted inputs. Times are the executor's: an edge is seen
to within the FPGA's 41.7 ns clock, bytes and frames a poll later, a read after the command's modeled duration."""

from __future__ import annotations

import pytest

pytest.importorskip("wasmtime")

from embeddedci.benchpod import (SequenceCompileError, SequenceFaultError, SequenceResult,  # noqa: E402
                                 SequenceSimulationError, Wiring, ms, on_pod, on_pod_source, us)
from embeddedci.benchpod.pod import (at, check, deadline, fail, monitor, rising, falling, safe_state,  # noqa: E402,F401
                                     prepare, sleep)
from embeddedci.benchpod.sequences import store  # noqa: E402

WIRING = Wiring.coerce({"version": 2, "supply": "3v3", "uart_rx": 6, "uart_tx": 8, "i2c_sda": 1, "i2c_scl": 2, "signals": [
    {"name": "WAKE", "la": 3, "direction": "output"},
    {"name": "READY", "la": 4, "direction": "input"},
    {"name": "ESTOP", "la": 5, "direction": "input"},
    {"name": "BOOT0", "la": 7, "direction": "output"},
    {"name": "WDI", "la": 9, "direction": "output"},
    {"name": "NRST_OUT", "la": 10, "direction": "input"}]})


def _sim(fn, *args, **kwargs):
    """The result, raised or not."""
    try:
        return fn.simulate(*args, wiring=WIRING, **kwargs), None
    except SequenceFaultError as exc:
        return exc.result, exc


# ---- a straight program --------------------------------------------------------------------------------------

@on_pod
def pulse_and_ack(bp, width=1 * ms):
    bp.gpio("WAKE").high()
    sleep(width)
    bp.gpio("WAKE").low()
    bp.wait_for(rising("READY"), timeout=10 * ms)
    sleep(100 * us)
    v = bp.gpio("READY").read()
    check(v == 1, "READY high after the ack")
    return v


def test_a_straight_program_runs_on_the_plans_times():
    r, err = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    assert err is None and isinstance(r, SequenceResult)
    assert r.simulated is True and r.status == "done" and r.ok and r.value == 1
    body = [s for s in r.steps if s.section == "body"]
    assert [s.cmd for s in body] == ["gpio", "gpio", "wait_for", "gpio"]
    assert body[0].planned == pytest.approx(0)
    assert body[1].planned == pytest.approx(1e-3)
    wait = body[2]
    assert wait.event_time == pytest.approx(3e-3, abs=1e-7)    # the FPGA's edge latch: a 41.7 ns clock
    assert wait.waited == pytest.approx(2e-3, abs=5e-5)        # counted from the latch, set a little before the plan
    assert body[3].planned == pytest.approx(3.1e-3, abs=1e-7)  # 100 us after the edge, as on the pod
    assert all(abs(s.late or 0) < 1e-6 for s in r.steps)       # the virtual pod keeps its bounded steps to a microsecond
    assert r.checks and r.checks[0].ok
    assert "simulated" in r.table()


def test_the_line_numbers_are_the_files():
    r, _ = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    first = next(s for s in r.steps if s.section == "body")
    assert first.line == pulse_and_ack.line_offset + 3


def test_arguments_change_the_times():
    r, _ = _sim(pulse_and_ack, 2 * ms, inputs={"READY": [(0, 0), (5 * ms, 1)]})
    body = [s for s in r.steps if s.section == "body"]
    assert body[1].planned == pytest.approx(2e-3)


def test_a_wait_that_times_out_fails_like_on_the_pod():
    r, err = _sim(pulse_and_ack, inputs={"READY": 0})
    assert isinstance(err, SequenceFaultError) and err.result is r
    f = r.faults[0]
    assert f.category == "wait_timeout" and "no rising edge on LA4 within 10000 us" in f.message
    assert r.status == "failed" and r.value is None


def test_an_edge_before_the_wait_does_not_count():
    r, err = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (0.5 * ms, 1), (0.6 * ms, 0), (4 * ms, 1)]})
    assert err is None
    wait = next(s for s in r.steps if s.cmd == "wait_for")
    assert wait.event_time == pytest.approx(4e-3, abs=1e-7)


def test_a_failed_check_is_a_check_fault():
    r, err = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1), (3.05 * ms, 0)]})
    assert err is not None
    assert r.faults[0].category == "expect" and r.faults[0].message == "READY high after the ack" and len(r.faults) == 1
    assert r.checks[0].ok is False


def test_a_missing_input_says_which():
    with pytest.raises(SequenceSimulationError, match="READY"):
        pulse_and_ack.simulate(wiring=WIRING)


def test_the_pods_compile_errors_come_first():
    src = "def f(bp):\n    while bp.gpio('READY').read() == 0:\n        sleep(1 * ms)\n"
    with pytest.raises(SequenceCompileError):
        on_pod_source(src).simulate(wiring=WIRING)


# ---- acceptance-style programs -----------------------------------------------------------------------------------

@on_pod
def bootloader(bp):
    with prepare():
        bp.can.start(500000)
    try:
        bp.power_off("3v3")
        sleep(50 * ms)
        bp.gpio("BOOT0").high()
        bp.power_on("3v3")
        sleep(5 * ms)
        bp.reset_target(100 * us)
        sleep(2 * ms)
        bp.uart.wait_for(b"\x79", timeout=20 * ms)
        at(60 * ms)
        bp.gpio("BOOT0").low()
    finally:
        bp.power_off("3v3")


def test_uart_bytes_end_a_uart_wait():
    r, err = _sim(bootloader, inputs={"uart": [(40 * ms, b"\x1f"), (58 * ms, b"\x00\x79")]})
    assert err is None, err
    w = next(s for s in r.steps if s.cmd == "uart.wait_for")
    assert w.planned == pytest.approx(57e-3)
    assert w.event_time == pytest.approx(58e-3, abs=1e-4)      # the poll that reads the bytes comes a little later
    low = [s for s in r.steps if s.section == "body"][-1]
    assert low.planned == pytest.approx(118e-3, abs=1e-4)      # at() after a wait counts from the poll that saw it
    fin = [s for s in r.steps if s.section == "finally"]
    assert fin and fin[0].cmd == "target_power"


def test_bytes_that_never_come_time_out():
    r, err = _sim(bootloader, inputs={"uart": [(10 * ms, b"\x79")]})       # before the wait: not seen
    assert err is not None and r.faults[0].category == "wait_timeout"
    assert r.faults[0].message == "bp.uart.wait_for: the bytes did not come within the timeout"
    assert [s.section for s in r.steps if s.cmd == "target_power"][-1] == "finally"


@on_pod
def bms_wake(bp):
    with prepare():
        bp.can.start(500000)
    bp.power_on("5v")
    sleep(3 * ms)
    bp.gpio("WAKE").high()
    bp.can.write(0x100, b"\x01")
    bp.can.wait_for(0x101, timeout=50 * ms, data=b"\xAA")
    sleep(1 * ms)
    v = bp.adc_read("ext")
    check(v > 1.0, "analog out")
    return v


def test_a_can_frame_ends_a_can_wait_and_the_adc_read_follows_it():
    r, err = _sim(bms_wake, inputs={"can": [(5 * ms, 0x101, b"\x00"), (7 * ms, 0x101, b"\xAA\x02")],
                                     "ext": [(0, 0.0), (7.5 * ms, 1.8)]})
    assert err is None, err
    assert r.value == pytest.approx(1.8)
    w = next(s for s in r.steps if s.cmd == "can.wait_for")
    assert w.event_time == pytest.approx(7e-3, abs=1e-4)
    adc = next(s for s in r.steps if s.cmd == "adc_read")
    assert adc.planned == pytest.approx(8e-3, abs=1e-4)


@on_pod
def watchdog(bp, period=10 * ms, n=20):
    for i in range(n):
        bp.gpio("WDI").pulse(10 * us, 1)
        k = i
        sleep(period)
    bp.wait_for(falling("NRST_OUT"), timeout=2000 * ms)
    return k


def test_a_loop_lists_every_occurrence_and_the_wait_after_it():
    r, err = _sim(watchdog, inputs={"NRST_OUT": [(0, 1), (1.4, 0)]})
    assert err is None, err
    pulses = [s for s in r.steps if s.cmd == "la_step"]
    assert [s.iter for s in pulses] == [(k,) for k in range(20)]
    assert pulses[1].planned - pulses[0].planned == pytest.approx(10e-3, abs=50e-6)
    w = next(s for s in r.steps if s.cmd == "wait_for")
    assert w.event_time == pytest.approx(1.4) and r.value == 19


def test_more_than_128_occurrences_are_counted():
    r, err = _sim(watchdog, 1 * ms, 200, inputs={"NRST_OUT": [(0, 1), (0.3, 0)]})
    assert err is None, err
    # the pod keeps 128 occurrences in full; each carries its timing, so the 24 KB result has no room left for the
    # per-step counts either (the executor cuts them, as the pod would)
    assert r.steps_truncated is not None and r.steps_truncated.dropped > 0
    assert len(r.steps) <= 128


# ---- flow, deadlines, polled waits ------------------------------------------------------------------------------

@on_pod
def poll_ready(bp):
    x = 0
    with deadline(20 * ms):
        while bp.gpio("READY").read() == 0:
            x = x + 1
            sleep(1 * ms)
    if bp.gpio("READY").read() == 1:
        bp.gpio("WAKE").high()
    else:
        bp.gpio("WAKE").low()
    return x


def test_a_while_loop_ends_on_its_condition():
    r, err = _sim(poll_ready, inputs={"READY": [(0, 0), (4.5 * ms, 1)]})
    assert err is None, err
    assert r.value == 5
    dl = next(s for s in r.steps if s.cmd == "deadline")
    assert dl.ok and not dl.expired


def test_a_deadline_ends_its_block_and_the_program_goes_on():
    r, err = _sim(poll_ready, inputs={"READY": 0})
    assert err is None, err
    dl = next(s for s in r.steps if s.cmd == "deadline")
    assert dl.expired and dl.ok
    wake = [s for s in r.steps if s.cmd == "gpio" and s.line == poll_ready.line_offset + 11]
    assert wake, "the else arm ran"
    assert 18 <= r.value <= 21


@on_pod
def deadline_fault(bp):
    with deadline(5 * ms, fault=True):
        while bp.gpio("READY").read() == 0:
            sleep(100 * us)


def test_a_deadline_with_fault_fails_the_run():
    r, err = _sim(deadline_fault, inputs={"READY": 0})
    assert err is not None and r.faults[0].category == "deadline"
    assert r.faults[0].message == "the deadline ran out"


@on_pod
def poll_adc(bp):
    bp.gpio("WAKE").high()
    bp.wait_for(bp.adc_read("ext") > 2.0, timeout=50 * ms, every=500 * us)
    bp.gpio("WAKE").low()


def test_a_polled_wait_reads_on_its_every_and_meets_the_condition():
    r, err = _sim(poll_adc, inputs={"ext": [(0, 0.5), (12.2 * ms, 2.5)]})
    assert err is None, err
    w = next(s for s in r.steps if s.cmd == "wait_for")
    assert w.ok and 12.2e-3 <= w.event_time <= 12.8e-3
    low = [s for s in r.steps if s.cmd == "gpio"][-1]
    assert low.planned >= w.event_time


def test_a_polled_wait_times_out():
    r, err = _sim(poll_adc, inputs={"ext": 0.5})
    assert err is not None and r.faults[0].category == "wait_timeout"
    assert r.faults[0].message == "bp.wait_for: the condition was not met within its timeout"


# ---- safety: monitors, safe_state, max_duration -----------------------------------------------------------------

@on_pod
def guarded(bp):
    with safe_state():
        bp.gpio("WAKE").low()
    try:
        monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state", name="estop")
        bp.gpio("WAKE").high(max_duration=30 * ms)
        sleep(20 * ms)
        bp.gpio("WAKE").release()
        sleep(5 * ms)
    finally:
        bp.gpio("BOOT0").low()


def test_a_quiet_monitor_lets_the_run_finish():
    r, err = _sim(guarded, inputs={"ESTOP": 0})
    assert err is None, err
    m = r.monitors[0]
    assert m.samples == pytest.approx(250, abs=2) and m.violations == 0 and not m.tripped
    md = r.max_duration[0]
    assert md.output == "LA3" and not md.expired and md.reset is None      # release() cleared it: the pod notes no reset
    assert r.safe_state is None


def test_a_monitor_trips_safe_state_then_finally():
    r, err = _sim(guarded, inputs={"ESTOP": [(0, 0), (7.05 * ms, 1)]})
    assert err is not None and r.faults[0].category == "monitor"
    assert r.monitors[0].tripped and r.monitors[0].first_violation == pytest.approx(7.1e-3, abs=2e-5)   # the sample's slip
    assert r.safe_state is not None and r.safe_state.reason == "monitor"
    assert r.safe_state.trigger == pytest.approx(7.1e-3, abs=2e-5)
    secs = [s.section for s in r.steps]
    assert "safe_state" in secs and secs.index("safe_state") < secs.index("finally")
    assert not any(s.ok and s.section == "body" and s.planned and s.planned > 7.1e-3 for s in r.steps)


@on_pod
def held_too_long(bp):
    with safe_state():
        bp.dac_output("3v3", 0)
    bp.dac_output("3v3", 1.5, max_duration=10 * ms)
    sleep(15 * ms)
    bp.dac_output("3v3", 0)


def test_an_output_held_past_its_max_duration_trips():
    r, err = _sim(held_too_long)
    assert err is not None and r.faults[0].category == "max_duration"
    md = r.max_duration[0]
    assert md.expired and md.reset == pytest.approx(10e-3, abs=5e-5) and md.output == "dac:3v3"   # the reset's own write
    assert md.late is not None and 0 < md.late < 5e-5
    assert r.safe_state.reason == "max_duration" and r.safe_state.trigger == pytest.approx(10e-3, abs=5e-5)


def test_the_run_timeout_stops_the_body():
    @on_pod(timeout=0.05)
    def slow(bp):
        bp.wait_for(rising("READY"), timeout=1000 * ms)

    with pytest.warns(Warning, match="inconclusive"):
        r, err = _sim(slow, inputs={"READY": 0})
    assert r.faults[0].category == "timeout" and r.faults[0].message == "the run exceeded its timeout"
    assert r.status == "failed" and r.verdict == "inconclusive"


# ---- start_on, replies, the fault policy, saving ---------------------------------------------------------------

def test_start_on_puts_t0_on_the_edge():
    @on_pod(start_on=rising("READY"), start_timeout=0.05)
    def started(bp):
        bp.gpio("WAKE").high()
        sleep(1 * ms)
        v = bp.gpio("ESTOP").read()
        return v

    r, err = _sim(started, inputs={"READY": [(0, 0), (12 * ms, 1)], "ESTOP": [(0, 0), (12.5 * ms, 1)]})
    assert err is None, err
    assert r.t0_source == "start_on" and r.start_on.seen and r.start_on.waited == pytest.approx(12e-3, abs=5e-6)
    assert r.value == 1                          # read at t0 + 1 ms or later: inputs' 13 ms
    r2, err2 = _sim(started, inputs={"READY": 0, "ESTOP": 0})
    assert err2 is not None and r2.faults[0].category == "start_timeout"


def test_replies_fill_the_data_of_reply_calls():
    @on_pod
    def scan(bp):
        bp.i2c.start()
        r = bp.i2c.read(0x48, 2)
        bp.i2c.stop()

    r, err = _sim(scan, replies={"i2c.read": {"data": [1, 2]}})
    assert err is None, err
    step = next(s for s in r.steps if s.cmd == "i2c_transfer" or (s.value and "data" in s.value))
    assert step.value == {"data": [1, 2]}


def test_the_fault_policy_applies():
    @on_pod(faults={"wait_timeout": "warn"})
    def lenient(bp):
        bp.wait_for(rising("READY"), timeout=1 * ms)

    with pytest.warns(Warning):
        r = lenient.simulate(wiring=WIRING, inputs={"READY": 0})
    assert r.faults[0].category == "wait_timeout" and r.faults[0].action == "warn"


def test_assert_timing_refuses_a_simulated_result():
    r, _ = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    with pytest.raises(SequenceSimulationError, match="simulated"):
        r.assert_timing()


def test_a_saved_simulated_result_stays_simulated(tmp_path):
    r, _ = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    path = store.save_result(r, tmp_path / "run.seq.json.gz")
    back = store.load_result(path)
    assert back.simulated is True and [s.planned for s in back.steps] == [s.planned for s in r.steps]
    assert back.simulator == r.simulator == "executor"


def test_bad_inputs_are_refused():
    with pytest.raises(SequenceSimulationError, match="list of"):
        pulse_and_ack.simulate(wiring=WIRING, inputs={"READY": [1, 2]})
    with pytest.raises(SequenceSimulationError, match="time"):
        pulse_and_ack.simulate(wiring=WIRING, inputs={"READY": [(-1, 1)]})


# ---- small differences from the pod (review L21) -----------------------------------------------------------------

def _value(src, **kw):
    return on_pod_source(src).simulate(wiring=WIRING, **kw).value


def test_round_with_digits_rounds_like_the_pod_not_like_python():
    # the pod scales, rounds half to even and scales back: 1.15 * 10 is exactly 11.5, so 1.2 (Python's round gives 1.1)
    assert _value("def f(bp):\n    return round(1.15, 1)\n") == pytest.approx(1.2)
    assert _value("def f(bp):\n    return round(1234.0, -2)\n") == pytest.approx(1200.0)
    assert _value("def f(bp):\n    return round(2.5)\n") == 2.0


def test_round_digits_out_of_range_is_refused_like_the_pod():
    with pytest.raises((SequenceCompileError, SequenceSimulationError), match="digits must be -15..15"):
        _value("def f(bp):\n    v = round(2.5, 20)\n    bp.dac_output('cal1', v)\n")


def test_a_condition_on_lists_cannot_be_evaluated_like_on_the_pod():
    # the executor's expressions are numbers: a list in a condition is the pod's "could not be evaluated" fault
    src = "def f(bp):\n    if [1, 2] == [1, 2]:\n        return 1\n    return 0\n"
    with pytest.warns(Warning, match="inconclusive"):
        r = on_pod_source(src).simulate(wiring=WIRING)
    assert r.status == "failed" and "a condition could not be evaluated" in r.faults[0].message


def test_range_with_a_zero_step_is_refused_like_the_pod():
    with pytest.raises((SequenceCompileError, SequenceSimulationError), match="step other than 0"):
        _value("def f(bp, n=0):\n    for i in range(0, 5, n):\n        bp.gpio(3).high()\n")


# ---- an if's `and` chain stops at the first false part (as on the pod) ----------------------------------------

@on_pod
def gated_read(bp, ready=0):
    if ready and bp.adc_read("ext") > 1.0:
        bp.gpio("WAKE").high()
    return 1


def test_an_if_and_chain_skips_the_read_when_the_left_side_is_false():
    for ready, reads in ((0, 0), (1, 1)):
        r, err = _sim(gated_read, ready=ready, inputs={"ext": [(0, 2.0)]})
        assert err is None, err
        assert sum(1 for s in r.steps if s.cmd == "adc_read") == reads, (ready, r.steps)


# ---- a capture step and fault sets ---------------------------------------------------------------------------

CAPTURE_SRC = '''def with_capture(bp):
    bp.gpio("WAKE").low()
    sleep(2 * ms)
    bp.capture(la=["WAKE"], pre=1 * ms, post=1 * ms)
    bp.gpio("WAKE").high()
    sleep(1 * ms)
'''


def test_a_capture_step_is_skipped_by_the_simulation_and_the_run_goes_on():
    r, err = _sim(on_pod_source(CAPTURE_SRC))
    assert err is None and r.verdict == "passed"
    assert [(s.line, s.cmd) for s in r.steps] == [(2, "gpio.low"), (5, "gpio.high")] or len(r.steps) == 2


def test_fault_sets_are_refused_by_name_not_as_a_matching_problem():
    src = ('def with_set(bp):\n    with fault_set("n"):\n        bp.gpio("WAKE").low()\n    try:\n'
           '        fault_on("n")\n        sleep(1 * ms)\n    finally:\n        fault_off("n")\n')
    with pytest.raises(SequenceSimulationError, match=r"line 2: with fault_set\(\) .* not modeled"):
        on_pod_source(src).simulate(wiring=WIRING)


# ---- the executor and the model ---------------------------------------------------------------------------------

def test_the_pods_executor_runs_the_program_and_gives_it_timing():
    r, err = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    assert err is None, err
    assert r.simulator == "executor" and r.simulated is True
    gpio = next(s for s in r.steps if s.cmd == "gpio")
    assert gpio.late is not None and gpio.effect is not None       # the executor's timing: the model had none
    assert r.timing is not None and r.timing.bounded_steps >= 1
    assert "virtual clock" in r.table()


def test_an_engine_without_the_executor_uses_the_model(monkeypatch):
    from embeddedci.benchpod.sequences.engine import SequenceEngine
    monkeypatch.setattr(SequenceEngine, "can_simulate", property(lambda self: False))
    r, err = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    assert err is None, err
    assert r.simulator == "model" and r.simulated is True and r.value == 1
    assert all(s.late is None for s in r.steps)


def test_a_program_the_executor_refuses_falls_back_to_the_model(monkeypatch):
    from embeddedci.benchpod.sequences.engine import SequenceEngine
    monkeypatch.setattr(SequenceEngine, "simulate", lambda self, *a, **k: {"ok": False, "code": "seq_bad_option",
                                                                           "message": "not on the simulated pod"})
    r, err = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    assert err is None, err
    assert r.simulator == "model" and r.simulated is True and r.value == 1


def test_a_capture_is_left_out_of_the_executors_run():
    @on_pod(capture={"la": [3], "rate": 1_000_000, "post": 0.0005})
    def capturing(bp):
        bp.gpio("WAKE").high()
        sleep(1 * ms)
        bp.gpio("WAKE").low()

    r, err = _sim(capturing)
    assert err is None, err
    assert r.simulator == "executor" and r.capture is None


def test_input_values_reach_the_executor_exactly():
    @on_pod
    def read(bp):
        v = bp.adc_read("ext")
        check(v > 1.0000000000002, "above")
        return v

    r, err = _sim(read, inputs={"ext": 1.0000000000004})
    assert err is None, err                       # not rounded to 1.0 on the way in
    with pytest.raises(SequenceSimulationError, match="finite"):
        read.simulate(wiring=WIRING, inputs={"ext": float("nan")})


def test_a_result_saved_before_the_executor_loads_as_the_model(tmp_path):
    import gzip
    import json
    r, _ = _sim(pulse_and_ack, inputs={"READY": [(0, 0), (3 * ms, 1)]})
    path = store.save_result(r, tmp_path / "run.seq.json.gz")
    doc = json.loads(gzip.open(path, "rt").read())
    doc.pop("simulator")
    with gzip.open(path, "wt") as f:
        json.dump(doc, f)
    back = store.load_result(path)
    assert back.simulated and back.simulator == "model" and "the model's" in back.table()
