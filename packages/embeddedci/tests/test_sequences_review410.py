"""Fixes from the 4.1.0 whole-release review (client side): a result with no steps, recovery after a lost link,
per-step lateness in assert_timing, tolerances by plan index, guard tasks, the timeline's end and its lost records,
and print text cut inside a character."""

from __future__ import annotations

import types

import pytest

from embeddedci.benchpod import (BenchPod, BenchPodFaultWarning, SequenceBenchError, SequenceResult, ms, on_pod,
                                 on_pod_source, us)
from embeddedci.benchpod.errors import firmware_error
from embeddedci.benchpod.sequences import checks
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences import timeline as tl_mod
from embeddedci.benchpod.sequences import wire as seq_wire
from embeddedci.benchpod.sequences.core import _check_tolerances, _tol_targets
from seq_fake import SeqPod
from tl_fake import FakeTime, TlPod, install

PLAIN = '''
def plain(bp):
    bp.gpio("CHG_EN").high()
    sleep(1 * ms)
    bp.gpio("CHG_EN").low()
'''
WIRING = {"version": 2, "la_mv": 3300, "signals": [{"name": "CHG_EN", "la": 13, "direction": "output"}]}


@pytest.fixture(autouse=True)
def _no_collection():
    seq_core.collect_results(None)
    yield


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="", wiring=WIRING)


# -- H1 -------------------------------------------------------------------------------------------

def test_a_result_the_pod_sent_without_steps_fails_the_run():
    pod, bp = make(features_rev=36)
    pod.result_extra = {"steps": [], "steps_unavailable": True}
    with pytest.raises(SequenceBenchError, match="did not fit"):
        on_pod_source(PLAIN)(bp)


def test_steps_unavailable_is_in_the_result_and_in_print_when_the_policy_allows_it():
    pod, bp = make(features_rev=36)
    pod.result_extra = {"steps": [], "steps_unavailable": True}
    r = on_pod_source(PLAIN, faults={"step_error": "warn"})(bp)
    assert r.steps_unavailable and any("did not fit" in f.message for f in r.faults)
    assert "steps unavailable" in str(r)


def test_no_steps_with_counted_timed_steps_is_a_cut_result_too():
    pod, bp = make(features_rev=36)
    pod.result_extra = {"steps": [], "timing": {"bounded_steps": 3, "hard_steps": 0}}
    with pytest.raises(SequenceBenchError, match="no steps"):
        on_pod_source(PLAIN)(bp)


def test_a_normal_result_is_not_flagged():
    pod, bp = make(features_rev=36)
    r = on_pod_source(PLAIN)(bp)
    assert not r.steps_unavailable and r.ok


# -- M4 -------------------------------------------------------------------------------------------

@pytest.fixture
def fast(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(seq_wire, "_clock", lambda: now[0])
    monkeypatch.setattr(seq_wire, "_sleep", lambda t: now.__setitem__(0, now[0] + t))
    return now


def test_recovery_waits_while_the_pod_says_running_and_retries_a_result_that_is_not_there_yet(fast):
    pod, bp = make(features_rev=36)
    pod.lose_link_after_run = True
    gone = [2]
    first = pod.op_result

    def result(req):
        if gone[0] > 0:
            gone[0] -= 1
            raise firmware_error("", cmd="sequence", code="BP0109", values={"name": "seq_result_gone"})
        return first(req)
    pod.op_result = result
    status = pod.op_status
    seen = []

    def st(req):
        out = status(req)
        out = {**out, "done": True, "running": len(seen) < 1, "status": "running" if len(seen) < 1 else "done"}
        seen.append(1)
        return out
    pod.op_status = st
    r = on_pod_source(PLAIN, async_=False)(bp)
    assert r.steps and gone[0] == 0 and len(seen) >= 2         # waited, then read until it was stored


# -- M5 -------------------------------------------------------------------------------------------

def _truncated(late_max_ns):
    doc = {"status": "done", "steps": [{"i": 0, "line": 3, "cmd": "gpio.high", "sec": "body", "planned_us": 0,
                                        "started_us": 0, "late_ns": 0, "ok": True}],
           "steps_truncated": {"dropped": 999, "per_step": [{"i": 0, "count": 1000, "late_min_ns": 0,
                                                             "late_max_ns": late_max_ns, "late_mean_ns": 10}]}}
    return SequenceResult.from_json(doc)


def test_assert_timing_looks_at_the_lateness_of_occurrences_the_pod_did_not_list():
    out = checks.timing(_truncated(5_000_000), 100e-6)
    assert out.status == "failed" and "1000 runs" in out.message
    assert checks.timing(_truncated(20_000), 100e-6).status == "passed"


# -- M6 -------------------------------------------------------------------------------------------

HELPERS = '''
def helper(bp):
    bp.gpio(1).high()


def seq(bp):
    bp.gpio(2).high()
    sleep(1 * ms, tol=5 * us)
    helper(bp)
    sleep(1 * ms, tol=7 * us)
    bp.gpio(3).high()
    sleep(1 * ms, tol=9 * us)
'''


def _plan():
    return [{"i": 0, "line": 7, "section": "body"}, {"i": 1, "line": 3, "section": "body"},
            {"i": 2, "line": 11, "section": "body"}]


def test_a_sleeps_tolerance_goes_to_the_step_by_plan_index_also_before_a_helper():
    prog = on_pod_source(HELPERS)._program
    t = _tol_targets(prog, _plan())
    lines = sorted(prog.step_tols)
    assert [t[ln] for ln in lines] == [1, 2, None]           # the helper's step, the next call, nothing after


def test_a_tolerance_that_finds_no_step_warns():
    prog = on_pod_source(HELPERS)._program
    doc = {"status": "done", "steps": [{"i": i, "line": ln, "cmd": "gpio.high", "sec": "body", "ok": True}
                                       for i, ln in ((0, 7), (1, 3), (2, 11))]}
    r = SequenceResult.from_json(doc)
    r.plan = _plan()
    r.capture = types.SimpleNamespace(read_error="", error=None)
    with pytest.warns(BenchPodFaultWarning, match="no step after it"):
        try:
            _check_tolerances(r, prog)
        except AttributeError:
            pass                                             # the fake capture has nothing to measure
    assert [s.tol for s in r.steps] == [None, pytest.approx(5e-6), pytest.approx(7e-6)]


# -- M14 ------------------------------------------------------------------------------------------

def test_a_result_with_a_cut_character_is_still_read():
    pod, bp = make(features_rev=36)
    w = seq_wire.SequenceWire(bp)
    text = '{"status":"done","prints":[{"text":"a'.encode() + "é".encode()[:1] + b'"}]}'
    w.result_chunk = lambda run_id, offset: {"total": len(text), "data": text.decode("utf-8", "surrogateescape")}
    doc = w.read_result(1)
    assert doc["status"] == "done" and doc["prints"][0]["text"].startswith("a")


# -- timeline: the end failing, lost records ---------------------------------------------------------

def tl_make(monkeypatch, **kw):
    t = FakeTime()
    install(monkeypatch, t)
    pod = TlPod(t, **kw)
    return t, pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def test_a_timeline_whose_end_raises_is_closed_on_the_pod(monkeypatch):
    t, pod, bp = tl_make(monkeypatch)

    def boom(self):
        raise RuntimeError("push failed")
    monkeypatch.setattr(tl_mod.TimelineSession, "_push_all", boom)
    with pytest.raises(RuntimeError, match="push failed"):
        with bp.timeline():
            bp.set_gpio(3, 1)
    closes = [q for q in pod.requests if q.get("op") == "tl_close"]
    assert closes and closes[-1]["drain"] is False
    assert bp._recorder is None


def test_records_the_pod_dropped_are_reported(monkeypatch):
    t, pod, bp = tl_make(monkeypatch)
    pod.poll_extra = {"lost": 3}
    with pytest.warns(BenchPodFaultWarning, match="dropped 3 step records"):
        with bp.timeline() as tl:
            bp.set_gpio(3, 1)
            bp.sleep(1 * ms)
            bp.set_gpio(3, 0)
    assert tl.result.records_lost == 3


# -- L24: a run that was resent after a lost link is not started again after BP0106 ----------------------------

def _no_program_once(pod, *, resent):
    real = pod.op_run
    left = [1]

    def run(req):
        if left[0]:
            left[0] -= 1
            if resent:
                pod.request_resends = getattr(pod, "request_resends", 0) + 1     # the transport sent the line again
            raise firmware_error("", cmd="sequence", code="BP0106", values={"name": "seq_no_program"})
        return real(req)
    pod.op_run = run


def test_no_program_after_a_resend_does_not_start_the_sequence_again():
    pod, bp = make(features_rev=36)
    _no_program_once(pod, resent=True)
    with pytest.raises(SequenceBenchError, match="not started again"):
        on_pod_source(PLAIN)(bp)
    assert pod.runs == 0 and pod.compiles == 1


def test_no_program_without_a_resend_still_compiles_and_runs_again():
    pod, bp = make(features_rev=36)
    _no_program_once(pod, resent=False)
    r = on_pod_source(PLAIN)(bp)
    assert r.ok and pod.compiles == 2 and pod.runs == 1
