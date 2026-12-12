"""Timed sequences, phase 5b: tasks. ``with task(name=, join=)`` in the source, the feature gate (rev 37), the result
model (``tasks``, a step's ``task`` and ``waited_for``), ``BP0114``, the offline plan on the real compiler and the
simulation (those tests need wasmtime)."""

from __future__ import annotations

import importlib.util

import pytest

from embeddedci.benchpod import (BenchPod, PlannedTask, PossibleConflict, SequenceFaultError, SequenceResult,
                                 SequenceResourceError, SequenceTask, StepRef, Wiring, ms, on_pod, on_pod_source,
                                 sleep, us)
from embeddedci.benchpod import pod as pod_names
from embeddedci.benchpod import task as task_name
from embeddedci.benchpod.errors import UnsupportedFeatureError, firmware_error
from embeddedci.benchpod.pod import check, deadline, rising
from embeddedci.benchpod.sequences import SequenceCompileError, faults as F
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences.core import task_features
from seq_fake import SeqPod

needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")

WIRING = Wiring.coerce({"version": 2, "la_mv": 3300, "supply": "3v3", "signals": [
    {"name": "HB", "la": 13, "direction": "output"},
    {"name": "RUN", "la": 6, "direction": "output"},
    {"name": "DONE", "la": 8, "direction": "output"},
    {"name": "ALARM", "la": 5, "direction": "input"}]})


@pytest.fixture(autouse=True)
def _no_project_policy():
    seq_core.collect_results(None)
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    kw.setdefault("features_rev", 37)
    kw.setdefault("flow", True)
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


SRC = '''
def beat(bp):
    bp.gpio("RUN").high()
    with task(name="heartbeat"):
        for i in range(3):
            bp.gpio("HB").high()
            sleep(500 * us)
            bp.gpio("HB").low()
            sleep(500 * us)
    sleep(1 * ms)
    bp.gpio("RUN").low()
'''

PLAIN = '''
def plain(bp):
    bp.gpio("RUN").high()
    sleep(1 * ms)
    bp.gpio("RUN").low()
'''


# -- the name --------------------------------------------------------------------------------

def test_task_is_exported_and_only_works_on_the_pod():
    assert task_name is pod_names.task
    with pytest.raises(RuntimeError, match="@on_pod"):
        task_name(name="x")


def test_tasks_are_found_in_the_source():
    assert task_features(SRC) == ['task "heartbeat"']
    assert task_features('def f(bp):\n    with task("a"):\n        pass\n    with task():\n        pass\n') == [
        'task "a"', "task"]
    assert task_features(PLAIN) == []
    assert task_features("def f(bp:\n") == []                      # a syntax error: the pod reports it
    assert task_features("def f(bp):\n    task = 1\n") == []       # a variable called task is not a task block


# -- the feature gate ------------------------------------------------------------------------

def test_a_task_on_a_pod_without_the_feature_is_refused_before_anything_is_sent():
    pod, bp = make(features_rev=36)
    fn = on_pod_source(SRC)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\.1\.0 or later") as info:
        fn(bp)
    assert info.value.feature == "sequence_tasks"
    assert 'task "heartbeat"' in str(info.value) and "flash-self" in str(info.value)
    assert not [q for q in pod.requests if q.get("op") in ("compile", "run")]


def test_a_program_without_tasks_runs_on_an_older_pod():
    pod, bp = make(features_rev=36)
    assert on_pod_source(PLAIN)(bp).verdict == "passed"


def test_a_program_with_tasks_runs_on_a_pod_with_the_feature():
    pod, bp = make()
    r = on_pod_source(SRC)(bp)
    assert r.verdict == "passed"
    assert [q for q in pod.requests if q.get("op") == "compile"]


# -- the result ------------------------------------------------------------------------------

CANNED = [
    {"i": 0, "line": 3, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 0, "issued_us": 3, "end_us": 40,
     "late_us": 3},
    {"i": 3, "line": 11, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 1000, "issued_us": 1013,
     "end_us": 1050, "late_us": 13, "collided_with": {"task": 1, "i": 5}},
    {"i": 5, "line": 6, "cmd": "gpio", "sec": "body", "task": 1, "ok": True, "planned_us": 1000, "issued_us": 1003,
     "end_us": 1040, "late_us": 3},
]
TASKS = [{"task": 1, "name": "heartbeat", "line": 4, "start_us": 12.5, "end_us": 3040, "end": "done"},
         {"task": 2, "name": None, "line": 9, "start_us": 100, "end_us": 2000, "end": "cancelled"}]


def test_the_result_has_typed_tasks_and_each_step_its_task():
    pod, bp = make()
    pod.canned_steps, pod.result_extra = CANNED, {"tasks": TASKS}
    r = on_pod_source(SRC)(bp)
    t1, t2 = r.tasks
    assert isinstance(t1, SequenceTask)
    assert (t1.number, t1.name, t1.line, t1.outcome, t1.done) == (1, "heartbeat", 4, "done", True)
    assert t1.start == pytest.approx(12.5e-6) and t1.end == pytest.approx(3.04e-3)
    assert (t2.name, t2.cancelled, t2.failed, t2.done) == (None, True, False, False)
    assert [s.task for s in r.steps] == ["body", "body", "heartbeat"]
    assert r.steps[0].waited_for is None
    assert r.steps[1].waited_for == StepRef(task="heartbeat", line=6, task_no=1, i=5) and "heartbeat" in str(r.steps[1].waited_for)
    assert r.tasks["heartbeat"] is t1
    with pytest.raises(KeyError, match="no task named"):
        r.tasks["nope"]
    assert [s.i for s in t1.steps] == [5]


def test_a_result_without_tasks_has_none():
    pod, bp = make()
    r = on_pod_source(PLAIN)(bp)
    assert r.tasks == [] and all(s.task == "body" and s.waited_for is None for s in r.steps)
    assert "task" not in r.table().split("\n")[0]


def test_the_timeline_text_shows_the_tasks_and_what_collided():
    pod, bp = make()
    pod.canned_steps, pod.result_extra = CANNED, {"tasks": TASKS}
    r = on_pod_source(SRC)(bp)
    text = r.table()
    head = text.split("\n")[0]
    assert "task" in head
    assert "heartbeat" in text and "body" in text
    assert 'task 1 "heartbeat" (line 4): done' in text and "task 2 (line 9): cancelled" in text
    assert "waited for line 6 (heartbeat)" in text


def test_a_failed_task_names_itself_in_the_fault():
    pod, bp = make()
    pod.canned_steps = CANNED
    pod.inject = [{"cat": "wait_timeout", "step": 5, "line": 6, "code": "", "message": "no edge"}]
    pod.result_extra = {"tasks": [{**TASKS[0], "end": "failed"}]}
    pod.status_override = "failed"
    with pytest.raises(SequenceFaultError) as info:
        on_pod_source(SRC)(bp)
    r = info.value.result
    assert r.tasks[0].failed and r.faults[0].task == "heartbeat" and "heartbeat" in str(r.faults[0])
    assert r.verdict == "failed"                                   # a wait timeout is the DUT's: the test fails


def test_the_fault_policy_applies_to_a_task_fault_like_any_other():
    pod, bp = make()
    pod.canned_steps = CANNED
    pod.inject = [{"cat": "wait_timeout", "step": 5, "line": 6, "code": "", "message": "no edge"}]
    pod.result_extra = {"tasks": [{**TASKS[0], "end": "failed"}]}
    pod.status_override = "failed"
    with pytest.warns(Warning):
        r = on_pod_source(SRC, faults={"wait_timeout": "warn"})(bp)
    assert r.tasks[0].failed and r.verdict == "inconclusive"     # stopped early, and no fault fails it


def test_tasks_survive_save_and_load(tmp_path):
    pod, bp = make()
    pod.canned_steps, pod.result_extra = CANNED, {"tasks": TASKS}
    r = on_pod_source(SRC)(bp)
    r2 = SequenceResult.load(r.save(tmp_path / "x.seq.json.gz"))
    assert r2.tasks == r.tasks
    assert [(s.task, s.waited_for) for s in r2.steps] == [(s.task, s.waited_for) for s in r.steps]
    assert "waited for line 6 (heartbeat)" in r2.table()


# -- BP0114 ----------------------------------------------------------------------------------

def test_the_pods_resource_refusal_is_a_compile_error_at_the_users_line():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0114", values={
        "step": 5, "line": 6, "col": 13, "task": "heartbeat", "resource": "LA13", "other": 3, "other_task": "body",
        "other_line": 11, "fix": "move both steps into one task"})
    with pytest.raises(SequenceResourceError) as info:
        on_pod_source(SRC)(bp)
    e = info.value
    assert isinstance(e, SequenceCompileError) and e.code == "BP0114"
    assert (e.step, e.other, e.resource, e.task, e.other_task, e.other_line) == (5, 3, "LA13", "heartbeat", "body", 11)
    assert e.line > 0 and "LA13" in str(e) and "fix:" in str(e)


# -- offline: the real compiler (WASM) -------------------------------------------------------

@on_pod
def blinker(bp):
    bp.gpio("RUN").high()
    with task(name="heartbeat"):
        for i in range(3):
            bp.gpio("HB").high()
            sleep(500 * us)
            bp.gpio("HB").low()
            sleep(500 * us)
    sleep(1 * ms)
    bp.gpio("RUN").low()


@on_pod
def clash(bp):
    bp.gpio("HB").high()
    with task(name="blink"):
        bp.gpio("HB").high()
        sleep(1 * ms)
    bp.gpio("HB").low()


@needs_engine
def test_check_accepts_a_task_program_and_timeline_shows_the_tasks():
    assert blinker.compile().steps > 0
    tl = blinker.plan(wiring=WIRING)
    assert [(t.number, t.name, t.cancel_at_end, t.anchored) for t in tl.tasks] == [(1, "heartbeat", False, True)]
    assert isinstance(tl.tasks[0], PlannedTask) and tl.tasks[0].start == 0.0
    assert sorted({s.task for s in tl.steps}) == ["body", "heartbeat"]
    assert all(isinstance(c, PossibleConflict) for c in tl.possible_conflicts)
    assert tl.possible_conflicts and {c.task for c in tl.possible_conflicts} | {c.other_task for c in tl.possible_conflicts} == {"body", "heartbeat"}
    text = str(tl)
    assert "heartbeat" in text and "may meet" in text and "task 1" in text
    assert tl.tasks[0].line > 0


@needs_engine
def test_the_planner_refuses_two_cursors_on_one_pin_at_the_users_line():
    with pytest.raises(SequenceResourceError) as info:
        clash.plan(wiring=WIRING)
    e = info.value
    assert e.code == "BP0114" and e.resource == "LA13" and {e.task, e.other_task} == {"blink", "body"}
    assert e.line and e.other_line and e.line != e.other_line
    with pytest.raises(SequenceResourceError):
        clash.simulate(wiring=WIRING)


@needs_engine
def test_a_compile_error_in_a_task_points_at_the_users_line():
    src = ("def f(bp):\n    for i in range(2):\n        with task(name='x'):\n            bp.gpio(1).high()\n")
    with pytest.raises(SequenceCompileError) as info:
        on_pod_source(src).compile()
    assert info.value.line == 3 and "top level" in (info.value.fix + info.value.message)


# -- simulate --------------------------------------------------------------------------------

def _sim(fn, **kwargs):
    try:
        return fn.simulate(wiring=WIRING, **kwargs), None
    except SequenceFaultError as exc:
        return exc.result, exc


def _times(r, task=None):
    return [(s.i, s.planned) for s in r.steps if task is None or s.task_no == task]


@needs_engine
def test_a_joined_task_runs_next_to_the_body_and_ends_done():
    r, err = _sim(blinker)
    assert err is None and r.simulated and r.verdict == "passed"
    t, = r.tasks
    # (the executor's times: a task starts when its first step is issued, a little before the plan's 0)
    assert (t.name, t.outcome) == ("heartbeat", "done")
    assert t.start == pytest.approx(0.0, abs=5e-5) and t.end == pytest.approx(3.04e-3, abs=5e-5)
    hb = [s for s in r.steps if s.task_no == 1]
    assert len(hb) == 6 and all(s.section == "body" for s in hb)
    # the task's loop runs its own times (the planner moves a step 20 us after the loop's decision)
    assert hb[0].planned == pytest.approx(0.0, abs=1e-7) and hb[1].planned == pytest.approx(500e-6, abs=1e-7)
    body = [s for s in r.steps if s.task == "body"]
    assert [s.planned for s in body] == [pytest.approx(0.0, abs=1e-7), pytest.approx(1e-3, abs=1e-7)]   # the body does not wait for the task
    text = r.table()
    assert "task" in next(ln for ln in text.split("\n") if ln.startswith("line")) and 'task 1 "heartbeat"' in text


@on_pod
def unjoined(bp):
    bp.gpio("RUN").high()
    with task(name="slow", cancel_at_end=True):
        for i in range(30):
            bp.gpio("HB").high()
            sleep(500 * us)
            bp.gpio("HB").low()
            sleep(500 * us)
    sleep(2 * ms)
    bp.gpio("RUN").low()


@needs_engine
def test_a_task_without_join_is_cancelled_when_the_body_ends():
    r, err = _sim(unjoined)
    assert err is None
    t, = r.tasks
    assert t.cancelled and t.end == pytest.approx(2e-3, abs=5e-5)
    ran = [s for s in r.steps if s.task_no == 1]
    assert ran and all(s.planned < 2e-3 + 1e-7 for s in ran)                     # the step that was next did not run
    assert len(ran) < 60


@on_pod
def waiting_task(bp):
    with task(name="watcher"):
        bp.wait_for(rising("ALARM"), timeout=5 * ms)
        bp.gpio("DONE").high()
    bp.gpio("RUN").high()
    sleep(1 * ms)
    bp.gpio("RUN").low()


@needs_engine
def test_a_task_that_waits_does_not_hold_the_body_and_its_join_waits_for_the_edge():
    r, err = _sim(waiting_task, inputs={"ALARM": [(0, 0), (3 * ms, 1)]})
    assert err is None
    t, = r.tasks
    assert t.done and t.end >= 3e-3
    body = [s for s in r.steps if s.task == "body"]
    assert [s.planned for s in body] == [pytest.approx(0.0, abs=1e-7), pytest.approx(1e-3, abs=1e-7)]
    wait = next(s for s in r.steps if s.task_no == 1 and s.is_wait)
    assert wait.ok and wait.event_time == pytest.approx(3e-3, abs=1e-7)
    assert any(s.task_no == 1 and s.cmd == "gpio" for s in r.steps)


@needs_engine
def test_a_wait_timeout_in_a_task_fails_the_task_and_stops_the_body():
    r, err = _sim(waiting_task, inputs={"ALARM": 0})
    assert err is not None and r.verdict == "failed"
    t, = r.tasks
    assert t.failed and t.end == pytest.approx(5e-3, abs=1e-4)
    f = r.faults[0]
    assert f.category == "wait_timeout" and f.task_no == 1
    # the body's second step (at 1 ms) ran before the task's timeout at 5 ms; nothing after it
    assert [s.i for s in r.steps if s.task == "body" and s.ok and s.planned is not None]
    assert "failed" in r.table()


@needs_engine
def test_the_fault_policy_decides_what_a_failed_task_means():
    with pytest.warns(Warning):
        r = on_pod_source(WAITING_SRC, faults={"wait_timeout": "warn"}).simulate(wiring=WIRING, inputs={"ALARM": 0})
    assert r.tasks[0].failed
    assert r.verdict == "inconclusive"             # the run stopped early and no fault fails it


WAITING_SRC = '''
def waiting_task(bp):
    with task(name="watcher"):
        bp.wait_for(rising("ALARM"), timeout=5 * ms)
        bp.gpio("DONE").high()
    bp.gpio("RUN").high()
    sleep(1 * ms)
    bp.gpio("RUN").low()
'''


@on_pod
def body_fails(bp):
    with task(name="worker"):
        for i in range(20):
            bp.gpio("HB").high()
            sleep(500 * us)
            bp.gpio("HB").low()
            sleep(500 * us)
    sleep(2250 * us)            # (not at the worker's own 2 ms step: two steps at one time run one after the other)
    check(bp.gpio("ALARM").read() == 0, "alarm is on")


@needs_engine
def test_a_fault_in_the_body_cancels_the_tasks_at_that_time():
    r, err = _sim(body_fails, inputs={"ALARM": 1})
    assert err is not None and r.faults[0].category == "expect" and r.faults[0].task == "body"
    t, = r.tasks
    assert t.cancelled and t.end == pytest.approx(2.25e-3, abs=5e-5)
    assert all(s.planned <= 2.25e-3 for s in r.steps if s.task_no == 1)


@on_pod
def early_return(bp):
    bp.gpio("RUN").high()
    with task(name="a"):
        sleep(100 * us)         # (a step of the body is due at 0: two hard steps at one time cannot both meet it)
        bp.gpio("HB").high()
        sleep(1 * ms)
        if bp.gpio("ALARM").read() == 0:
            return
        bp.gpio("HB").low()
    sleep(3 * ms)
    bp.gpio("RUN").low()


@needs_engine
def test_return_in_a_task_ends_the_task_not_the_body():
    r, err = _sim(early_return, inputs={"ALARM": 0})
    assert err is None
    assert r.tasks[0].done
    body = [s for s in r.steps if s.task == "body"]
    assert len(body) == 2 and body[-1].planned == pytest.approx(3e-3)
    assert len([s for s in r.steps if s.task_no == 1]) == 2       # the high and the read: the low after the return never ran


@on_pod
def three_tasks(bp):
    with task(name="t1", cancel_at_end=True):
        for i in range(5):
            bp.gpio("HB").high()
            sleep(2 * ms)
    with task(name="t2", cancel_at_end=True):
        sleep(100 * us)
        for i in range(3):
            bp.gpio("RUN").high()
            sleep(3 * ms)
    with task(name="t3"):
        sleep(500 * us)
        bp.gpio("DONE").high()
    sleep(7 * ms)


@needs_engine
def test_three_tasks_run_each_on_its_own_period():
    r, err = _sim(three_tasks)
    assert err is None
    assert [t.name for t in r.tasks] == ["t1", "t2", "t3"] and [s.task for s in r.steps][0] in ("t1", "t2", "t3")
    by = {k: [s.planned for s in r.steps if s.task_no == k and s.cmd == "gpio"] for k in (1, 2, 3)}
    assert len(by[3]) == 1 and by[3][0] == pytest.approx(500e-6)
    near = lambda *v: [pytest.approx(x, abs=100e-6) for x in v]       # noqa: E731  (a decision adds 20 us a pass)
    assert by[1] == near(0.0, 2e-3, 4e-3, 6e-3)
    assert by[2] == near(100e-6, 3.1e-3, 6.1e-3)
    assert r.tasks[2].done and r.tasks[0].cancelled and r.tasks[1].cancelled   # the body ended with t3


@needs_engine
def test_check_refuses_two_cursors_on_one_pin_like_the_pod():
    @on_pod
    def numeric(bp):
        bp.gpio(13).high()
        with task(name="blink"):
            bp.gpio(13).high()
            sleep(1 * ms)
        bp.gpio(13).low()

    with pytest.raises(SequenceResourceError) as info:
        numeric.compile()
    assert info.value.code == "BP0114" and info.value.line and info.value.line != info.value.other_line
    assert blinker.compile().steps > 0      # names the wiring resolves are only planned by plan(wiring=...)
