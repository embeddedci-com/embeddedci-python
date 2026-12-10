"""Timed sequences, phase 5a: control flow and waits. The result's occurrences (``iter``, ``anchor``,
``after_decision``, ``data``), deadline and polled/UART/CAN wait entries, ``steps_truncated``, the
``deadline`` fault, the feature gate (rev 35), the wiring map a run sends, the capture clock (ppm) and the
offline plan on the real compiler (those tests need wasmtime)."""

from __future__ import annotations

import importlib.util

import pytest

from embeddedci.benchpod import (BenchPod, SequenceBenchError, SequenceFaultError, SequenceResult, Wiring, fail, ms,
                                 on_pod, on_pod_source, s, prepare, sleep, us)
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.pod import deadline
from embeddedci.benchpod.sequences import (SequenceCompileError, SequenceLevelError, StepsTruncated, falling, line,
                                           rising, step)
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences import faults as F
from embeddedci.benchpod.sequences.core import flow_features
from embeddedci.benchpod.sequences.wire import SequenceWire, default_wiring, wiring_map
from seq_capture import RATE, T0, merge, report, words
from seq_fake import SeqPod

needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")

WIRING = {"version": 2, "la_mv": 3300, "uart_rx": 3, "uart_tx": 4, "uart_baud": 57600, "supply": "5v",
          "signals": [{"name": "WAKE", "la": 13, "direction": "output"},
                      {"name": "READY", "la": 6, "direction": "input"}]}


@pytest.fixture(autouse=True)
def _no_project_policy():
    seq_core.collect_results(None)
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    kw.setdefault("features_rev", 35)
    kw.setdefault("flow", True)
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="", wiring=WIRING)


def occ(i, k, planned, **kw):
    """One listed occurrence of a pulse step in a loop, as the pod writes it."""
    d = {"i": i, "line": 7, "cmd": "gpio", "sec": "body", "planned_us": planned, "issued_us": planned + 1,
         "end_us": planned + 12, "late_us": 1, "ok": True, "level": "hard", "resource": "fpga", "iter": [k]}
    d.update(kw)
    return d


# -- the language reaches the pod ----------------------------------------------------------------------------

@on_pod
def ramp(bp, n=3):
    with prepare():
        bp.gpio("WAKE").low()
    try:
        for i in range(n):
            bp.gpio("WAKE").pulse(5 * us)
            sleep(10 * ms)
        if bp.adc_read("ext") > 1.5:
            bp.dac_output("3v3", 1.0)
        elif bp.gpio("READY").read() == 0:
            fail("not ready")
        else:
            return 0
        with deadline(50 * ms, fault=True):
            while bp.gpio("READY").read() == 1:
                sleep(100 * us)
        bp.wait_for(bp.adc_read("ext") > 1.2, timeout=20 * ms, every=200 * us)
        return 1
    finally:
        bp.dac_output("3v3", 0)


def test_control_flow_is_sent_as_written_not_rejected_by_the_sdk():
    assert "for i in range(n):" in ramp.source and "with deadline(50 * ms, fault=True):" in ramp.source
    pod, bp = make()
    pod.canned_steps = [occ(4, 0, 0), occ(4, 1, 10000), occ(4, 2, 20000)]
    r = ramp(bp)
    assert r.verdict == "passed" and pod.compiles == 1
    assert "while bp.gpio" in pod.source


def test_deadline_is_importable_and_only_runs_on_the_pod():
    from embeddedci.benchpod import deadline as top

    assert top is deadline
    with pytest.raises(RuntimeError, match="only works inside an @on_pod function"):
        deadline(1 * ms)


def test_flow_features_names_what_needs_the_new_format():
    assert flow_features("def f(bp):\n    bp.gpio(1).high()\n    sleep(1 * ms)\n") == []
    assert flow_features(ramp.source) == ["for", "if", "with deadline", "while", "a polled bp.wait_for(condition)"]
    assert flow_features("def f(bp):\n    bp.uart.wait_for(b'x', timeout=1 * s)\n    bp.can.wait_for(1, timeout=1 * s)\n") \
        == ["bp.uart.wait_for", "bp.can.wait_for"]
    # the edge forms are phase 4's wait, not control flow
    assert flow_features("def f(bp):\n    bp.wait_for(rising('A'), timeout=1 * ms)\n"
                         "    bp.wait_for('A', edge='falling', timeout=1 * ms)\n") == []
    assert flow_features("def f(:") == []                              # the pod reports the syntax error


def test_a_pod_without_sequence_flow_is_refused_before_sending():
    pod, bp = make(features_rev=34)
    with pytest.raises(UnsupportedFeatureError, match="sequence_flow") as exc:
        ramp(bp)
    assert "for, if, with deadline, while" in str(exc.value) and "flash-self" in str(exc.value)
    assert pod.compiles == 0 and not [q for q in pod.requests if q.get("cmd") == "sequence"]


def test_a_pod_without_sequence_flow_still_runs_a_straight_program():
    pod, bp = make(features_rev=34)

    @on_pod
    def plain(bp):
        bp.gpio("WAKE").high()
    assert plain(bp).verdict == "passed"


# -- occurrences -------------------------------------------------------------------------------------------------

def test_a_loop_lists_every_occurrence_with_its_iteration_and_static_step():
    pod, bp = make()
    pod.canned_steps = [occ(4, k, k * 10000, **({"anchor_us": 7} if k == 2 else {})) for k in range(3)]
    r = ramp(bp)
    assert [s.static for s in r.steps] == [4, 4, 4] and [s.i for s in r.steps] == [4, 4, 4]
    assert [s.iter for s in r.steps] == [(0,), (1,), (2,)]
    assert [s.planned for s in r.steps] == [0.0, 0.01, 0.02]
    assert r.steps[2].anchor == pytest.approx(7e-6) and r.steps[0].anchor == 0.0
    assert r.occurrences(4) == r.steps and r.occurrences("gpio") == r.steps and r.occurrences(9) == []


def test_the_table_has_an_iter_column_and_notes_the_decision():
    pod, bp = make()
    pod.canned_steps = [occ(4, 0, 0), occ(4, 1, 10000, after_decision=True, level="bounded")]
    text = ramp(bp).timeline()
    head, rule, first, second = text.splitlines()[:4]
    assert "iter" in head and "note" in head
    assert first.split()[4] == "0" and second.split()[4] == "1"
    assert "after the decision" in second and "after the decision" not in first


def test_a_run_without_loops_keeps_its_old_table():
    pod, bp = make()

    @on_pod
    def plain(bp):
        bp.gpio("WAKE").high()
    head = plain(bp).timeline().splitlines()[0]
    assert "iter" not in head and "note" not in head


def test_reads_carry_their_data_per_occurrence():
    pod, bp = make()
    pod.canned_steps = [
        {"i": 3, "line": 9, "cmd": "power_status", "sec": "body", "planned_us": 0, "issued_us": 4, "end_us": 380,
         "late_us": 4, "ok": True, "data": {"internal": {"ok": True, "bus_mv": 4867, "current_ua": 66733}},
         "iter": [0], "level": "best_effort", "unsplit": True},
        {"i": 3, "line": 9, "cmd": "power_status", "sec": "body", "planned_us": 1000, "issued_us": 1004,
         "end_us": 1380, "late_us": 4, "ok": True, "data": {"internal": {"ok": True, "bus_mv": 4870}},
         "iter": [1], "level": "best_effort", "unsplit": True}]
    r = ramp(bp)
    assert [s.data["internal"]["bus_mv"] for s in r.steps] == [4867, 4870]


# -- the wait and deadline entries -----------------------------------------------------------------------------

DEADLINE = {"i": 6, "line": 11, "cmd": "deadline", "sec": "body", "ok": True, "waited_us": 5014, "expired": True}
POLLED = {"i": 10, "line": 11, "anchor_us": 3341, "cmd": "wait_for", "sec": "body", "ok": True, "waited_us": 974,
          "expired": False, "measured_us": 23607}
UART = {"i": 3, "line": 9, "cmd": "uart.wait_for", "sec": "body", "planned_us": 0, "la": 3, "edge": "uart",
        "timeout_us": 5000000, "issued_us": 4740, "end_us": 2351720, "ok": True, "measured_us": 2351719.03,
        "waited_us": 2346980.1, "edge_from_poll": True}
CAN = {"i": 5, "line": 12, "cmd": "can.wait_for", "sec": "body", "planned_us": 0, "edge": "can",
       "timeout_us": 50000, "issued_us": 100, "end_us": 3200, "ok": True, "measured_us": 3180.5, "waited_us": 3080.0}


def test_a_deadline_entry_says_whether_it_ran_out():
    s = SequenceResult.from_json({"steps": [DEADLINE, {**DEADLINE, "expired": False, "waited_us": 29}]}).steps
    assert s[0].is_deadline and s[0].expired is True and s[0].waited == pytest.approx(5.014e-3)
    assert s[1].expired is False and not s[0].is_wait
    text = SequenceResult.from_json({"steps": [DEADLINE, {**DEADLINE, "expired": False, "waited_us": 29}]}).timeline()
    assert "deadline ran out after 5.014 ms" in text and "left after 29 us, before the deadline" in text


def test_a_polled_wait_has_no_pin_and_its_measured_time():
    r = SequenceResult.from_json({"steps": [POLLED]})
    s = r.steps[0]
    assert s.is_wait and s.wait_kind == "poll" and s.la is None and s.edge == ""
    assert s.edge_time == pytest.approx(23.607e-3) and s.waited == pytest.approx(974e-6)
    assert s.anchor == pytest.approx(3341e-6) and s.expired is False
    assert r.waits == [s] and "condition met at 23.607 ms, waited 974 us" in r.timeline()


def test_a_uart_wait_entry():
    r = SequenceResult.from_json({"steps": [UART]})
    s = r.steps[0]
    assert s.is_wait and s.wait_kind == "uart" and s.la == 3 and s.edge == "uart"
    assert s.edge_time == pytest.approx(2.351719, abs=1e-6) and s.timeout == 5.0
    assert "UART bytes matched at 2351.719 ms, waited 2346.980 ms" in r.timeline()
    assert "pod's poll time" not in r.timeline()          # the UART time is when the pod saw the bytes


def test_a_can_wait_entry_has_no_pin():
    r = SequenceResult.from_json({"steps": [CAN]})
    s = r.steps[0]
    assert s.wait_kind == "can" and s.la is None and s.edge == "can"
    assert "CAN frame matched at 3.180 ms, waited 3.080 ms" in r.timeline()


def test_a_timed_out_uart_wait_names_the_pattern_kind_and_the_limit():
    d = {**UART, "ok": False, "measured_us": None}
    d.pop("measured_us")
    text = SequenceResult.from_json({"steps": [d]}).timeline()
    assert "no UART bytes within 5000.000 ms" in text


def test_an_edge_wait_keeps_its_phase_4_note():
    d = {"i": 2, "line": 5, "cmd": "wait_for", "sec": "body", "planned_us": 0, "la": 2, "edge": "rising",
         "timeout_us": 10000, "ok": True, "measured_us": 1500, "waited_us": 1500}
    s = SequenceResult.from_json({"steps": [d]}).steps[0]
    assert s.wait_kind == "edge" and "rising edge on LA2 at 1.500 ms" in SequenceResult.from_json({"steps": [d]}).timeline()


# -- results of loops ---------------------------------------------------------------------------------------------

TRUNC = {"dropped": 62, "per_step": [{"i": 4, "count": 190, "faults": 1, "late_min_ns": 120, "late_max_ns": 3200,
                                       "late_mean_ns": 410}]}


def test_steps_truncated_has_the_counts_per_step():
    r = SequenceResult.from_json({"steps": [occ(4, 0, 0)], "steps_truncated": TRUNC, "steps_cut": 2,
                                  "timing": {"late_decisions": 5, "late_decision_max_us": 795.948}})
    tr = r.steps_truncated
    assert isinstance(tr, StepsTruncated) and tr.dropped == 62 and r.steps_cut == 2
    st = tr.stats(4)
    assert st.count == 190 and st.faults == 1 and st.late_max == pytest.approx(3.2e-6)
    assert st.late_min == pytest.approx(120e-9) and st.late_mean == pytest.approx(410e-9) and tr.stats(5) is None
    assert r.timing.late_decisions == 5 and r.timing.late_decision_max == pytest.approx(795.948e-6)
    text = r.timeline()
    assert "62 step occurrences are not listed" in text and "step 4 line 7 gpio: ran 190 times, 1 with a fault" in text
    assert "2 more occurrences did not fit" in text and "5 decisions came late" in text


def test_a_run_without_truncation_says_nothing_about_it():
    r = SequenceResult.from_json({"steps": [occ(4, 0, 0)], "timing": {"bounded_steps": 1}})
    assert r.steps_truncated is None and r.steps_cut == 0 and r.timing.late_decisions == 0
    assert "not listed" not in r.timeline() and "came late" not in r.timeline()


def test_a_saved_run_keeps_occurrences_truncation_and_the_clock(tmp_path):
    pod, bp = make()
    pod.canned_steps = [occ(4, 0, 0), occ(4, 1, 10000, anchor_us=5, after_decision=True), DEADLINE, UART]
    pod.result_extra = {"steps_truncated": TRUNC, "steps_cut": 1,
                        "timing": {"late_decisions": 2, "late_decision_max_us": 9.5, "fpga": {"ppm": 39.4}}}
    r = ramp(bp)
    path = r.save(tmp_path / "flow.seq.json.gz")
    back = SequenceResult.load(path)
    assert [(s.i, s.iter, s.anchor, s.after_decision, s.expired) for s in back.steps] == \
        [(s.i, s.iter, s.anchor, s.after_decision, s.expired) for s in r.steps]
    assert back.steps[1].iter == (1,) and back.steps[2].is_deadline
    assert back.steps_truncated.dropped == 62 and back.steps_truncated.stats(4).late_max == pytest.approx(3.2e-6)
    assert back.steps_cut == 1 and back.timing.late_decisions == 2


# -- faults --------------------------------------------------------------------------------------------------------

def test_a_deadline_fault_is_a_dut_fault_that_fails_by_default():
    assert F.DEFAULTS["deadline"] == "fail" and "deadline" in F.CATEGORIES
    pod, bp = make()
    pod.canned_steps = [DEADLINE]
    pod.inject = [{"cat": "deadline", "step": 2, "line": 7, "message": "the deadline ran out"}]
    with pytest.raises(SequenceFaultError) as exc:
        ramp(bp)
    assert not isinstance(exc.value, SequenceBenchError)
    assert exc.value.faults[0].owner == "dut" and exc.value.result.verdict == "failed"


def test_a_deadline_without_fault_that_ran_out_is_not_a_failure():
    pod, bp = make()
    pod.canned_steps = [DEADLINE]                          # expired, and the pod reported no fault
    r = ramp(bp)
    assert r.verdict == "passed" and r.faults == [] and r.deadlines[0].expired is True


def test_a_polled_wait_that_timed_out_is_a_wait_timeout_fault():
    pod, bp = make()
    pod.canned_steps = [{**POLLED, "ok": False, "expired": True}]
    pod.inject = [{"cat": "wait_timeout", "step": 10, "line": 11, "message": "the wait timed out"}]
    with pytest.raises(SequenceFaultError) as exc:
        ramp(bp)
    assert exc.value.faults[0].cat == "wait_timeout" and exc.value.faults[0].owner == "dut"


def test_the_policy_can_relax_a_deadline_fault():
    pod, bp = make()
    pod.canned_steps = [DEADLINE]
    pod.inject = [{"cat": "deadline", "step": 2, "line": 7, "message": "the deadline ran out"}]
    pod.status_override = "done"

    @on_pod(faults={"deadline": "warn"})
    def f(bp):
        for i in range(2):
            bp.gpio("WAKE").high()
    with pytest.warns(F.BenchPodFaultWarning, match="deadline ran out"):
        r = f(bp)
    assert r.faults[0].action == "warn" and r.verdict == "passed"


# -- the wiring map ------------------------------------------------------------------------------------------------

def test_the_wiring_map_has_the_uart_baud():
    w = Wiring.coerce(WIRING)
    m = wiring_map(w)
    assert m["uart_rx"] == "LA3" and m["uart_baud"] == "57600" and m["WAKE"] == "LA13" and m["supply"] == "5v"
    assert "uart_baud" not in wiring_map(Wiring.coerce({"version": 2, "signals": []}))   # nothing set: left out


def test_a_run_sends_the_sdks_wiring_map_by_default():
    pod, bp = make()
    pod.canned_steps = [occ(4, 0, 0)]
    ramp(bp)
    sent = pod.wirings[-1]
    assert sent["uart_baud"] == "57600" and sent["uart_rx"] == "LA3" and sent["READY"] == "LA6"


def test_a_raw_sequence_wire_run_also_sends_it_and_an_empty_map_sends_none():
    pod, bp = make()
    pod.canned_steps = [occ(4, 0, 0)]
    wire = SequenceWire(bp)
    wire.compile("def f(bp):\n    for i in range(2):\n        bp.gpio(13).high()\n")
    wire.run({})
    assert pod.wirings[-1]["uart_baud"] == "57600"
    wire.run({}, wiring={})
    assert pod.wirings[-1] is None
    assert default_wiring(object()) == {}


# -- the capture's clock -------------------------------------------------------------------------------------------

def test_capture_times_are_on_the_sequence_clock():
    from embeddedci.benchpod.sequences import SequenceCapture

    cap = SequenceCapture.from_json({**report(1000), "ppm": 100.0})
    assert cap.clock_scale == pytest.approx(1.0001)
    # a sample 1.0001 ms after t0 on the FPGA clock is 1 ms after t0 on the sequence clock
    assert cap.la_time(T0 + 1000.1) == pytest.approx(1e-3, abs=1e-12)
    assert cap.la_index(1e-3) == pytest.approx(T0 + 1000.1)
    assert SequenceCapture.from_json(report(1000)).la_time(T0 + 1000) == pytest.approx(1e-3)


def test_the_run_sets_the_ppm_on_the_capture_and_saves_it(tmp_path):
    pod, bp = make()
    pod.canned_steps = [occ(4, 0, 0)]
    pod.result_extra = {"timing": {"fpga": {"ppm": 39.43}}}
    pod.capture_report = report(1000)
    pod.capture_words = words(1000, {})

    @on_pod(capture=True)
    def f(bp):
        for i in range(2):
            bp.gpio("WAKE").high()
    r = f(bp)
    assert r.capture.ppm == pytest.approx(39.43)
    assert SequenceResult.load(r.save(tmp_path / "c.seq.json.gz")).capture.ppm == pytest.approx(39.43)


def test_a_step_far_into_a_run_is_matched_with_the_ppm_correction(monkeypatch):
    """A pulse planned 50 ms in lands 50 us later in the samples at 1000 ppm: the plain window (25 us) would miss
    it, the corrected one finds it and reports the sequence-clock time."""
    pod, bp = make()
    pod.late_us = 0
    n = 120_000
    e = 0.05
    # the DUT-visible edge is at 50 ms of the FPGA clock = 50.05 ms of sequence-clock-looking samples
    pod.capture_words = words(n, {13: [(e * 1.001, 1)]})
    pod.capture_report = report(n)
    pod.result_extra = {"timing": {"fpga": {"ppm": 1000.0}}}
    pod.canned_steps = [{"i": 4, "line": 7, "cmd": "gpio", "sec": "body", "planned_us": 50000, "issued_us": 50000,
                         "end_us": 50040, "late_us": 0, "ok": True, "level": "hard", "resource": "fpga",
                         "effect_us": 50000.0, "iter": [0]}]
    monkeypatch.setattr(seq_core, "_plan_steps", lambda *a, **k: [
        {"i": 4, "line": 0, "builtin": "gpio.high", "section": "body", "planned_us": 50000, "effect_us": 50000.0,
         "request": {"cmd": "gpio", "la": 13, "mode": "output", "level": 1}}])

    @on_pod(capture=True)
    def f(bp):
        for i in range(1):
            bp.gpio("WAKE").high()
    r = f(bp)
    s = r.steps[0]
    assert s.measured == pytest.approx(0.05, abs=2e-6) and abs(s.error) < 2e-6
    # without the correction the same edge is 50 us late and out of the window
    r.capture.ppm = None
    assert r.capture.la_edges(13, "rising")[0][0] == pytest.approx(0.05005, abs=2e-6)


def test_every_occurrence_of_a_looped_step_is_measured(monkeypatch):
    pod, bp = make()
    n = 30_000
    pod.capture_words = words(n, {13: [(k * 0.01 + d, lv) for k in range(3) for d, lv in ((0.0, 1), (0.00005, 0))]})
    pod.capture_report = report(n)
    pod.canned_steps = [occ(4, k, k * 10000, effect_us=k * 10000.0) for k in range(3)]
    monkeypatch.setattr(seq_core, "_plan_steps", lambda *a, **k: [
        {"i": 4, "line": 0, "builtin": "gpio.pulse", "section": "body", "planned_us": 0, "effect_us": 0.0,
         "request": {"cmd": "la_step", "la": 13, "steps": 1, "delay_us": 50}}])

    @on_pod(capture=True)
    def f(bp):
        for i in range(3):
            bp.gpio("WAKE").pulse(50 * us)
            sleep(10 * ms)
    r = f(bp)
    assert [s.measured for s in r.steps] == pytest.approx([0.0, 0.01, 0.02], abs=2e-6)
    assert all(abs(s.error) < 2e-6 for s in r.steps)
    # `after=` can name one pass of the loop
    chk = r.responds_within("WAKE", rising, within=1 * ms, after=step(4, iter=2))
    assert chk.passed and chk.measured == pytest.approx(0.0, abs=2e-6)
    assert r.responds_within("WAKE", falling, within=1 * ms, after=line(7, iter=(1,))).passed
    with pytest.raises(ValueError, match="no step matches"):
        r.responds_within("WAKE", rising, within=1 * ms, after=step(4, iter=7))
    with pytest.raises(ValueError, match="iter is an iteration number"):
        step(4, iter="x")


# -- the sequence engine (the pod's own compiler) -----------------------------------------------------------------

@needs_engine
def test_check_compiles_the_whole_flow_language():
    info = ramp.check()
    assert info.steps > 10 and [p["name"] for p in info.params] == ["n"]


@needs_engine
def test_while_outside_a_deadline_is_a_compile_error_at_its_line():
    @on_pod
    def bad(bp):
        while bp.gpio("READY").read() == 0:
            sleep(1 * ms)
    with pytest.raises(SequenceCompileError, match="deadline") as exc:
        bad.check()
    assert exc.value.line > 0 and "test_sequences_flow.py" in exc.value.filename


@needs_engine
def test_the_timeline_lists_flow_loops_and_the_decision_notes():
    t = ramp.timeline(wiring=WIRING)
    text = str(t)
    assert [f.kind for f in t.flow if f.kind == "loop"] == ["loop", "loop"]
    assert t.flow[0].range == (0, 3, 1) and any(f.while_loop for f in t.flow)
    dl = [f for f in t.flow if f.kind == "deadline"]
    assert dl[0].timeout == pytest.approx(0.05) and dl[0].fault and not dl[0].wait_for
    assert dl[1].wait_for and dl[1].timeout == pytest.approx(0.02)
    assert "for loop over range(0, 3, 1) (3 passes)" in text and "deadline, 50.000 ms, expiry is a fault" in text
    assert "polled wait_for, 20.000 ms" in text and "in 1 loop" in text and "after the decision" in text
    assert any(s.after_decision for s in t.steps) and any(s.loops == 1 for s in t.steps)
    # lines are the file's, like every step's
    assert t.flow[0].line > ramp.line_offset


@needs_engine
def test_the_timeline_of_a_uart_and_can_wait_says_what_it_waits_for():
    @on_pod
    def waits(bp):
        with prepare():
            bp.can.start(500000)
        try:
            bp.uart.wait_for(b"APP_OK", timeout=2 * s)
            bp.gpio("WAKE").high()
            bp.can.wait_for(0x123, timeout=50 * ms, data=b"\x01")
        finally:
            bp.gpio("WAKE").input()
    text = str(waits.timeline(wiring=WIRING))
    assert "waits for the UART bytes b'APP_OK', up to 2000.000 ms" in text
    assert "waits for a CAN frame id 0x123 starting b'\\x01', up to 50.000 ms" in text
    t = waits.timeline(wiring=WIRING)
    wait = [x for x in t.steps if x.cmd == "can.wait_for"][0]
    assert wait.wait["la"] is None
    high = [x for x in t.steps if x.cmd == "gpio.high"][0]
    assert high.after_edge and high.planned == pytest.approx(60e-6)           # the reaction time after the UART match


@needs_engine
def test_require_bounded_refuses_a_step_right_after_a_decision():
    @on_pod(require="bounded")
    def tight(bp):
        for i in range(2):
            bp.gpio("WAKE").pulse(5 * us)
            sleep(10 * ms)
        if bp.adc_read("ext") > 1.0:
            bp.gpio("WAKE").high()
    with pytest.raises(SequenceLevelError):
        tight.timeline(wiring=WIRING)


@needs_engine
def test_on_pod_source_takes_the_flow_language_too():
    fn = on_pod_source("def f(bp, n=2):\n    for i in range(n):\n        bp.gpio(13).pulse(5 * us)\n        sleep(1 * ms)\n")
    assert fn.check().steps > 2 and fn.timeline().flow[0].range == (0, 2, 1)


def test_a_default_capture_around_a_uart_wait_records_the_consoles_pins():
    plan = [{"i": 3, "line": 9, "builtin": "uart.wait_for", "section": "body",
             "request": {"cmd": "sequence", "op": "uart_wait", "data": "QVBQX09L", "timeout_us": 5000000, "la": 3,
                         "tx": 4, "baud": 57600}},
            {"i": 4, "line": 10, "builtin": "gpio.high", "section": "body",
             "request": {"cmd": "gpio", "la": 13, "mode": "output", "level": 1}}]
    names = wiring_map(Wiring.coerce(WIRING))
    assert seq_core._driven_channels(plan, names, {}) == [3, 4, 13]
