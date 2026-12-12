"""The fault policy: categories, actions, levels, verdicts, retries."""

from __future__ import annotations

import warnings

import pytest

from embeddedci.benchpod import (BenchPod, BenchPodFaultWarning, SequenceBenchError, SequenceFaultError, on_pod,
                                 retry, sleep, ms)
from embeddedci.benchpod.sequences import faults as F
from seq_fake import SeqPod


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


@on_pod
def seq(bp):
    bp.can.write(0x1, b"")
    sleep(1 * ms)
    bp.gpio("A").low()


@pytest.fixture(autouse=True)
def _clean_project_layers():
    saved = F.project_faults()
    F._project.clear()
    yield
    F.restore_project_faults(saved)


def fault(category="step_error", line=0, step=0, code="", msg="boom"):
    return {"cat": category, "step": step, "line": line or seq.line_offset + 3, "code": code, "message": msg}


def test_defaults_fail_and_owner_decides_the_verdict():
    pod, bp = make()
    pod.inject = [fault("bus")]
    with pytest.raises(SequenceFaultError) as ei:
        seq(bp)
    assert not isinstance(ei.value, SequenceBenchError) and ei.value.result.verdict == "failed"
    assert "bus" in str(ei.value) and "device fault; fails the test by default" in str(ei.value)
    pod.inject = [fault("step_error", code="BP0012")]
    with pytest.raises(SequenceBenchError) as ei:
        seq(bp)
    assert ei.value.result.verdict == "error" and "BP0012" in str(ei.value)
    assert isinstance(ei.value, AssertionError)       # a failing test in plain pytest too


def test_failed_check_is_an_expect_fault():
    pod, bp = make()
    pod.checks = [{"line": seq.line_offset + 4, "ok": False, "message": "VBAT too low"}]
    with pytest.raises(SequenceFaultError, match="expect: VBAT too low"):
        seq(bp)
    pod.checks = [{"line": 3, "ok": True, "message": "fine"}]
    assert seq(bp).faults == []
    pod.checks = [{"line": 3, "ok": False, "message": "same"}]
    pod.inject = [{"cat": "expect", "line": 3, "message": "same"}]    # the pod reported it as a fault too
    with pytest.raises(SequenceFaultError) as ei:
        seq(bp)
    assert len(ei.value.result.faults) == 1


def test_warn_ignore_and_the_result_keeps_everything():
    pod, bp = make()
    pod.inject = [fault("bus", msg="NACK")]
    pod.status_override = "done"
    bp.faults.set(bus="warn")
    with pytest.warns(BenchPodFaultWarning, match="NACK"):
        r = seq(bp)
    assert r.verdict == "passed" and r.faults[0].action == "warn" and r.faults[0].level == "session"
    bp.faults.set(bus="ignore")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        r = seq(bp)
    assert r.faults[0].action == "ignore" and r.verdict == "passed"


def test_stopped_run_without_a_failing_fault_is_inconclusive():
    from embeddedci.benchpod.sequences import core

    core.collect_results(None)                  # the pytest plugin would turn this test into a failure
    pod, bp = make()
    pod.inject = [fault("bus")]                 # status "failed": the pod stopped the body at the fault
    bp.faults.set(bus="warn")
    with pytest.warns(BenchPodFaultWarning) as rec:
        r = seq(bp)
    assert r.verdict == "inconclusive" and any("inconclusive" in str(w.message) for w in rec)


@pytest.mark.parametrize("category, action, said", [
    ("wait_timeout", "warn", "timed out (wait_timeout: warn) and stopped the body; the steps after it did not run"),
    ("deadline", "ignore", "ran out (deadline: ignore) and stopped the body; the steps after it did not run"),
    ("start_timeout", "warn", "the start_on edge did not come in time (start_timeout: warn), so the body did not run"),
])
def test_a_stopping_fault_that_only_warns_is_named_in_the_inconclusive_reason(category, action, said):
    from embeddedci.benchpod.sequences import core

    core.collect_results(None)
    pod, bp = make()
    line = seq.line_offset + 3
    pod.inject = [fault(category, line=line, step=0)]     # the pod stops the body at it whatever the policy
    bp.faults.set(**{category: action})
    with pytest.warns(BenchPodFaultWarning) as rec:
        r = seq(bp)
    assert r.status == "failed" and r.verdict == "inconclusive"
    assert said in r.verdict_reason and "no failing fault" not in r.verdict_reason
    if category != "start_timeout":
        assert f"at line {line}" in r.verdict_reason
    assert any(said in str(w.message) for w in rec)


def test_levels_most_specific_wins():
    pod, bp = make()
    pod.inject = [fault("bus", line=seq.line_offset + 3)]
    pod.status_override = "done"
    F.set_project_faults({"bus": "warn"}, None)                       # 5 project: pyproject
    assert _action(bp) == ("warn", "pyproject.toml")
    F.set_project_faults({"bus": "warn"}, {"bus": "ignore"})          # 5 project: the command line wins
    assert _action(bp) == ("ignore", "command line")
    bp.faults.set(bus="fail")                                         # 4 session beats project
    assert _action(bp) == ("fail", "session")
    tok = F.set_marker_faults({"bus": "warn"})                        # 3 test marker beats session
    try:
        assert _action(bp) == ("warn", "test marker")
        assert _action(bp, function={"bus": "ignore"}) == ("ignore", "function")          # 2
        assert _action(bp, function={"bus": "ignore"}, step={seq.line_offset + 3: {"bus": "fail"}}) == ("fail", "step")  # 1
        # a step on another line does not apply
        assert _action(bp, step={seq.line_offset + 9: {"bus": "fail"}}) == ("warn", "test marker")
    finally:
        F.reset_marker_faults(tok)
    bp.faults.clear()
    F.set_project_faults(None, None)
    assert _action(bp) == ("fail", "default")


def _action(bp, **kw):
    r = F.Resolver(bp, **kw)
    f = F.SequenceFault(category="bus", line=seq.line_offset + 3)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        r.resolve(f)
    return f.action, f.level


def test_shorthands_codes_and_the_finest_level():
    bp = make()[1]
    r = F.Resolver(bp, function={"bench": "warn", "dut": "ignore", "BP0042": "fail", "power": "warn"})

    def act(cat, code=""):
        f = F.SequenceFault(category=cat, code=code)
        r.resolve(f)
        return f.action

    assert act("step_error") == "warn" and act("bus") == "ignore"             # shorthands by owner
    assert act("power") == "warn"                                             # a category beats its owner
    assert act("bus", "BP0042") == "fail"                                     # a code beats both
    assert act("unsplit") == "ignore"                                         # bench= never reaches unsplit
    assert F.Resolver(bp, function={"unsplit": "warn"}).resolve(F.SequenceFault(category="unsplit")).kind == "warn"


def test_validation():
    assert F.parse_faults({"capture": "fail"})["capture"].kind == "fail"
    assert F.parse_faults({"timing": "timing(max_misses=2)"})["timing"].max_misses == 2
    with pytest.raises(ValueError, match="'timing' category only"):
        F.parse_faults({"bus": "timing(max_misses=2)"})
    with pytest.raises(ValueError, match="unknown fault key"):
        F.parse_faults({"nope": "fail"})
    with pytest.raises(ValueError, match="unknown fault action"):
        F.parse_faults({"bus": "explode"})
    with pytest.raises(ValueError, match="only bench faults"):
        F.parse_faults({"dut": "retry(2)"})
    with pytest.raises(ValueError, match="only bench faults"):
        F.parse_faults({"bus": retry(1)})
    with pytest.raises(ValueError):
        retry(0)
    ok = F.parse_faults({"bench": "retry(2)", "BP0042": "warn", "expect": "FAIL"})
    assert str(ok["bench"]) == "retry(2)" and str(ok["expect"]) == "fail" and "BP0042" in ok
    assert {k: str(v) for k, v in F.parse_faults_option("bench=retry(2),dut=fail, bus=warn").items()} == {
        "bench": "retry(2)", "dut": "fail", "bus": "warn"}
    with pytest.raises(ValueError, match="key=action"):
        F.parse_faults_option("bench")


def test_retry_reruns_and_keeps_the_attempts():
    pod, bp = make()
    pod.inject = [fault("step_error", msg="flaky")]
    bp.faults.set(bench="retry(2)")
    runs = []
    orig = pod.op_run

    def op_run(req):
        runs.append(1)
        if len(runs) == 3:
            pod.inject = []
        return orig(req)
    pod.op_run = op_run
    with pytest.warns(BenchPodFaultWarning, match="attempt .* retried") as rec:
        r = seq(bp)
    assert len(runs) == 3 and r.attempt == 3 and r.verdict == "passed"
    assert len(r.attempts) == 2 and [a.attempt for a in r.attempts] == [1, 2]
    assert r.attempts[0].faults[0].action == "retry(2)" and sum(issubclass(w.category, BenchPodFaultWarning) for w in rec) == 2


def test_retries_run_out_and_the_fault_fails():
    pod, bp = make()
    pod.inject = [fault("step_error")]
    bp.faults.set(bench=retry(1))
    with pytest.warns(BenchPodFaultWarning):
        with pytest.raises(SequenceBenchError, match="after 2 attempts"):
            seq(bp)
    assert pod.runs == 2


def test_a_dut_fault_is_never_retried():
    pod, bp = make()
    pod.inject = [fault("step_error"), fault("expect")]
    bp.faults.set(bench="retry(3)")
    with pytest.raises(SequenceFaultError):
        seq(bp)
    assert pod.runs == 1                       # the DUT failure counts, no rerun hides it


def test_connection_loss_can_be_retried():
    pod, bp = make()
    pod.lose_link_on_run = True
    bp.faults.set(connection="retry(1)")
    with pytest.warns(BenchPodFaultWarning):
        with pytest.raises(SequenceBenchError):
            seq(bp)


def test_step_level_faults_in_the_source():
    @on_pod
    def tolerant(bp):
        bp.can.write(0x1, b"", faults={"bus": "ignore"})
        bp.gpio("A").low()

    assert "faults" not in tolerant.source and tolerant.source.count("\n") == 4
    assert 'bp.can.write(0x1, b""' in tolerant.source and "bp.gpio" in tolerant.source
    pod, bp = make()
    pod.inject = [{"cat": "bus", "line": tolerant.line_offset + 3, "step": 0, "message": "NACK"}]
    pod.status_override = "done"
    r = tolerant(bp)
    assert r.faults[0].action == "ignore" and r.faults[0].level == "step"
    pod.inject = [{"cat": "bus", "line": tolerant.line_offset + 4, "step": 1, "message": "NACK"}]
    with pytest.raises(SequenceFaultError):
        tolerant(bp)                           # the other line has no override


def test_step_faults_blanking_keeps_columns_and_validity():
    from embeddedci.benchpod.sequences.core import extract_step_faults

    src = ('@on_pod(faults={"bus": "warn"})\ndef f(bp):\n'
           '    bp.a(1, faults={"bus": "ignore"}, x=2)\n'
           '    bp.b(\n        1,\n        faults={"bus": "ignore"},\n    )\n'
           '    bp.c(faults={"bus": "ignore"})\n')
    out, found = extract_step_faults(src)
    import ast
    ast.parse(out)
    assert len(out) == len(src) and out.count("\n") == src.count("\n")
    assert found == {3: {"bus": "ignore"}, 4: {"bus": "ignore"}, 8: {"bus": "ignore"}}
    assert out.startswith('@on_pod(faults={"bus": "warn"})')        # the decorator keeps its own


def test_step_faults_must_be_a_literal_dict():
    from embeddedci.benchpod import SequenceCompileError

    with pytest.raises(SequenceCompileError, match="literal dict"):
        @on_pod
        def f(bp):
            policy = {}
            bp.a(faults=policy)


def test_function_level_policy_and_session_clear():
    pod, bp = make()
    pod.inject = [fault("bus")]

    @on_pod(faults={"bus": "ignore"})
    def lenient(bp):
        bp.can.write(0x1, b"")

    pod.status_override = "done"
    assert lenient(bp).faults[0].level == "function"
    assert bp.faults.get() == {}
    bp.faults.set(bus="warn")
    bp.faults.set_code("BP0042", "ignore")
    assert bp.faults.get() == {"bus": "warn", "BP0042": "ignore"}
    bp.faults.clear()
    assert bp.faults.get() == {}


def test_unsplit_faults_only_when_the_policy_shows_them():
    pod, bp = make()
    r = seq(bp)
    assert r.faults == []                                       # default ignore: a clean run has no faults
    bp.faults.set(unsplit="warn")
    with pytest.warns(BenchPodFaultWarning, match="whole command"):
        r = seq(bp)
    assert {f.category for f in r.faults} == {"unsplit"} and len(r.faults) == 2


def test_faults_error_points_at_the_line_of_the_fault():
    import traceback

    pod, bp = make()
    pod.inject = [fault("bus", line=seq.line_offset + 4)]
    with pytest.raises(SequenceFaultError) as ei:
        seq(bp)
    last = traceback.extract_tb(ei.value.__traceback__)[-1]
    assert last.filename == __file__ and last.lineno == seq.line_offset + 4
