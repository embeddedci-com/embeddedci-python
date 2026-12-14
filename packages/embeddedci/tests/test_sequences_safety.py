"""Timed sequences, phase 5b: safety. ``safe_state`` / ``monitor`` / ``max_duration=`` in the source, the feature
gate (rev 36), the run options (``link_timeout``, ``safe_state_on``, ``max_misses``, ``miss_ignore``), ``prog_hash``,
the result model, the new fault categories and the offline plan on the real compiler (those tests need wasmtime)."""

from __future__ import annotations

import importlib.util

import pytest

from embeddedci.benchpod import (BenchPod, MonitorStats, SafeStateReport, SequenceBenchError, SequenceFaultError,
                                 SequenceResult, Wiring, ms, on_pod, on_pod_source, sleep, us)
from embeddedci.benchpod import monitor as monitor_name
from embeddedci.benchpod import safe_state as safe_state_name
from embeddedci.benchpod import pod as pod_names
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.sequences import SequenceCompileError, faults as F, timing
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences import wire as seq_wire
from embeddedci.benchpod.sequences.core import safety_features
from embeddedci.benchpod.sequences.wire import run_options
from seq_fake import SeqPod

needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")

WIRING = {"version": 2, "la_mv": 3300, "supply": "5v",
          "signals": [{"name": "CHG_EN", "la": 13, "direction": "output"},
                      {"name": "ESTOP", "la": 6, "direction": "input"}]}


@pytest.fixture(autouse=True)
def _no_project_policy():
    seq_core.collect_results(None)
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    kw.setdefault("features_rev", 36)
    hashes = kw.pop("prog_hashes", False)
    pod = SeqPod(**kw)
    pod.prog_hashes = hashes
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def run_req(pod):
    return [q for q in pod.requests if q.get("op") == "run"][-1]


def ops(pod, op):
    return [q for q in pod.requests if q.get("op") == op]


SRC = '''
def charge(bp):
    with prepare():
        bp.power_on("5v")
    with safe_state():
        bp.gpio("CHG_EN").low()
        bp.power_off("5v")
    try:
        monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state", name="estop")
        bp.gpio("CHG_EN").high(max_duration=50 * ms)
        sleep(40 * ms)
        bp.gpio("CHG_EN").low()
    finally:
        bp.power_off("5v")
'''

PLAIN = '''
def plain(bp):
    bp.gpio("CHG_EN").high()
    sleep(1 * ms)
    bp.gpio("CHG_EN").low()
'''


# -- the names -------------------------------------------------------------------------------

def test_the_in_sequence_names_are_exported_and_only_work_on_the_pod():
    assert monitor_name is pod_names.monitor and safe_state_name is pod_names.safe_state
    for call in (lambda: safe_state_name(), lambda: monitor_name(True, every=1 * ms)):
        with pytest.raises(RuntimeError, match="@on_pod"):
            call()


def test_safety_features_are_found_in_the_source():
    assert safety_features(SRC) == ["with safe_state()", "monitor()", "max_duration="]
    assert safety_features(PLAIN) == []
    assert safety_features("def f(bp:\n") == []        # a syntax error: the pod reports it


# -- the feature gate ------------------------------------------------------------------------

@pytest.mark.parametrize("src, what", [
    (SRC, "with safe_state()"),
    ("def f(bp):\n    monitor(bp.gpio(1).read() == 0)\n    sleep(1 * ms)\n", "monitor()"),
    ("def f(bp):\n    bp.gpio(1).high(max_duration=1 * ms)\n", "max_duration="),
])
def test_safety_in_the_source_on_an_older_pod_is_refused_before_anything_is_sent(src, what):
    pod, bp = make(features_rev=35)
    fn = on_pod_source(src)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\.1\.0 or later") as info:
        fn(bp)
    assert what in str(info.value)
    assert info.value.feature == "sequence_safety"
    assert not ops(pod, "compile") and not ops(pod, "run")


@pytest.mark.parametrize("kw", [{"link_timeout": 5}, {"safe_state_on": "any_fault"}])
def test_an_explicit_safety_option_on_an_older_pod_is_refused(kw):
    pod, bp = make(features_rev=35)
    fn = on_pod_source(PLAIN, **kw)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\.1\.0 or later"):
        fn(bp)
    assert not ops(pod, "run")


def test_a_pod_without_the_feature_gets_no_safety_options_by_default():
    pod, bp = make(features_rev=35)
    on_pod_source(PLAIN, async_=True, faults={"timing": timing(max_misses=2)})(bp)
    assert not {"link_timeout_ms", "max_misses", "miss_ignore", "safe_state_on"} & set(run_req(pod))


def test_a_program_with_safety_runs_on_a_pod_with_the_feature():
    pod, bp = make()
    r = on_pod_source(SRC)(bp)
    assert r.verdict == "passed"
    assert ops(pod, "compile")


# -- run options -----------------------------------------------------------------------------

def test_link_timeout_defaults_to_2_s_for_an_async_run_and_nothing_for_a_sync_one():
    pod, bp = make()
    on_pod_source(PLAIN, async_=True)(bp)
    assert run_req(pod)["link_timeout_ms"] == 2000
    on_pod_source(PLAIN, async_=False)(bp)
    assert "link_timeout_ms" not in run_req(pod)


def test_link_timeout_is_10_s_over_the_cloud(monkeypatch):
    pod, bp = make()
    monkeypatch.setattr(seq_core, "_is_cloud", lambda _bp: True)
    on_pod_source(PLAIN, async_=True)(bp)
    assert run_req(pod)["link_timeout_ms"] == 10000
    on_pod_source(PLAIN.replace("sleep(1 * ms)", "sleep(3)"), link_timeout=0.4)(bp)
    assert run_req(pod)["async"] and run_req(pod)["link_timeout_ms"] == 400


def test_an_explicit_link_timeout_is_sent_in_ms_and_none_turns_it_off():
    pod, bp = make()
    on_pod_source(PLAIN, async_=True, link_timeout=0.5)(bp)
    assert run_req(pod)["link_timeout_ms"] == 500
    on_pod_source(PLAIN, async_=True, link_timeout=None)(bp)
    assert run_req(pod)["link_timeout_ms"] == 0
    with pytest.raises(ValueError, match="heartbeat polls"):
        on_pod_source(PLAIN, async_=False, link_timeout=3)(bp)
    on_pod_source(PLAIN, link_timeout=0.2)(bp)
    assert run_req(pod)["async"] and run_req(pod)["link_timeout_ms"] == 200


def test_the_poll_interval_stays_under_a_quarter_of_the_heartbeat(monkeypatch):
    pod, bp = make(async_polls=8)
    waits = []
    monkeypatch.setattr(seq_wire, "_sleep", waits.append)
    on_pod_source(PLAIN, async_=True, link_timeout=0.4)(bp)
    assert waits and max(waits) <= 0.1 + 1e-9
    waits.clear()
    on_pod_source(PLAIN, async_=True)(bp)                       # 2 s: the usual 0.5 s cap
    assert waits and max(waits) <= 0.5


def test_safe_state_on_is_sent_and_checked():
    pod, bp = make()
    on_pod_source(PLAIN, safe_state_on="any_fault")(bp)
    assert run_req(pod)["safe_state_on"] == "any_fault"
    with pytest.raises(ValueError, match="safe_state_on"):
        on_pod_source(PLAIN, safe_state_on="always")
    for bad in (0.1, 601, "2", True):
        with pytest.raises(ValueError, match="link_timeout"):
            run_options(link_timeout=bad)
    assert run_options() == {} and run_options(link_timeout=0) == {"link_timeout_ms": 0}


def test_timing_max_misses_in_the_policy_is_sent_to_the_pod():
    pod, bp = make()
    on_pod_source(PLAIN, faults={"timing": timing(max_misses=3)})(bp)
    req = run_req(pod)
    assert req["max_misses"] == 3 and "miss_ignore" not in req
    on_pod_source(PLAIN)(bp)
    assert "max_misses" not in run_req(pod)
    on_pod_source(PLAIN, faults={"timing": "warn"})(bp)
    assert "max_misses" not in run_req(pod)


def test_max_misses_from_the_session_level_too():
    pod, bp = make()
    bp.faults.set(timing=timing(max_misses=0))
    on_pod_source(PLAIN)(bp)
    assert run_req(pod)["max_misses"] == 0


@needs_engine
def test_a_step_with_its_own_timing_policy_is_listed_in_miss_ignore():
    pod, bp = make()
    src = '''
def f(bp):
    bp.gpio("WAKE").high()
    sleep(1 * ms)
    bp.gpio("WAKE").low(faults={"timing": "ignore"})
    sleep(1 * ms)
    bp.gpio("WAKE").high()
'''
    bp._wiring = Wiring.coerce({"version": 2, "la_mv": 3300,
                                "signals": [{"name": "WAKE", "la": 13, "direction": "output"}]})
    on_pod_source(src, faults={"timing": timing(max_misses=2)})(bp)
    req = run_req(pod)
    assert req["max_misses"] == 2 and req["miss_ignore"] == [2]       # the static index: the sleep is step 1


# -- prog_hash -------------------------------------------------------------------------------

def test_a_pod_without_prog_hash_is_compiled_before_every_run():
    pod, bp = make()
    fn = on_pod_source(PLAIN)
    fn(bp)
    fn(bp)
    assert pod.compiles == 2
    assert "prog_hash" not in run_req(pod)


def test_the_run_names_the_program_it_compiled_and_compiles_once_per_connection():
    pod, bp = make(prog_hashes=True)
    fn = on_pod_source(PLAIN)
    fn(bp)
    fn(bp)
    assert pod.compiles == 1
    assert run_req(pod)["prog_hash"] == pod.prog_hash


def test_a_program_another_client_replaced_is_compiled_again_on_bp0106():
    pod, bp = make(prog_hashes=True)
    fn = on_pod_source(PLAIN)
    fn(bp)
    pod.other_client_compiles()
    r = fn(bp)
    assert r.verdict == "passed"
    assert pod.compiles == 2 and len(ops(pod, "run")) == 3          # the refused run, then the retry
    assert run_req(pod)["prog_hash"] == pod.prog_hash


# -- the result ------------------------------------------------------------------------------

RESULT_EXTRA = {
    "monitors": [{"m": 0, "name": "estop", "line": 9, "every_us": 100, "on_fail": "safe_state", "confirm": 1,
                  "start_us": 0, "end_us": 5213.5, "samples": 52, "violations": 1, "first_violation_us": 5180.4,
                  "first_value": [1], "min": [0], "max": [1], "max_gap_us": 104.2, "slipped": 3, "max_slip_us": 14.1,
                  "tripped": True, "reaction_us": 21.3}],
    "safe_state": {"reason": "monitor", "monitor": 0, "trigger_us": 5180.4, "first_effect_us": 5201.7,
                   "reaction_us": 21.3, "ok": True, "failed_steps": 0, "ignored": 1},
    "link": {"timeout_ms": 2000, "last_seen_us": 8120.0, "lost": "timeout", "lost_us": 9014.2},
    "max_duration": [{"i": 5, "line": 10, "output": "LA13", "limit_us": 50000, "set_us": 1000.1, "reset_us": 51000.2,
                      "late_us": 13.0, "expired": True, "at_run_end": False, "reset_ok": True}],
}
TIMING_EXTRA = {"bounded_steps": 2, "hard_steps": 0, "misses": 3, "max_misses": 2, "load_pct": 12.5,
                "monitor_ns": 780000, "yields": 4}


def test_the_new_result_members_are_parsed():
    pod, bp = make()
    pod.result_extra = {**RESULT_EXTRA, "timing": TIMING_EXTRA}
    r = on_pod_source(PLAIN, faults={"monitor": "warn", "max_duration": "warn"})(bp)
    m = r.monitors[0]
    assert isinstance(m, MonitorStats)
    assert (m.m, m.name, m.line, m.on_fail, m.confirm, m.samples, m.violations) == (0, "estop", 9, "safe_state", 1, 52, 1)
    assert m.every == pytest.approx(100e-6) and m.first_violation == pytest.approx(5180.4e-6)
    assert m.first_value == [1] and m.min == [0] and m.max == [1]
    assert m.slipped == 3 and m.max_slip == pytest.approx(14.1e-6) and m.max_gap == pytest.approx(104.2e-6)
    assert m.tripped and m.reaction == pytest.approx(21.3e-6)
    ss = r.safe_state
    assert isinstance(ss, SafeStateReport)
    assert (ss.reason, ss.monitor, ss.ok, ss.ignored) == ("monitor", 0, True, 1)
    assert ss.trigger == pytest.approx(5180.4e-6) and ss.reaction == pytest.approx(21.3e-6)
    assert r.link.timeout == 2.0 and r.link.lost == "timeout" and r.link.last_seen == pytest.approx(8.12e-3)
    md = r.max_duration[0]
    assert (md.i, md.output, md.expired, md.at_run_end, md.reset_ok) == (5, "LA13", True, False, True)
    assert md.limit == pytest.approx(0.05) and md.late == pytest.approx(13e-6)
    t = r.timing
    assert (t.misses, t.max_misses, t.load_pct, t.monitor_ns, t.yields) == (3, 2, 12.5, 780000, 4)


def test_a_result_without_them_has_empty_members():
    pod, bp = make()
    r = on_pod_source(PLAIN)(bp)
    assert r.monitors == [] and r.safe_state is None and r.link is None and r.max_duration == []
    assert r.timing is None or r.timing.misses is None


def test_the_timeline_text_says_what_safety_did():
    pod, bp = make()
    pod.result_extra = {**RESULT_EXTRA, "timing": TIMING_EXTRA}
    r = on_pod_source(PLAIN, faults={"monitor": "warn", "max_duration": "warn"})(bp)
    text = r.table()
    assert "monitor" in text and "safe_state ran (monitor 0)" in text and "link lost (timeout)" in text
    assert "max_duration LA13" in text and "expired" in text


def test_the_new_members_survive_save_and_load(tmp_path):
    pod, bp = make()
    pod.result_extra = {**RESULT_EXTRA, "timing": TIMING_EXTRA}
    r = on_pod_source(PLAIN, faults={"monitor": "warn", "max_duration": "warn"})(bp)
    r2 = SequenceResult.load(r.save(tmp_path / "x.seq.json.gz"))
    assert r2.monitors == r.monitors and r2.safe_state == r.safe_state and r2.link == r.link
    assert r2.max_duration == r.max_duration
    assert (r2.timing.misses, r2.timing.load_pct, r2.timing.monitor_ns) == (3, 12.5, 780000)


# -- fault categories ------------------------------------------------------------------------

def test_the_new_categories_have_their_owners_and_defaults():
    owner = {"monitor": "dut", "safe_state": "bench", "max_duration": "dut", "connection": "bench"}
    for cat, who in owner.items():
        assert F.DEFAULTS[cat] == "fail" and cat in F.CATEGORIES
        from embeddedci.benchpod.sequences import SequenceFault
        assert SequenceFault(category=cat).owner == who
    F.parse_faults({"monitor": "warn", "safe_state": "retry(2)", "max_duration": "ignore"})
    with pytest.raises(ValueError, match="only bench faults"):
        F.parse_faults({"monitor": "retry(2)"})


def test_a_monitor_fault_fails_the_test_as_a_dut_fault():
    pod, bp = make()
    pod.inject = [{"cat": "monitor", "step": 1, "line": 9, "monitor": 0, "message": "monitor 0: not met"}]
    pod.result_extra = RESULT_EXTRA
    with pytest.raises(SequenceFaultError) as info:
        on_pod_source(PLAIN)(bp)
    assert not isinstance(info.value, SequenceBenchError)
    assert info.value.result.verdict == "failed" and info.value.faults[0].monitor == 0
    assert info.value.result.safe_state.reason == "monitor"


def test_a_max_duration_fault_is_a_dut_fault_and_a_safe_state_fault_a_bench_one():
    pod, bp = make()
    pod.inject = [{"cat": "max_duration", "step": 5, "line": 10, "message": "an output was held past its max_duration"}]
    with pytest.raises(SequenceFaultError) as info:
        on_pod_source(PLAIN)(bp)
    assert info.value.result.verdict == "failed"
    pod.inject = [{"cat": "safe_state", "step": 6, "line": 6, "code": "", "message": "a safe_state step failed"}]
    with pytest.raises(SequenceBenchError) as info:
        on_pod_source(PLAIN)(bp)
    assert info.value.result.verdict == "error"


def test_a_connection_fault_from_the_pod_is_a_bench_fault_and_the_misses_flag_is_kept():
    pod, bp = make()
    pod.inject = [{"cat": "connection", "message": "no command within link_timeout_ms"},
                  {"cat": "timing", "step": 1, "line": 3, "message": "step 1 ran 5 us late", "max_misses_exceeded": True}]
    pod.status_override = "aborted"
    with pytest.raises(SequenceBenchError) as info, pytest.warns(Warning, match="late"):
        on_pod_source(PLAIN, faults={"timing": "warn"})(bp)
    faults = info.value.result.faults
    assert faults[0].owner == "bench" and faults[1].max_misses_exceeded


def test_a_trip_with_no_failing_fault_is_inconclusive():
    pod, bp = make()
    pod.status_override = "aborted"
    pod.result_extra = {"safe_state": {"reason": "abort", "trigger_us": 10.0, "first_effect_us": 30.0,
                                       "reaction_us": 20.0, "ok": True, "failed_steps": 0, "ignored": 0}}
    with pytest.warns(Warning, match="inconclusive"):
        r = on_pod_source(PLAIN)(bp)
    assert r.verdict == "inconclusive" and r.safe_state.reason == "abort"


def test_a_monitor_fault_can_be_downgraded_by_the_policy():
    pod, bp = make()
    pod.inject = [{"cat": "monitor", "step": 1, "line": 9, "monitor": 0, "message": "not met"}]
    pod.status_override = "done"
    with pytest.warns(Warning, match="monitor"):
        r = on_pod_source(PLAIN, faults={"monitor": "warn"})(bp)
    assert r.verdict == "passed"


# -- the offline plan (the pod's compiler as WebAssembly) --------------------------------------

@needs_engine
def test_the_real_compiler_takes_safe_state_monitor_and_max_duration():
    fn = on_pod_source(SRC)
    info = fn.compile()
    assert info.steps >= 6
    tl = fn.plan(wiring=Wiring.coerce(WIRING))
    sections = {s.section for s in tl.steps}
    assert "safe_state" in sections
    safe = [s for s in tl.steps if s.section == "safe_state"]
    assert [s.cmd for s in safe] == ["gpio.low", "power_off"] and all(s.level for s in safe)
    timed = [s for s in tl.steps if s.max_duration]
    assert len(timed) == 1 and timed[0].max_duration == pytest.approx(0.05)
    assert len(tl.monitors) == 1
    m = tl.monitors[0]
    assert (m.name, m.read, m.on_fail, m.scope) == ("estop", "gpio", "safe_state", "body")
    assert m.every == pytest.approx(100e-6) and m.cost == pytest.approx(20e-6) and m.load_pct == 20
    assert tl.monitor_load_pct == 20
    text = str(tl)
    assert "monitor" in text and "max_duration" in text and "runs from the trip" in text


@needs_engine
def test_the_plan_ignores_the_executor_only_options():
    fn = on_pod_source(SRC, link_timeout=1, safe_state_on="any_fault")
    assert fn.plan(wiring=Wiring.coerce(WIRING)).monitors


@needs_engine
def test_a_monitor_that_trips_safe_state_without_one_is_a_compile_error():
    src = '''
def f(bp):
    monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state")
    sleep(1 * ms)
'''
    with pytest.raises(SequenceCompileError) as info:
        on_pod_source(src).compile()
    assert "safe_state" in str(info.value)


@needs_engine
def test_a_monitor_every_below_its_minimum_is_a_refusal_of_the_plan():
    src = '''
def f(bp):
    monitor(bp.gpio("ESTOP").read() == 0, every=10 * us)
    sleep(1 * ms)
'''
    with pytest.raises(SequenceCompileError):
        on_pod_source(src).plan(wiring=Wiring.coerce(WIRING))


# -- link loss: reconnect and read the pod's stored result ---------------------------------------

@pytest.fixture
def fast(monkeypatch):
    """No real waiting; a fake clock that advances by every pause."""
    now = [0.0]
    monkeypatch.setattr(seq_wire, "_clock", lambda: now[0])
    monkeypatch.setattr(seq_wire, "_sleep", lambda t: now.__setitem__(0, now[0] + t))
    return now


LINK_RESULT = {"link": {"timeout_ms": 0, "last_seen_us": 10.0, "lost": "closed", "lost_us": 12.0},
               "safe_state": {"reason": "link", "trigger_us": 12.0, "first_effect_us": 24.0, "reaction_us": 12.0,
                              "ok": True, "failed_steps": 0, "ignored": 0}}


def test_a_sync_run_whose_link_is_lost_reads_the_result_after_reconnecting(fast):
    pod, bp = make()
    pod.lose_link_after_run = True
    pod.drop_status_after_loss = 2                       # the pod is not back for the first two tries
    pod.result_extra = LINK_RESULT
    pod.inject = [{"cat": "connection", "message": "the run's connection closed"}]
    with pytest.raises(SequenceBenchError) as info:
        on_pod_source(PLAIN, async_=False)(bp)
    r = info.value.result
    assert r.link.lost == "closed" and r.safe_state.reason == "link"
    assert [f.category for f in r.faults] == ["connection"] and r.faults[0].message.startswith("the run's")
    assert len(ops(pod, "run")) == 1                     # not run again


def test_an_async_run_whose_link_breaks_while_polling_reads_the_result(fast):
    pod, bp = make(async_polls=1)
    pod.lose_link_at_poll = 1
    pod.result_extra = LINK_RESULT
    r = on_pod_source(PLAIN, async_=True)(bp)            # no fault in the stored result: it passes
    assert r.link.lost == "closed" and r.safe_state is not None
    assert len(ops(pod, "run")) == 1


def test_a_lost_reply_chunk_is_read_again_from_the_stored_result(fast):
    pod, bp = make(result_chunk=200)
    pod.result_extra = LINK_RESULT

    first = pod.op_result
    calls = []

    def flaky(req):
        calls.append(req["offset"])
        return first(req)
    pod.op_result = flaky
    pod.lose_result_reads = 1
    r = on_pod_source(PLAIN, async_=False)(bp)
    assert r.safe_state is not None and len(ops(pod, "run")) == 1


def test_a_result_that_cannot_be_read_keeps_the_connection_fault_with_a_clear_message(fast):
    pod, bp = make()
    pod.lose_link_after_run = True
    pod.drop_status_after_loss = 1000
    with pytest.raises(SequenceBenchError) as info:
        on_pod_source(PLAIN, async_=False)(bp)
    msg = info.value.faults[0].message
    assert info.value.faults[0].category == "connection" and "could not read the run's result back" in msg
    assert fast[0] <= 10.5                               # bounded: about 10 s in all


def test_a_run_that_never_reached_the_pod_is_not_recovered(fast):
    pod, bp = make()
    pod.lose_link_on_run = True
    with pytest.raises(SequenceBenchError) as info:
        on_pod_source(PLAIN, async_=False)(bp)
    assert info.value.faults[0].category == "connection" and fast[0] == 0.0     # gave up at once, read nothing


def test_an_older_pod_keeps_todays_behavior(fast):
    pod, bp = make(features_rev=35)
    pod.lose_link_after_run = True
    with pytest.raises(SequenceBenchError) as info:
        on_pod_source(PLAIN, async_=False)(bp)
    assert "reconnected" not in info.value.faults[0].message
    assert not ops(pod, "result")


def test_ctrl_c_drops_the_link_reconnects_aborts_and_reads_the_result(fast):
    pod, bp = make()
    real = pod.op_run

    def interrupted(req):
        real(req)
        raise KeyboardInterrupt
    pod.op_run = interrupted
    pod.result_extra = LINK_RESULT
    with pytest.raises(KeyboardInterrupt) as info:
        on_pod_source(PLAIN, async_=False)(bp)
    kinds = [q.get("op") or q["cmd"] for q in pod.requests]
    assert "<drop>" in kinds and "abort" in kinds
    assert kinds.index("<drop>") < kinds.index("abort") < max(i for i, k in enumerate(kinds) if k == "result")
    assert info.value.result_doc["link"]["lost"] == "closed"


def test_timing_fpga_broken_and_yield_round_trip(tmp_path):
    from embeddedci.benchpod.sequences.result import SequenceTiming
    from embeddedci.benchpod.sequences.store import _build_timing
    import dataclasses
    t = SequenceTiming.from_json({
        "fpga": {"clk_hz": 24000000, "lead_min_ns": 900, "lead_min_step": 3,
                 "broken": {"off_plan": 1, "flags": 2, "not_applied": 3, "failed": 4, "off_max_ns": 500}},
        "yield": {"tick": 1, "mon_sleep": 2, "served": 3, "busy": 4, "busy_kind": 12,
                  "serve_max_ns": 330000, "serve_parts_ns": [1, 2, 3], "head": "abc"}})
    assert t.fpga.lead_min_ns == 900 and t.fpga.lead_min_step == 3
    assert t.fpga.broken.not_applied == 3 and t.fpga.broken.off_max_ns == 500
    assert t.yield_info.busy_kind == 12 and t.yield_info.serve_parts_ns == [1, 2, 3]
    back = _build_timing(dataclasses.asdict(t))
    assert back.fpga.broken == t.fpga.broken and back.yield_info == t.yield_info
    assert SequenceTiming.from_json({}).yield_info is None
