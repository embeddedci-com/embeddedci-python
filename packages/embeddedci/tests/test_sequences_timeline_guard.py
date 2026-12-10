"""Timeline mode with a guard (``benchpod.timeline(alongside=fn)``): monitors, tasks and a safe state next to the
timeline, against the fake pod in ``tl_fake``."""

from __future__ import annotations

import warnings

import pytest

from embeddedci.benchpod import BenchPod, BenchPodFaultWarning, SequenceFaultError, TimelineError, ms, on_pod, us
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.pod import monitor, safe_state, prepare, sleep, task
from embeddedci.benchpod.sequences import timeline as tl_mod
from embeddedci.benchpod.sequences.guard import GUARD_FEATURE, TASKS_FEATURE
from tl_fake import FakeTime, TlPod, install


@on_pod
def charger_guard(bp):
    """Stop charging on ESTOP; keep the watchdog fed."""
    with prepare():
        bp.power_on("5v")
    with safe_state():
        bp.gpio(3).low()                                                          # marker: guard safe_state
    monitor(bp.gpio(5).read() == 0, every=100 * us, on_fail="safe_state", name="estop")  # marker: estop
    with task(name="watchdog"):                                                   # marker: watchdog
        for _ in range(100):
            bp.gpio(13).high()
            sleep(1 * ms)
            bp.gpio(13).low()
            sleep(9 * ms)


@on_pod
def monitor_only(bp):
    monitor(bp.gpio(5).read() == 0, every=100 * us, name="estop")                # marker: monitor only


@on_pod
def guard_with_finally(bp):
    try:
        monitor(bp.gpio(5).read() == 0, every=100 * us)
    finally:
        bp.gpio(3).low()                                                          # marker: guard finally


def make(monkeypatch, **kw):
    t = FakeTime()
    install(monkeypatch, t)
    pod = TlPod(t, **kw)
    pod.pin_modes[13] = "output"
    return t, pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def _line_of(text):
    with open(__file__) as f:
        for i, line in enumerate(f, 1):
            if text in line and "_line_of" not in line:
                return i
    raise AssertionError(text)


def _wrapper_line(pod, text):
    """The line of the program the pod compiled that contains ``text``."""
    for i, line in enumerate(pod.source.splitlines(), 1):
        if text in line:
            return i
    raise AssertionError(f"{text!r} not in\n{pod.source}")


def _wl(tl, text):
    """The line of the program the timeline will compile that contains ``text`` (before it opens)."""
    for i, line in enumerate(tl._wrapper()[0].splitlines(), 1):
        if text in line:
            return i
    raise AssertionError(text)


def test_the_guard_is_the_program_the_timeline_runs_in(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(alongside=charger_guard) as tl:
        bp.set_gpio(3, 1)
        bp.sleep(5 * ms)
        bp.set_gpio(3, 0)
    src = pod.source
    # the guard as written: setup, safe_state, the monitor and the task, in that order; no docstring
    assert src.index("with setup():") < src.index("with safe_state():") < src.index("monitor(") \
        < src.index("with task(")
    assert "Stop charging" not in src
    compile(src, "<wrapper>", "exec")
    # every wrapper line maps back to the guard's line in this file
    pl = _wrapper_line(pod, 'name="estop"')
    assert tl._wrapper_sites[pl] == (__file__, _line_of("# marker: estop"))
    assert tl.result.verdict == "passed"
    assert [i["bi"] for i in pod.pushed()] == ["gpio.high", "gpio.low"]


def test_finally_from_the_timeline_wraps_the_guards_monitors_and_tasks(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(alongside=charger_guard) as tl:
        with tl.cleanup():
            bp.target_power("5v", on=False)                                       # marker: tl finally
        bp.set_gpio(3, 1)
    src = pod.source
    compile(src, "<wrapper>", "exec")
    lines = src.splitlines()
    t_ = next(i for i, ln in enumerate(lines) if ln.strip() == "try:")
    f_ = next(i for i, ln in enumerate(lines) if ln.strip() == "finally:")
    body = "\n".join(lines[t_:f_])
    assert "monitor(" in body and "with task(" in body                 # inside the try
    assert "with safe_state()" not in body and "with setup()" not in body  # before it
    assert "power_off" in lines[f_ + 1] or "target_power" in lines[f_ + 1]
    assert tl._wrapper_sites[f_ + 2] == (__file__, _line_of("# marker: tl finally"))


def test_safe_state_from_the_timeline_goes_before_the_monitors(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(alongside=monitor_only) as tl:
        with tl.safe_state():
            bp.set_gpio(3, 0)                                                     # marker: tl safe
        bp.set_gpio(3, 1)
    src = pod.source
    compile(src, "<wrapper>", "exec")
    assert src.index("with safe_state():") < src.index("monitor(")
    assert tl._wrapper_sites[_wrapper_line(pod, "bp.gpio")] == (__file__, _line_of("# marker: tl safe"))


def test_a_guard_with_its_own_finally_is_kept(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(alongside=guard_with_finally) as tl:
        bp.set_gpio(3, 1)
    compile(pod.source, "<wrapper>", "exec")
    assert tl._wrapper_sites[_wrapper_line(pod, "bp.gpio(3).low()")] == (__file__, _line_of("# marker: guard finally"))
    with pytest.raises(TimelineError, match="finally"):
        with bp.timeline(alongside=guard_with_finally) as tl:
            with tl.cleanup():
                bp.set_gpio(3, 0)
            bp.set_gpio(3, 1)


def test_two_safe_states_are_refused(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with pytest.raises(TimelineError, match="safe_state"):
        with bp.timeline(alongside=charger_guard) as tl:
            with tl.safe_state():
                bp.set_gpio(3, 0)
            bp.set_gpio(3, 1)
    assert not [q for q in pod.requests if q.get("op") == "run"]


def _guard_error(src):
    from embeddedci.benchpod import on_pod_source

    fn = on_pod_source(src, filename="guards.py")
    with pytest.raises(TimelineError) as ei:
        BenchPod(transport=TlPod(FakeTime()), lease=False, api_key="", api_base="").timeline(alongside=fn)
    return str(ei.value)


def test_what_a_guard_may_hold():
    assert "timed command" in _guard_error("def g(bp):\n    monitor(bp.gpio(5).read() == 0)\n"
                                           "    try:\n        bp.gpio(3).high()\n    finally:\n        pass\n")
    msg = _guard_error("def g(bp):\n    monitor(bp.gpio(5).read() == 0)\n    bp.gpio(3).high()\n")
    assert "guards.py:3" in msg and "with benchpod.timeline()" in msg
    assert "watches the whole timeline" in _guard_error(
        "def g(bp):\n    with monitor(bp.gpio(5).read() == 0):\n        sleep(1 * ms)\n")
    assert "leave alongside= out" in _guard_error("def g(bp):\n    with prepare():\n        bp.power_on('5v')\n")
    assert "takes only the pod" in _guard_error("def g(bp, level):\n    monitor(bp.gpio(5).read() == level)\n")
    assert "second `with safe_state()" in _guard_error(
        "def g(bp):\n    with safe_state():\n        bp.gpio(3).low()\n    with safe_state():\n        bp.gpio(3).low()\n")
    with pytest.raises(TimelineError, match="@on_pod"):
        BenchPod(transport=TlPod(FakeTime()), lease=False, api_key="", api_base="").timeline(alongside=lambda bp: None)


def test_a_pod_without_the_guard_feature_is_refused_before_anything_is_sent(monkeypatch):
    t, pod, bp = make(monkeypatch)
    monkeypatch.setattr(tl_mod, "pod_has_timeline", lambda bp, feature=tl_mod.FEATURE: feature == tl_mod.FEATURE)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\.1\.0 or later"):
        with bp.timeline(alongside=monitor_only):
            bp.set_gpio(3, 1)
    assert not [q for q in pod.requests if q["cmd"] == "sequence"]
    assert bp._recorder is None and tl_mod.current() is None
    # without a guard the same pod runs the timeline
    with bp.timeline():
        bp.set_gpio(3, 1)


def test_a_task_needs_the_tasks_feature(monkeypatch):
    t, pod, bp = make(monkeypatch)
    monkeypatch.setattr(tl_mod, "pod_has_timeline", lambda bp, feature=tl_mod.FEATURE: feature != TASKS_FEATURE)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\.1\.0 or later"):
        with bp.timeline(alongside=charger_guard):
            bp.set_gpio(3, 1)
    with bp.timeline(alongside=monitor_only):             # no task: fine
        bp.set_gpio(3, 1)


def test_a_monitor_trip_runs_safe_state_and_fails_at_the_monitors_line(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pl = None

    def run():
        nonlocal pl
        with bp.timeline(alongside=charger_guard) as tl:
            pl = _wl(tl, 'name="estop"')
            pod.trips[2] = {"cat": "monitor", "m": 0, "line": pl, "message": "estop: the condition failed",
                            "stop": "monitor"}
            pod.result_extra = {
                "safe_state": {"reason": "monitor", "monitor": 0, "ok": True},
                "monitors": [{"m": 0, "name": "estop", "line": pl, "every_us": 100, "on_fail": "safe_state",
                              "samples": 20, "violations": 1, "tripped": True}],
                "tasks": [{"task": 1, "name": "watchdog", "line": _wl(tl, "with task("),
                           "start_us": 0, "end_us": 4000, "end": "cancelled"}]}
            bp.set_gpio(3, 1)
            bp.sleep(1 * ms)
            bp.set_gpio(3, 0)
            bp.sleep(1 * ms)
            bp.set_gpio(3, 1)
            bp.sleep(1 * ms)
            bp.adc_read("ext")                         # the sync point: the trip is raised here
            raise AssertionError("not reached")

    with pytest.raises(SequenceFaultError) as ei:
        run()
    msg = str(ei.value)
    assert f"{__file__}:{_line_of('# marker: estop')}" in msg and "monitor" in msg
    r = ei.value.result
    assert r.verdict == "failed"
    assert r.safe_state is not None and r.safe_state.reason == "monitor"
    assert r.monitors and r.monitors[0].line == _line_of("# marker: estop")
    assert [(t.number, t.name, t.line, t.end, t.outcome) for t in r.tasks] == [
        (1, "watchdog", _line_of("# marker: watchdog"), 4000e-6, "cancelled")]
    assert [x["n"] for x in pod.ran] == [1, 2]                     # the queue was dropped at the trip
    assert pod.finally_ran
    assert bp._recorder is None and tl_mod.current() is None


def test_a_monitor_fault_the_policy_warns_on_lets_the_timeline_go_on(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        with bp.timeline(alongside=monitor_only, faults={"monitor": "warn"}) as tl:
            pod.trips[1] = {"cat": "monitor", "m": 0, "line": _wl(tl, "monitor(")}
            bp.set_gpio(3, 1)
            bp.sleep(1 * ms)
            bp.set_gpio(3, 0)
    assert "monitor" not in pod.run_opts["stop_on"]
    assert [x["n"] for x in pod.ran] == [1, 2]
    hits = [x for x in w if issubclass(x.category, BenchPodFaultWarning)]
    assert hits and hits[0].filename == __file__ and hits[0].lineno == _line_of("# marker: monitor only")
    assert tl.result.verdict == "passed" and tl.result.faults[0].category == "monitor"


def test_a_monitor_trip_with_a_warn_policy_still_stops_the_timeline(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with pytest.raises(TimelineError, match="stopped the timeline"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with bp.timeline(alongside=charger_guard, faults={"monitor": "warn"}) as tl:
                pod.trips[1] = {"cat": "monitor", "m": 0, "line": _wl(tl, "monitor("), "stop": "monitor"}
                bp.set_gpio(3, 1)
                bp.sleep(1 * ms)
                bp.adc_read("ext")
    assert pod.finally_ran


def test_a_command_on_a_tasks_pin_is_refused_at_its_line(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pod.refuse[2] = ("BP0114", "seq_resource_shared")
    with pytest.raises(SequenceFaultError) as ei:
        with bp.timeline(alongside=charger_guard):
            bp.set_gpio(3, 1)
            bp.sleep(1 * ms)
            bp.set_gpio(13, 1)                                                    # marker: on the task's pin
            bp.sleep(1 * ms)
            bp.adc_read("ext")
    assert f"{__file__}:{_line_of('# marker: on the task')}" in str(ei.value)
    assert ei.value.faults[0].code == "BP0114"


def test_task_steps_and_finally_steps_come_back_at_the_guards_lines(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(alongside=charger_guard) as tl:
        pl = _wl(tl, "bp.gpio(13).high()")
        pod.result_extra = {"steps": [{"i": 7, "line": pl, "cmd": "gpio", "sec": "body", "ok": True}],
                            "tasks": [{"task": 1, "name": "watchdog", "line": _wl(tl, "with task("),
                                       "end": "done"}]}
        bp.set_gpio(3, 1)
    r = tl.result
    task_steps = [s for s in r.steps if s.cmd == "gpio" and s.i == 7]
    assert task_steps and task_steps[0].line == _line_of("bp.gpio(13).high()")
    assert r.tasks[0].line == _line_of("# marker: watchdog") and r.tasks[0].done
