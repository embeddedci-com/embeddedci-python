"""Timing levels (phase 2): the run options, the level fields of a result, the timing fault, the
gate code, BP0110 and BP0111 as program errors at the step's line, trigger_out, and the offline
plan (schedule check and levels) on the real compiler."""

from __future__ import annotations

import importlib.util
import traceback
import warnings

import pytest

from embeddedci.benchpod import (BenchPod, BenchPodFaultWarning, SequenceCompileError, SequenceFaultError,
                                 SequenceLevelError, SequenceRecordError, SequenceScheduleError, Wiring, ms,
                                 on_pod, on_pod_source, sleep, us)
from embeddedci.benchpod.errors import UnsupportedFeatureError, firmware_error
from embeddedci.benchpod.sequences import faults as F
from embeddedci.benchpod.sequences.result import SequenceResult
from embeddedci.benchpod.sequences.wire import gate_refusal, run_options
from seq_fake import SeqPod


@pytest.fixture(autouse=True)
def _no_project_policy():
    """The pytester runs of test_sequences_pytest.py leave their project-level policy in this
    process; these tests are about the defaults."""
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def run_req(pod):
    return [q for q in pod.requests if q.get("op") == "run"][-1]


@on_pod
def blip(bp):
    bp.gpio("WAKE").high()
    sleep(1 * ms)
    bp.gpio("WAKE").low()


# -- the options -----------------------------------------------------------------------------

def test_run_options_reach_the_pod_and_default_to_nothing():
    pod, bp = make()
    blip(bp)
    req = run_req(pod)
    assert not {"require", "trigger_out", "mark_steps", "allow_overlap"} & set(req)

    @on_pod(require="bounded", trigger_out=9, mark_steps="LA10", allow_overlap=True)
    def timed(bp):
        bp.gpio("WAKE").high()

    timed(bp)
    req = run_req(pod)
    assert req["require"] == "bounded" and req["trigger_out"] == "LA9" and req["mark_steps"] == "LA10"
    assert req["allow_overlap"] is True
    assert timed.options == {"require": "bounded", "trigger_out": "LA9", "mark_steps": "LA10",
                             "allow_overlap": True}


def test_a_wiring_name_is_a_pin_and_false_leaves_overlap_out():
    assert run_options(trigger_out="SCOPE", allow_overlap=False) == {"trigger_out": "SCOPE"}
    assert run_options() == {}


def test_bad_options_fail_where_they_are_written():
    for bad in ({"require": "soft"}, {"trigger_out": True}, {"mark_steps": 1.5}, {"trigger_out": ""},
                {"allow_overlap": "yes"}):
        with pytest.raises(ValueError):
            run_options(**bad)
    with pytest.raises(ValueError, match="require"):
        on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", require="nope")
    pod, bp = make()
    with pytest.raises(ValueError, match="allow_overlap"):
        bp.sequence(allow_overlap="x")


def test_on_pod_source_and_the_recorder_take_the_same_options():
    pod, bp = make()
    f = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", require="bounded", mark_steps=3)
    f(bp)
    assert run_req(pod)["require"] == "bounded" and run_req(pod)["mark_steps"] == "LA3"
    with bp.sequence(require="bounded", trigger_out="LA7", allow_overlap=True) as seq:
        bp.gpio(1).high()
        seq.sleep(1 * ms)
        bp.gpio(1).low()
    req = run_req(pod)
    assert req["require"] == "bounded" and req["trigger_out"] == "LA7" and req["allow_overlap"] is True
    assert seq.options == {"require": "bounded", "trigger_out": "LA7", "allow_overlap": True}


def test_options_on_a_pod_without_timing_levels_are_refused_before_sending():
    pod, bp = make(features_rev=30)
    blip(bp)                                                  # no options: fine on the old firmware
    assert pod.runs == 1

    @on_pod(require="bounded")
    def strict(bp):
        bp.gpio("WAKE").high()

    with pytest.raises(UnsupportedFeatureError, match="require") as ei:
        strict(bp)
    assert ei.value.feature == "sequence_timing" and pod.runs == 1


# -- the result ------------------------------------------------------------------------------

def test_level_fields_timing_and_trigger_out_in_the_result():
    pod, bp = make()
    pod.step_extra = {
        "gpio.high": {"level": "bounded", "resource": "fpga", "effect_us": 1006.5, "masked_ns": 12100,
                      "late_ns": 120, "late_us": 0.12},
        "gpio.low": {"level": "bounded", "resource": "fpga", "effect_us": 2006.5, "masked_ns": 11800,
                     "late_ns": 400, "conflict_with": 0, "trigger": True},
    }
    pod.result_extra = {
        "timing": {"bounded_steps": 2, "max_late_us": 0.4, "max_late_step": 1, "max_masked_ns": 12100},
        "trigger_out": {"la": 9, "issued_us": -13, "effect_us": -0.4, "late_ns": 120, "ok": True, "with_step": 0},
        "mark_steps": {"la": 10}}
    r = blip(bp)
    a, b = r.steps
    assert a.level == "bounded" and a.bounded and a.resource == "fpga"
    assert a.effect == pytest.approx(1006.5e-6) and a.masked == pytest.approx(12.1e-6)
    assert a.late_ns == 120 and a.late == pytest.approx(0.12e-6)
    assert a.conflict_with is None and a.trigger is False
    assert b.conflict_with == 0 and b.trigger is True and b.late_ns == 400
    t = r.timing
    assert t.bounded_steps == 2 and t.max_late == pytest.approx(0.4e-6) and t.max_late_step == 1
    assert t.max_masked == pytest.approx(12.1e-6)
    to = r.trigger_out
    assert to.la == 9 and to.issued == pytest.approx(-13e-6) and to.effect == pytest.approx(-0.4e-6)
    assert to.late_ns == 120 and to.ok is True and to.with_step == 0
    assert r.mark_steps == 10


def test_a_result_without_level_fields_has_none():
    pod, bp = make()
    r = blip(bp)
    assert r.timing is None and r.trigger_out is None and r.mark_steps is None
    assert r.steps[0].level == "" and r.steps[0].effect is None and r.steps[0].unsplit is True


def test_the_result_timeline_has_a_level_column():
    pod, bp = make()
    pod.step_extra = {"gpio.high": {"level": "bounded"}, "gpio.low": {"level": "best_effort"}}
    r = blip(bp)
    lines = r.timeline().splitlines()
    head = lines[0].split()
    assert "level" in head and head.index("level") == head.index("command") + 1
    assert "bounded" in lines[2] and "best_effort" in lines[3]
    # an older pod's step that ran its whole command reads as best effort; a setup step has no level
    old = SequenceResult.from_json({"steps": [
        {"i": 0, "line": 1, "cmd": "gpio", "sec": "body", "unsplit": True, "planned_us": 0},
        {"i": 1, "line": 2, "cmd": "target_power", "sec": "setup"}]})
    rows = old.timeline().splitlines()
    assert "best_effort" in rows[2] and rows[3].split()[3:5] == ["target_power", "-"]


# -- the timing fault ------------------------------------------------------------------------

def late_fault():
    return {"cat": "timing", "step": 0, "line": 3, "message": "step 0 started 3.2 us late (bound 2 us)"}


def test_a_late_bounded_step_is_a_warning_by_default():
    pod, bp = make()
    pod.inject = [late_fault()]
    pod.status_override = "done"
    with pytest.warns(BenchPodFaultWarning, match="timing"):
        r = blip(bp)
    assert r.verdict == "passed" and r.faults[0].cat == "timing" and r.faults[0].action == "warn"
    assert r.faults[0].owner == "bench" and r.faults[0].level == "default"


def test_the_timing_policy_can_fail_or_ignore_it():
    assert F.DEFAULTS["timing"] == "warn" and "timing" in F.CATEGORIES
    pod, bp = make()
    pod.inject = [late_fault()]
    pod.status_override = "done"
    strict = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", faults={"timing": "fail"})
    with pytest.raises(SequenceFaultError) as ei:
        strict(bp)
    assert ei.value.faults[0].cat == "timing"
    quiet = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", faults={"timing": "ignore"})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        r = quiet(bp)
    assert r.faults[0].action == "ignore"
    bp.faults.set(bench="fail")                              # a bench= shorthand reaches it too
    with pytest.raises(SequenceFaultError):
        blip(bp)


# -- gate_code -------------------------------------------------------------------------------

def refusal(code, **values):
    return firmware_error("", cmd="sequence", code=code, values=values)


def test_gate_code_is_used_and_the_detail_text_is_the_fallback():
    new = refusal("BP0100", step=2, line=9, detail="the pin is in use", gate_code="BP0031")
    g = gate_refusal(new)
    assert g.code == "BP0031" and g.step == 2 and g.line == 9 and g.message == "the pin is in use"
    old = refusal("BP0100", step=2, line=9, detail="gpio would be refused: LA3 is in use BP0031")
    g = gate_refusal(old)
    assert g.code == "BP0031" and g.step == 2
    plain = refusal("BP0100", step=2, line=9, detail="the pin name 'X' is unknown", gate_code="")
    assert gate_refusal(plain) is None


def test_a_gate_refusal_is_a_step_fault_with_the_gates_code():
    pod, bp = make()
    pod.run_error = refusal("BP0100", step=0, line=3, detail="LA3 is in use by uart", gate_code="BP0031")
    with pytest.raises(SequenceFaultError) as ei:
        blip(bp)
    f = ei.value.faults[0]
    assert f.cat == "step_error" and f.code == "BP0031" and f.step == 0 and f.line == 3


# -- BP0110 and BP0111 -----------------------------------------------------------------------

def test_a_schedule_conflict_is_a_program_error_at_the_steps_line():
    pod, bp = make()
    pod.run_error = refusal("BP0110", step=1, line=blip.line_offset + 5, other=0, resource="fpga",
                            detail="step 1 comes 0 us after step 0; the FPGA link needs 11 us")
    with pytest.raises(SequenceScheduleError) as ei:
        blip(bp)
    e = ei.value
    assert isinstance(e, SequenceCompileError) and e.code == "BP0110"
    assert (e.step, e.other, e.resource) == (1, 0, "fpga")
    assert e.filename == __file__ and e.line == blip.line_offset + 5
    assert "collides with step 0 on fpga" in str(e) and "allow_overlap=True" in str(e)
    assert traceback.extract_tb(e.__traceback__)[-1].filename == __file__
    assert traceback.extract_tb(e.__traceback__)[-1].lineno == blip.line_offset + 5


def test_a_level_refusal_is_a_program_error_at_the_steps_line():
    pod, bp = make()
    pod.run_error = refusal("BP0111", step=2, line=blip.line_offset + 4, level="best_effort", required="bounded",
                            detail="adc_read is not split")
    with pytest.raises(SequenceLevelError) as ei:
        blip(bp)
    e = ei.value
    assert e.code == "BP0111" and (e.step, e.level, e.required) == (2, "best_effort", "bounded")
    assert e.line == blip.line_offset + 4 and "would run best effort" in str(e) and "best_effort" not in str(e) and "adc_read is not split" in str(e)
    assert "drop require" in str(e)


def test_the_refusals_are_in_the_catalog_with_their_values():
    from embeddedci.benchpod.errors import error_catalog

    codes = error_catalog()["codes"]
    assert codes["BP0110"]["name"] == "seq_schedule_conflict"
    assert set(codes["BP0110"]["args"]) >= {"step", "line", "other", "resource"}
    assert codes["BP0111"]["name"] == "seq_level_not_met"
    assert "gate_code" in codes["BP0100"]["args"]


# -- trigger_out in a recorded block ---------------------------------------------------------

def test_trigger_out_is_recorded_as_the_builtin():
    pod, bp = make()
    with bp.sequence() as seq:
        bp.trigger_out(9, 10 * us)
        bp.gpio(3).high()
        seq.sleep(1 * ms)
        bp.trigger_out(9, polarity="low")
        bp.trigger_out(9, level=1)
    body = [ln.strip() for ln in seq.source.splitlines()[2:]]
    assert body[0] == "bp.trigger_out(9, 10 * us)"
    assert body[4] == 'bp.trigger_out(9, polarity="low")'
    assert body[5] == "bp.trigger_out(9, level=1)"


def test_trigger_out_outside_a_sequence_says_where_it_belongs():
    pod, bp = make()
    with pytest.raises(SequenceRecordError, match="step of a timed sequence"):
        bp.trigger_out(9, 5 * us)
    assert not pod.requests or all(q["cmd"] != "gpio" for q in pod.requests)
    with pytest.raises(ValueError):
        bp.trigger_out(9, 5 * us, polarity="up")
    with pytest.raises(ValueError):
        bp.trigger_out(9, 5 * us, level=1)


# -- the offline plan on the real compiler ---------------------------------------------------

needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")

WIRING = Wiring.coerce({"version": 2, "signals": [
    {"name": "A", "la": 3, "direction": "output"}, {"name": "B", "la": 4, "direction": "output"},
    {"name": "SCOPE", "la": 9, "direction": "output"}]})


@on_pod
def spaced(bp):
    bp.gpio("A").high()
    sleep(1 * ms)
    bp.gpio("A").low()
    sleep(1 * ms)
    bp.trigger_out("B", 10 * us)
    sleep(1 * ms)
    bp.power_status()


@needs_engine
def test_the_timeline_shows_level_resource_and_effect():
    tl = spaced.timeline(wiring=WIRING)
    assert [(s.cmd, s.level, s.resource) for s in tl.steps] == [
        ("gpio.high", "hard", "fpga"), ("gpio.low", "hard", "fpga"),
        ("trigger_out", "hard", "stepper"), ("power_status", "best_effort", "")]
    assert tl.steps[0].effect == pytest.approx(0.0, abs=1e-6) and tl.steps[3].effect is None
    assert tl.steps[1].effect == pytest.approx(1e-3, abs=2e-6)       # the change reaches the pin at the planned time
    text = str(tl)
    head = text.splitlines()[0].split()
    assert head == ["step", "line", "section", "command", "level", "resource", "planned", "effect"]
    assert "hard" in text and "best_effort" in text and "1.00" in text


@needs_engine
def test_the_timeline_reports_a_schedule_conflict_at_its_line():
    @on_pod
    def tight(bp):
        bp.gpio("A").high()
        sleep(1 * us)
        bp.gpio("B").low()

    with pytest.raises(SequenceScheduleError) as ei:
        tight.timeline(wiring=WIRING)
    e = ei.value
    assert (e.step, e.other, e.resource) == (2, 0, "fpga") and e.line == tight.line_offset + 5
    assert e.filename == __file__ and "collides with step 0 on fpga" in str(e) and e.code == "BP0110"
    assert traceback.extract_tb(e.__traceback__)[-1].lineno == tight.line_offset + 5

    @on_pod(allow_overlap=True)
    def tight_ok(bp):
        bp.gpio("A").high()
        sleep(1 * us)
        bp.gpio("B").low()

    tl = tight_ok.timeline(wiring=WIRING)
    assert [s.conflict_with for s in tl.steps] == [None, 0]


@needs_engine
def test_steps_with_nothing_between_them_chain_instead_of_conflicting():
    @on_pod
    def strobe(bp):
        bp.gpio("A").high()
        bp.gpio("A").low()

    tl = strobe.timeline(wiring=WIRING)
    a, b = tl.steps
    assert a.chained is False and b.chained is True and a.planned == 0.0
    assert 5e-6 < b.planned < 25e-6                         # moved after the first write plus the guard
    assert "chained" not in str(tl) and b.level == "bounded"


@needs_engine
def test_require_bounded_names_the_first_best_effort_step():
    strict = on_pod_source(spaced.source.replace("@on_pod\n", ""), filename=__file__,
                           line_offset=spaced.line_offset + 1, require="bounded")
    with pytest.raises(SequenceLevelError) as ei:
        strict.timeline(wiring=WIRING)
    e = ei.value
    assert e.code == "BP0111" and e.level == "best_effort" and e.required == "bounded"
    assert e.step == 6                                      # sleeps count as steps
    assert "would run best effort, the program requires bounded" in str(e) and "best_effort" not in str(e)
    assert "power_status" in open(__file__).read().splitlines()[e.line - 1]

    @on_pod(require="bounded")
    def all_bounded(bp):
        bp.gpio("A").high()
        sleep(1 * ms)
        bp.gpio("A").low()

    assert [s.level for s in all_bounded.timeline(wiring=WIRING).steps] == ["hard", "hard"]


@needs_engine
def test_options_reach_the_plan_and_require_hard_checks_the_spacing():
    @on_pod(trigger_out="SCOPE", mark_steps=7)
    def marked(bp):
        bp.gpio("A").high()
        sleep(1 * ms)
        bp.gpio("A").low()

    tl = marked.timeline(wiring=WIRING)
    assert len(tl.steps) == 2 and all(s.level == "hard" for s in tl.steps)

    # gpio steps 41 us or more apart plan hard; closer ones stay bounded and are refused by require="hard"
    ok = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n    sleep(100 * us)\n    bp.gpio(1).low()\n",
                       require="hard")
    assert [s.level for s in ok.timeline(wiring=WIRING).steps] == ["hard", "hard"]
    close = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n    sleep(20 * us)\n    bp.gpio(1).low()\n",
                          require="hard")
    with pytest.raises(SequenceLevelError) as ei:
        close.timeline(wiring=WIRING)
    assert ei.value.required == "hard" and ei.value.level == "bounded" and ei.value.step == 0


@needs_engine
def test_trigger_out_in_an_on_pod_body_plans_as_a_timed_trigger():
    @on_pod
    def trig(bp):
        bp.trigger_out("SCOPE")
        sleep(1 * ms)
        bp.trigger_out("SCOPE", 5 * us)

    tl = trig.timeline(wiring=WIRING)
    assert [s.cmd for s in tl.steps] == ["trigger_out", "trigger_out"]
    assert all(s.level == "hard" for s in tl.steps)          # a step 1 ms from the last arms in between
    assert tl.raw["steps"][0]["trigger"] is True


@needs_engine
def test_run_option_names_the_wiring_lacks_do_not_block_the_offline_plan():
    @on_pod(mark_steps="SENSOR_SPI_MISO", trigger_out="TRIG", require="bounded")
    def strobe(bp):
        bp.gpio("A").high()
        sleep(1 * ms)
        bp.gpio("A").low()

    for w in (None, WIRING):
        if w is None:
            with pytest.raises(SequenceCompileError) as ei:
                strobe.timeline()                           # the body's own name is still checked
            assert "mark_steps" not in str(ei.value) and "trigger_out" not in str(ei.value)
        else:
            assert [s.level for s in strobe.timeline(wiring=w).steps] == ["hard", "hard"]
    named = Wiring.coerce({"version": 2, "supply": "3v3", "signals": [
        {"name": "A", "la": 3, "direction": "output"}, {"name": "SENSOR_SPI_MISO", "la": 9, "direction": "input"}]})
    assert len(strobe.timeline(wiring=named).steps) == 2


# -- hard timing (phase 4) -------------------------------------------------------------------

def test_hard_step_fields_and_the_fpga_timing_in_the_result():
    pod, bp = make()
    pod.step_extra = {
        "gpio.high": {"level": "hard", "resource": "fpga", "effect_us": 1000.03, "masked_ns": 0,
                      "late_ns": 30, "fpga_ts": 24000720},
        "gpio.low": {"level": "hard", "resource": "fpga", "effect_us": 2000.0, "masked_ns": 0, "late_ns": 0,
                     "fpga_ts": 48000720},
    }
    fpga = {"clk_hz": 24000000, "t0_ts": 720, "ppm": 39.2, "arm_ns": 9000, "status_ns": 15000, "slack_ns": 3000,
            "prep_ns": 2000, "check_ns": 500, "gap_ns": 8000}
    pod.result_extra = {"timing": {"bounded_steps": 0, "hard_steps": 2, "max_late_us": 0.03, "max_late_step": 0,
                                   "max_masked_ns": 0, "fpga": fpga}}
    r = blip(bp)
    a, b = r.steps
    assert a.level == "hard" and a.hard and not a.bounded and a.fpga_ts == 24000720 and b.fpga_ts == 48000720
    assert a.late_ns == 30 and a.masked == 0 and not a.ran_bounded and not a.guarantee_broken
    t = r.timing
    assert t.hard_steps == 2 and t.bounded_steps == 0 and t.fpga.clk_hz == 24000000 and t.fpga.t0_ts == 720
    assert t.fpga.ppm == pytest.approx(39.2) and t.fpga.arm_ns == 9000 and t.fpga.slack_ns == 3000
    assert t.fpga.gap_ns == 8000 and t.fpga.check_ns == 500 and t.fpga.prep_ns == 2000 and t.fpga.status_ns == 15000
    assert "hard" in r.timeline().splitlines()[2]


def test_a_run_whose_fpga_sync_failed_has_no_fpga_timing():
    r = SequenceResult.from_json({"timing": {"bounded_steps": 2, "hard_steps": 0, "fpga": None}})
    assert r.timing.fpga is None and r.timing.hard_steps == 0
    old = SequenceResult.from_json({"timing": {"bounded_steps": 2, "max_late_us": 0.4}})
    assert old.timing.hard_steps == 0 and old.timing.fpga is None


def broken_fault(**kw):
    return {"cat": "timing", "step": 0, "line": 3, "guarantee_broken": True,
            "message": "hard step 0 landed 120 ns off its plan (the FPGA timestamp); the guarantee is 84 ns", **kw}


def test_a_broken_hard_guarantee_fails_by_default():
    pod, bp = make()
    pod.inject = [broken_fault()]
    pod.status_override = "done"
    pod.step_extra = {"gpio.high": {"level": "hard", "late_ns": 120, "fpga_ts": 5, "guarantee_broken": True,
                                    "effect_us": 1000.1, "masked_ns": 0}}
    with pytest.raises(SequenceFaultError) as ei:
        blip(bp)
    f = ei.value.faults[0]
    assert f.cat == "timing" and f.guarantee_broken and f.owner == "bench" and f.action == "fail"
    assert f.level == "guarantee"


def test_a_broken_guarantee_fails_whatever_the_tolerance_and_a_plain_late_fault_still_warns():
    pod, bp = make()
    pod.status_override = "done"
    pod.inject = [broken_fault(), {"cat": "timing", "step": 1, "line": 4, "message": "step 1 ran 3 us late"}]
    seen = []
    with pytest.warns(BenchPodFaultWarning, match="ran 3 us late"):
        with pytest.raises(SequenceFaultError) as ei:
            blip(bp)
    seen = ei.value.faults
    assert [f.action for f in seen] == ["fail"] and seen[0].guarantee_broken
    pod.inject = [{"cat": "timing", "step": 1, "line": 4, "message": "step 1 ran 3 us late", "x": 1}]
    with pytest.warns(BenchPodFaultWarning) as w:
        r = blip(bp)
    assert r.faults[0].action == "warn" and not r.faults[0].guarantee_broken


def test_the_policy_can_still_relax_a_broken_guarantee():
    pod, bp = make()
    pod.status_override = "done"
    pod.inject = [broken_fault()]
    allow = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", faults={"timing": "warn"})
    with pytest.warns(BenchPodFaultWarning, match="timing"):
        r = allow(bp)
    assert r.faults[0].action == "warn" and r.faults[0].level == "function"
    some = on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", faults={"timing": F.timing(max_misses=1)})
    pod.inject = [broken_fault(), broken_fault(step=1)]
    with pytest.raises(SequenceFaultError):
        some(bp)


def test_a_hard_step_that_ran_bounded_says_so():
    d = {"i": 0, "line": 2, "cmd": "gpio", "level": "hard", "ran_bounded": True, "guarantee_broken": True,
         "late_ns": 5200, "effect_us": 1005.2, "masked_ns": 9000}
    from embeddedci.benchpod.sequences.result import SequenceStep
    s = SequenceStep.from_json(d)
    assert s.hard and s.ran_bounded and s.guarantee_broken and s.fpga_ts is None


def test_require_hard_is_sent_to_the_pod():
    assert run_options(require="hard") == {"require": "hard"}
    with pytest.raises(ValueError, match="hard"):
        run_options(require="fast")
    pod, bp = make()
    on_pod_source("def f(bp):\n    bp.gpio(1).high()\n", require="hard")(bp)
    assert run_req(pod)["require"] == "hard"


def test_a_saved_run_keeps_the_hard_fields(tmp_path):
    doc = {"status": "done", "steps": [
        {"i": 0, "line": 2, "cmd": "gpio", "sec": "body", "planned_us": 0, "level": "hard", "late_ns": 120,
         "fpga_ts": 720, "guarantee_broken": True, "effect_us": 0.12, "masked_ns": 0},
        {"i": 1, "line": 3, "cmd": "gpio", "sec": "body", "planned_us": 100, "level": "hard", "ran_bounded": True,
         "guarantee_broken": True, "late_ns": 3200, "effect_us": 103.2, "masked_ns": 9000}],
        "faults": [broken_fault()],
        "timing": {"bounded_steps": 0, "hard_steps": 2, "fpga": {"clk_hz": 24000000, "t0_ts": 720, "ppm": 39.2,
                                                                  "arm_ns": 9000, "gap_ns": 8000}}}
    r = SequenceResult.from_json(doc)
    path = r.save(tmp_path / "hard.seq.json.gz")
    back = SequenceResult.load(path)
    a, b = back.steps
    assert a.fpga_ts == 720 and a.guarantee_broken and a.hard and b.ran_bounded and b.fpga_ts is None
    assert back.faults[0].guarantee_broken
    assert back.timing.hard_steps == 2 and back.timing.fpga.t0_ts == 720 and back.timing.fpga.gap_ns == 8000
    assert back.timing.fpga.ppm == pytest.approx(39.2)
