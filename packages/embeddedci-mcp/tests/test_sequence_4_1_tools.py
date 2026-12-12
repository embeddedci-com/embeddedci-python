"""4.1.0 additions to the sequence tools: fault sets, stimulus, capture as a step (their results and the
language text), BP0116 / BP0117 errors, and run_timeline. Fake pods only: nothing here touches hardware."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

SDK_TESTS = Path(__file__).resolve().parents[2] / "embeddedci" / "tests"
sys.path.insert(0, str(SDK_TESTS))
seq_fake = pytest.importorskip("seq_fake")
tl_fake = pytest.importorskip("tl_fake")

from embeddedci.benchpod import BenchPod, Wiring  # noqa: E402
from embeddedci.benchpod.sequences import core as seq_core  # noqa: E402
from embeddedci.benchpod.sequences import SequenceResult, load_engine  # noqa: E402

import embeddedci_mcp.guide as guide  # noqa: E402
import embeddedci_mcp.session as session_mod  # noqa: E402

from conftest import call  # noqa: E402

# a fake pod on this machine: no lease, and nothing to authenticate against the cloud
LOCAL_ONLY = dict(lease=False, **{"api_" + "key": "", "api_base": ""})

FAULT_SET = '''def brownout(bp):
    with fault_set("bad_link"):
        bp.gpio(3).low()
    try:
        sleep(10 * ms)
        fault_on("bad_link")
        sleep(5 * ms)
        fault_off("bad_link")
    finally:
        fault_off("bad_link")
'''

STIMULUS = '''def heat(bp):
    try:
        stimulus("env.temperature_c", hold(25, 100 * ms), ramp(25, 85, 1.0), name="warm")
        sleep(20 * ms)
    finally:
        stimulus_stop("env.temperature_c")
'''

CAPTURE_STEP = '''def alarm(bp):
    bp.gpio(3).high()
    sleep(10 * ms)
    bp.capture(la=[3, 6], trigger=rising(6), pre=1 * ms, post=2 * ms, timeout=50 * ms)
    bp.gpio(3).low()
    sleep(5 * ms)
'''


@pytest.fixture(autouse=True)
def _no_collection():
    seq_core.collect_results(None)
    yield


@pytest.fixture
def seq_pod(monkeypatch):
    pod = seq_fake.SeqPod(features_rev=44)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=pod, wiring=Wiring.preset(), **LOCAL_ONLY))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    return pod


def _engine():
    try:
        load_engine()
    except Exception:
        pytest.skip("the sequence engine (wasmtime) is not installed")


# -- the language text -------------------------------------------------------------------------

def test_the_language_resource_covers_the_new_features():
    for word in ("fault_set", "fault_on", "stimulus(", "bp.capture(", "capture_timeout", "BP0116", "BP0117",
                 "bp.can.fault", "run_timeline", "sensor_tick"):
        assert word in guide.SEQUENCES, word
    assert "run_timeline" in guide.GUIDE and "fault_set" in guide.GUIDE
    assert "—" not in guide.SEQUENCES                      # no em dashes in user-facing text


# -- check_sequence compiles the new statements ------------------------------------------------

DAC_STIMULUS = '''def sweep(bp):
    with setup():
        bp.dac_output("cal1", 0)
    try:
        stimulus("cal1", ramp(0, 1.5, 10 * ms), hold(1.5, 2 * ms))
        sleep(5 * ms)
    finally:
        stimulus_stop("cal1")
'''


@pytest.mark.parametrize("source", [FAULT_SET, DAC_STIMULUS, CAPTURE_STEP])
def test_check_sequence_accepts_fault_sets_stimulus_and_capture_steps(source):
    _engine()
    r = call("check_sequence", source=source)
    assert r.get("plan") is not None and r.get("steps_total", 1) >= 0


def test_check_sequence_refuses_a_fault_set_with_too_many_actions_as_a_tool_error():
    _engine()
    actions = "\n".join("        bp.gpio(%d).low()" % (1 + i % 3) for i in range(9))
    src = f'def f(bp):\n    with fault_set("x"):\n{actions}\n    try:\n        sleep(1 * ms)\n    finally:\n        fault_off("x")\n'
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=src)
    assert "line" in str(err.value)


# -- the result carries the new sections -------------------------------------------------------

def test_run_sequence_returns_fault_sets_stimuli_and_the_sensor_tick(seq_pod):
    seq_pod.result_extra = {
        "fault_sets": [{"name": "bad_link", "line": 2, "switch_count": 2, "noop": 0,
                        "switches": [{"on": True, "source": "step", "t_us": 10000.0, "step": 2, "took_us": 12.0},
                                     {"on": False, "source": "step", "t_us": 15000.0, "step": 3, "took_us": 11.0}]}],
        "stimuli": [{"target": "env.temperature_c", "name": "warm", "line": 3, "start_us": 0.0,
                     "duration_us": 1100000.0, "ticks": 2, "late_ticks": 1, "stopped": "step", "last": 25.4}],
        "sensor_tick": {"tick_hz": 50, "ticks": 2, "slipped": 1, "max_slip_us": 120, "max_us": 2600,
                        "planned_us": 3200, "errors": 0}}
    r = call("run_sequence", source=FAULT_SET)
    assert r["fault_sets"][0]["name"] == "bad_link" and r["fault_sets"][0]["switch_count"] == 2
    assert r["stimuli"][0]["target"] == "env.temperature_c" and r["sensor_tick"]["planned_us"] == 3200
    assert "fault set 'bad_link'" in r["summary"] and "late tick" in r["summary"] and "ticks more than 50 us late" in r["summary"]


def test_run_sequence_returns_the_capture_step_window_and_trigger(seq_pod):
    rep = {"la_rate_hz": 1_000_000.0, "la_samples": 3000, "la_t0_sample": -9000.0, "la": [3, 6], "step": 2,
           "window_us": [9000.0, 12012.5],
           "trigger": {"kind": "rising", "la": 6, "timeout_us": 50000, "triggered": False}}
    seq_pod.capture_report = rep
    seq_pod.result_extra = {"capture": rep}
    r = call("run_sequence", source=CAPTURE_STEP)
    cap = r["capture"]
    assert cap["step"] == 2 and cap["window_us"] == [9000.0, 12012.5] and cap["trigger"]["triggered"] is False
    assert "capture step: no rising edge on LA6" in r["summary"]


def test_a_capture_timeout_fault_is_a_device_failure(seq_pod):
    seq_pod.inject = [{"cat": "capture_timeout", "line": 4, "message": "no rising edge on LA6 within 50 ms"}]
    r = call("run_sequence", source=CAPTURE_STEP)
    assert r["verdict"] == "failed" and r["faults"][0]["category"] == "capture_timeout"
    assert r["faults"][0]["owner"] == "dut"


def test_bp0116_and_bp0117_come_back_as_a_fault_with_a_fix(seq_pod):
    from embeddedci.benchpod.errors import firmware_error
    for code, name in (("BP0116", "seq_fault_set_unavailable"), ("BP0117", "seq_stimulus_unavailable")):
        seq_pod.run_error = firmware_error("", cmd="sequence", code=code, values={
            "name": name, "reason": "too_many", "detail": "a program has at most 4", "line": 2, "step": 0})
        r = call("run_sequence", source=FAULT_SET)
        assert r["verdict"] == "error" and r["faults"][0]["code"] == code and r["faults"][0]["fix"]
        assert code in r["summary"] and "too_many" in r["summary"]
        seq_pod.run_error = None


# -- run_timeline ------------------------------------------------------------------------------

@pytest.fixture
def tl_pod(monkeypatch):
    t = tl_fake.FakeTime()
    tl_fake.install(monkeypatch, t)
    pod = tl_fake.TlPod(t)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=pod, wiring=Wiring.preset(), **LOCAL_ONLY))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    return pod


def test_run_timeline_stamps_each_item_on_the_pods_clock(tl_pod):
    r = call("run_timeline", lead_s=0.05, items=[
        {"call": "gpio.high", "args": {"pin": 3}},
        {"call": "gpio.low", "args": {"pin": 3}, "after_s": 0.001},
        {"call": "adc_read", "args": {"source": "ext"}, "after_s": 0.002}])
    assert r["verdict"] == "passed", r
    items = tl_pod.pushed()
    assert [i["bi"] for i in items[:2]] == ["gpio.high", "gpio.low"]
    assert items[1]["t_ns"] - items[0]["t_ns"] == 1_000_000
    assert r["timeline"]["items"] == 3 and r["timeline"]["late_arrivals"] == 0
    assert r["reads"][0]["item"] == 2 and r["reads"][0]["call"] == "adc_read" and r["reads"][0]["value"] == pytest.approx(3.3)


def test_run_timeline_at_s_and_the_end_commands(tl_pod):
    r = call("run_timeline", items=[{"call": "gpio.high", "args": {"pin": 3}},
                                    {"call": "gpio.low", "args": {"pin": 3}, "at_s": 0.004}],
             cleanup=[{"call": "gpio.low", "args": {"pin": 3}}],
             safe_state=[{"call": "gpio.low", "args": {"pin": 3}}])
    assert r["verdict"] == "passed"
    items = tl_pod.pushed()
    assert items[1]["t_ns"] - items[0]["t_ns"] == 4_000_000


def test_run_timeline_refuses_going_back_and_a_missing_argument(tl_pod):
    with pytest.raises(ToolError, match="before the previous item"):
        call("run_timeline", items=[{"call": "gpio.high", "args": {"pin": 3}},
                                    {"call": "gpio.low", "args": {"pin": 3}, "at_s": 0.01},
                                    {"call": "gpio.high", "args": {"pin": 3}, "at_s": 0.005}])
    with pytest.raises(ToolError, match="first item runs at the start"):
        call("run_timeline", items=[{"call": "gpio.high", "args": {"pin": 3}, "at_s": 0.01}])
    with pytest.raises(ToolError, match="needs the argument 'pin'"):
        call("run_timeline", items=[{"call": "gpio.high"}])
    with pytest.raises(ToolError, match="at_s or after_s"):
        call("run_timeline", items=[{"call": "gpio.high", "args": {"pin": 3}},
                                    {"call": "gpio.high", "args": {"pin": 3}, "at_s": 0.01, "after_s": 0.01}])


def test_run_timeline_reports_a_failed_command(tl_pod):
    tl_pod.inject = {1: {"cat": "bus", "line": 0, "code": "BP0042", "message": "I2C NACK"}}
    r = call("run_timeline", items=[{"call": "gpio.high", "args": {"pin": 3}},
                                    {"call": "gpio.low", "args": {"pin": 3}, "after_s": 0.001}])
    assert r["verdict"] == "failed" and r["faults"][0]["category"] == "bus"


def test_run_timeline_has_no_gpio_read(tl_pod):
    """A pin level read is not a timed command of the pod (the SDK cannot put it on a timeline): the tool does not offer it."""
    with pytest.raises(ToolError):
        call("run_timeline", items=[{"call": "gpio.read", "args": {"pin": 3}}])


def test_run_timeline_refuses_times_on_safe_state_and_cleanup(tl_pod):
    for key in ("safe_state", "cleanup"):
        with pytest.raises(ToolError, match=f"{key} item 0: {key} commands have no times"):
            call("run_timeline", items=[{"call": "gpio.high", "args": {"pin": 3}}],
                 **{key: [{"call": "gpio.low", "args": {"pin": 3}, "after_s": 0.01}]})


def test_run_timeline_power_on_sends_the_bare_timed_command(tl_pod):
    """power_on() reads the I/O voltage and applies the profile first, which cannot run inside a timeline."""
    r = call("run_timeline", items=[{"call": "power_on", "args": {"supply": "5v"}},
                                    {"call": "power_off", "args": {"supply": "5v"}, "after_s": 0.01}])
    assert r["verdict"] == "passed", r
    items = tl_pod.pushed()
    assert [i["req"]["cmd"] for i in items] == ["target_power", "target_power"]
    assert [i["req"]["enabled"] for i in items] == [True, False]


def _pin_functions(tl_pod, claimed):
    """la_pins answers a mode for the pins in `claimed` and none for the others."""
    real = tl_pod._handle

    def handle(req):
        if req["cmd"] == "gpio" and req.get("mode") in ("input", "output", "open_drain"):
            las = req["la"] if isinstance(req["la"], list) else [req["la"]]
            claimed.update({n: req["mode"] for n in las})
        if req["cmd"] == "la_pins" and tl_pod.state != "open":
            return {"pins": [{"la": n, "function": "gpio" if n in claimed else "none",
                              "gpio": claimed.get(n), "level": 1 if n in claimed else None}
                             for n in req.get("la") or []]}
        return real(req)
    tl_pod._handle = handle


def test_run_timeline_keeps_the_mode_of_a_pin_that_is_already_gpio(tl_pod):
    _pin_functions(tl_pod, {3: "open_drain"})
    r = call("run_timeline", items=[{"call": "gpio.low", "args": {"pin": 3}},
                                    {"call": "gpio.release", "args": {"pin": 5}, "after_s": 0.001},
                                    {"call": "gpio.high", "args": {"pin": 6}, "after_s": 0.001}])
    assert r["verdict"] == "passed", r
    claims = [(q["la"], q["mode"]) for q in tl_pod.requests if q["cmd"] == "gpio" and "mode" in q]
    assert not any(la == 3 or la == [3] for la, _ in claims)          # pin 3 is not claimed again as push-pull
    assert (5, "input") in claims or ([5], "input") in claims         # a pin that is only released is not driven
    assert (6, "output") in claims or ([6], "output") in claims       # an unclaimed pin is an output at level 0


def test_run_sequence_validates_capture_checks_before_the_run(seq_pod):
    with pytest.raises(ToolError, match="stays_in needs lo, hi"):
        call("run_sequence", source=CAPTURE_STEP, capture=True,
             capture_checks=[{"check": "stays_in", "signal": 3}])
    assert seq_pod.runs == 0 and not any(q.get("op") == "run" for q in seq_pod.requests)


GUARD = '''def guard(bp):
    with safe_state():
        bp.gpio(3).low()
    monitor(bp.gpio(5).read() == 0, every=100 * us, on_fail="safe_state", name="estop")
    with task(name="watchdog"):
        for _ in range(10):
            bp.gpio(13).high()
            sleep(1 * ms)
            bp.gpio(13).low()
            sleep(9 * ms)
'''


def test_run_timeline_alongside_runs_the_guard_next_to_the_items(tl_pod):
    r = call("run_timeline", alongside=GUARD, items=[
        {"call": "gpio.high", "args": {"pin": 3}},
        {"call": "gpio.low", "args": {"pin": 3}, "after_s": 0.001}])
    assert r["verdict"] == "passed", r
    src = tl_pod.source
    assert src.index("with safe_state():") < src.index("monitor(") < src.index("with task(")
    assert [i["bi"] for i in tl_pod.pushed()] == ["gpio.high", "gpio.low"]


def test_run_timeline_alongside_monitor_trip_reports_monitor_and_safe_state(tl_pod):
    # a monitor that trips at the second item: the pod stops the timeline and runs the safe state
    tl_pod.trips[2] = {"cat": "monitor", "m": 0, "line": 99, "message": "estop: the condition failed", "stop": "monitor"}
    tl_pod.result_extra = {
        "safe_state": {"reason": "monitor", "monitor": 0, "ok": True},
        "monitors": [{"m": 0, "name": "estop", "line": 99, "every_us": 100, "on_fail": "safe_state",
                      "samples": 20, "violations": 1, "tripped": True}]}
    r = call("run_timeline", alongside=GUARD, items=[
        {"call": "gpio.high", "args": {"pin": 3}},
        {"call": "gpio.low", "args": {"pin": 3}, "after_s": 0.001},
        {"call": "gpio.high", "args": {"pin": 3}, "after_s": 0.001},
        {"call": "adc_read", "args": {"source": "ext"}, "after_s": 0.001}])
    assert r["verdict"] == "failed", r
    assert r["safe_state"]["reason"] == "monitor"
    assert r["monitors"][0]["name"] == "estop" and r["monitors"][0]["tripped"]


@pytest.mark.parametrize("source,needle", [
    ("def g(bp):\n    bp.gpio(3).high()\n", "source:2: a statement that is not part"),
    ("def g(bp):\n    monitor(bp.gpio(5).read() == 0, every=100 * us)\n    bp.gpio(3).high()\n", "source:3: a statement"),
    ("def g(bp, level):\n    monitor(bp.gpio(5).read() == level, every=100 * us)\n", "takes only the pod"),
    ("def g(bp):\n    with prepare():\n        bp.power_on('5v')\n", "leave alongside= out"),
    ("def g(bp:\n", "line 1"),
])
def test_run_timeline_alongside_refuses_what_a_guard_may_not_hold(tl_pod, source, needle):
    with pytest.raises(ToolError, match=needle):
        call("run_timeline", alongside=source, items=[{"call": "gpio.high", "args": {"pin": 3}}])
    assert not tl_pod.pushed()


def test_run_timeline_alongside_and_a_safe_state_of_the_tool_are_not_both(tl_pod):
    with pytest.raises(ToolError, match="safe_state"):
        call("run_timeline", alongside=GUARD, safe_state=[{"call": "gpio.low", "args": {"pin": 3}}],
             items=[{"call": "gpio.high", "args": {"pin": 3}}])


# -- the statements added in 4.1.x through the sequence tools ------------------------------------

STATEMENTS = '''def pulse(bp, pin, width):
    bp.gpio(pin).high()
    sleep(width)
    bp.gpio(pin).low()


def probe(bp, limit=3.0):
    with fault_set("noisy"):
        bp.gpio(4).low()
    bp.gpio(3).low()
    sleep(2 * ms)
    bp.capture(la=[3], pre=1 * ms, post=1 * ms)
    v = bp.gpio(5).read()
    print("ready", v)
    log("probe", 1)
    if v == 1 and limit > 2.0:
        pulse(bp, 3, 2 * ms)
    sleep(3 * ms)
'''


def test_check_sequence_accepts_the_4_1_x_statements_and_plans_them():
    _engine()
    r = call("check_sequence", source=STATEMENTS, args={})
    assert r["ok"] is True and r["planned"] is True, r
    assert r["steps"] and r["plan"]
    # the helper's steps are on the helper's lines (4 to 6), the call is at line 14
    assert any(4 <= s["line"] <= 6 for s in r["plan"]), r["plan"]


NO_FAULT_SET = STATEMENTS.replace('    with fault_set("noisy"):\n        bp.gpio(4).low()\n', "")


# the simulation skips capture steps and names fault sets from this SDK on; the minimum pinned SDK from PyPI does not
needs_new_sdk = pytest.mark.skipif(not hasattr(SequenceResult, "where"),
                                   reason="needs the SDK with simulate support for capture steps and fault sets")


@needs_new_sdk
def test_check_sequence_simulate_skips_a_capture_step_and_refuses_fault_sets_by_name():
    _engine()
    r = call("check_sequence", source=NO_FAULT_SET, args={}, simulate={"inputs": {5: 1}})
    assert r["simulated"]["verdict"] == "passed", r
    with pytest.raises(ToolError, match="with fault_set.*not modeled"):
        call("check_sequence", source=STATEMENTS, args={}, simulate={"inputs": {5: 1}})


@needs_new_sdk
def test_check_sequence_simulates_and_chains_prints_and_helper_calls():
    _engine()
    r = call("check_sequence", source=NO_FAULT_SET, args={},
             simulate={"inputs": {5: 1}})
    sim = r["simulated"]
    assert sim["verdict"] == "passed", sim
    assert sim["prints"] and sim["prints"][0]["text"] == "ready 1", sim
    low = call("check_sequence", source=NO_FAULT_SET, args={}, simulate={"inputs": {5: 0}})
    assert low["simulated"]["verdict"] == "passed"
    assert len(low["simulated"]["prints"]) == len(sim["prints"])


def test_check_sequence_refuses_a_helper_called_with_the_wrong_arguments_at_the_calls_line():
    _engine()
    src = "def pulse(bp, pin):\n    bp.gpio(pin).high()\n\n\ndef s(bp):\n    pulse(bp)\n"
    with pytest.raises(ToolError, match="line 6"):
        call("check_sequence", source=src, args={})


def test_run_sequence_sends_the_helper_the_prints_and_the_chain_to_the_pod(monkeypatch):
    pod = seq_fake.SeqPod(features_rev=47, flow=True)
    pod.canned_steps = [{"i": 0, "line": 10, "cmd": "gpio.low", "sec": "body", "ok": True}]   # the fake walks the first def
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=pod, wiring=Wiring.preset(), **LOCAL_ONLY))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    r = call("run_sequence", source=STATEMENTS)
    sent = pod.source
    assert "def pulse(" in sent and "print(" in sent and "log(" in sent and " and " in sent
    assert "fault_set" in sent and "bp.capture(" in sent
    assert r is not None
