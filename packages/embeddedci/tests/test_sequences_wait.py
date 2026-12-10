"""Timed sequences, phase 4 part 2: ``bp.wait_for`` and the ``start_on`` run option. The names
(``rising``, ``falling``, ``edge``), the run options, the result fields, the fault defaults,
BP0113, saved runs, and the offline plan on the real compiler."""

from __future__ import annotations

import importlib.util

import pytest

from embeddedci.benchpod import (BenchPod, SequenceBenchError, SequenceFaultError, Wiring, ms, on_pod, on_pod_source,
                                 rising, sleep, us)
from embeddedci.benchpod import falling as top_falling
from embeddedci.benchpod.errors import FirmwareError, UnsupportedFeatureError, error_catalog, firmware_error
from embeddedci.benchpod.pod import EdgeSpec, edge, falling
from embeddedci.benchpod.pod import rising as pod_rising
from embeddedci.benchpod.sequences import StartOn
from embeddedci.benchpod.sequences import faults as F
from embeddedci.benchpod.sequences.core import _driven_channels
from embeddedci.benchpod.sequences.result import SequenceResult
from embeddedci.benchpod.sequences.wire import run_options, start_on_option
from seq_fake import SeqPod

needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")


@pytest.fixture(autouse=True)
def _no_project_policy():
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    kw.setdefault("features_rev", 34)
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def run_req(pod):
    return [q for q in pod.requests if q.get("op") == "run"][-1]


WIRING = Wiring.coerce({"version": 2, "signals": [
    {"name": "REQ", "la": 1, "direction": "output"}, {"name": "ACK", "la": 2, "direction": "input"},
    {"name": "DATA", "la": 3, "direction": "output"}, {"name": "TRIG", "la": 6, "direction": "input"}]})


@on_pod
def handshake(bp):
    bp.gpio("REQ").high()
    bp.wait_for(rising("ACK"), timeout=10 * ms)
    bp.gpio("DATA").high()
    sleep(100 * us)
    bp.gpio("DATA").low()


# -- the names -------------------------------------------------------------------------------

def test_the_edge_names_are_strings_and_make_an_edge_with_a_pin():
    assert pod_rising is rising and falling is top_falling                 # one object, whichever way it is imported
    assert rising == "rising" and falling == "falling" and edge == "edge"   # checks take them as strings
    assert rising("ACK") == EdgeSpec("ACK", "rising") == ("ACK", "rising")
    assert falling(6) == EdgeSpec(6, "falling") and edge("LA7").edge == "edge"
    for bad in ("", None, 1.5, True):
        with pytest.raises(ValueError, match="takes a pin"):
            rising(bad)


# -- the run options -------------------------------------------------------------------------

def test_start_on_forms_become_the_pods_option():
    assert start_on_option(rising("TRIG")) == {"la": "TRIG", "edge": "rising"}
    assert start_on_option(falling(6)) == {"la": "LA6", "edge": "falling"}
    assert start_on_option(edge("LA6")) == {"la": "LA6", "edge": "edge"}
    assert start_on_option("TRIG") == {"la": "TRIG", "edge": "rising"}
    assert start_on_option(6) == {"la": "LA6", "edge": "rising"}
    assert start_on_option({"la": 6, "edge": "falling"}) == {"la": "LA6", "edge": "falling"}
    assert run_options(start_on=rising("TRIG"), start_timeout=2.5) == {
        "start_on": {"la": "TRIG", "edge": "rising"}, "start_timeout_ms": 2500}
    assert run_options() == {}


def test_bad_start_options_fail_where_they_are_written():
    with pytest.raises(ValueError, match="not the bare rising"):
        run_options(start_on=rising)
    with pytest.raises(ValueError, match="edge is 'rising'"):
        start_on_option({"la": 6, "edge": "high"})
    with pytest.raises(ValueError, match="an edge on a pin"):
        start_on_option(0.5)
    with pytest.raises(ValueError, match="set start_on too"):
        run_options(start_timeout=1.0)
    for bad in (0, -1, 601, "10", True):
        with pytest.raises(ValueError, match="start_timeout"):
            run_options(start_on=6, start_timeout=bad)
    with pytest.raises(ValueError, match="start_timeout"):
        @on_pod(start_on=rising("TRIG"), start_timeout=0)
        def f(bp):
            bp.gpio("REQ").high()


def test_start_on_reaches_the_pod_with_the_timeout_in_milliseconds():
    pod, bp = make()

    @on_pod(start_on=rising("TRIG"), start_timeout=2 * 1.0)
    def after_trigger(bp):
        bp.gpio("REQ").high()

    assert after_trigger.options == {"start_on": {"la": "TRIG", "edge": "rising"}, "start_timeout_ms": 2000}
    after_trigger(bp)
    req = run_req(pod)
    assert req["start_on"] == {"la": "TRIG", "edge": "rising"} and req["start_timeout_ms"] == 2000
    # on_pod_source and the recorder take the same options
    src = on_pod_source("def f(bp):\n    bp.gpio('REQ').high()\n", start_on=falling(7))
    src(bp)
    assert run_req(pod)["start_on"] == {"la": "LA7", "edge": "falling"} and "start_timeout_ms" not in run_req(pod)
    with bp.sequence(start_on=edge(8), start_timeout=0.5) as seq:
        bp.gpio(5).high()
    assert run_req(pod)["start_on"] == {"la": "LA8", "edge": "edge"} and run_req(pod)["start_timeout_ms"] == 500
    assert seq.result.ok


def test_start_on_and_wait_for_are_refused_before_sending_on_a_pod_without_the_feature():
    pod, bp = make(features_rev=33)

    @on_pod(start_on=rising(6))
    def f(bp):
        bp.gpio("REQ").high()

    with pytest.raises(UnsupportedFeatureError, match="start_on") as ei:
        f(bp)
    assert ei.value.feature == "sequence_wait" and pod.runs == 0
    with pytest.raises(UnsupportedFeatureError, match="wait_for") as ei:
        handshake(bp)
    assert ei.value.feature == "sequence_wait" and pod.runs == 0
    pod, bp = make(features_rev=34)
    handshake(bp)
    assert pod.runs == 1


# -- the result ------------------------------------------------------------------------------

WAIT_STEP = {"la": 2, "edge": "rising", "timeout_us": 10000, "planned_us": 0, "issued_us": 4, "end_us": 1210,
             "measured_us": 1203.5, "waited_us": 1199.5, "fpga_ts": 28884}


def test_a_wait_step_and_a_start_on_result_have_their_fields():
    pod, bp = make()
    pod.step_extra = {"wait_for": dict(WAIT_STEP, seen_late_us=2.5),
                      "gpio.high": {"after_edge": True}}
    pod.result_extra = {"t0_source": "start_on", "t0_edge_fpga_ts": 123456789012,
                        "start_on": {"la": 6, "edge": "rising", "timeout_us": 10_000_000, "seen": True,
                                     "waited_us": 3400, "seen_late_us": 12}}
    r = handshake(bp)
    w = r.waits
    assert len(w) == 1 and w[0].is_wait and w[0].edge_time is not None and w[0].level == "wait"
    s = w[0]
    assert (s.la, s.edge) == (2, "rising") and s.timeout == pytest.approx(0.01)
    assert s.edge_time == pytest.approx(1203.5e-6) and s.waited == pytest.approx(1199.5e-6)
    assert s.seen_late == pytest.approx(2.5e-6) and s.fpga_ts == 28884 and not s.edge_from_poll
    assert r.steps[0].is_wait is False and r.steps[0].after_edge is True
    assert r.t0_source == "start_on" and r.t0_edge_fpga_ts == 123456789012
    so = r.start_on
    assert isinstance(so, StartOn) and (so.la, so.edge, so.seen) == (6, "rising", True)
    assert so.timeout == pytest.approx(10.0) and so.waited == pytest.approx(3.4e-3)
    assert so.seen_late == pytest.approx(12e-6)
    text = r.timeline()
    assert text.splitlines()[0] == "t0: rising edge on LA6 after waiting 3.400 ms, seen 12 us late"
    assert "note" in text.splitlines()[1] and "rising edge on LA2 at 1.204 ms, waited 1.200 ms" in text
    assert "after the edge" in text


def test_a_run_without_start_on_has_a_timer_t0():
    pod, bp = make()
    r = handshake(bp)
    assert r.t0_source == "timer" and r.start_on is None and r.t0_edge_fpga_ts is None and r.waits[0].edge_time is None
    assert "note" not in r.timeline() and not r.timeline().startswith("t0:")


def test_an_edge_from_the_poll_and_a_timed_out_wait_are_said():
    r = SequenceResult.from_json({"steps": [
        {"i": 0, "line": 3, "cmd": "wait_for", "sec": "body", "la": 2, "edge": "edge", "timeout_us": 5000,
         "planned_us": 0, "issued_us": 3, "end_us": 1500, "ok": True, "measured_us": 1490.0, "waited_us": 1487.0,
         "edge_from_poll": True},
        {"i": 1, "line": 4, "cmd": "wait_for", "sec": "body", "la": 2, "edge": "falling", "timeout_us": 5000,
         "planned_us": 1500, "issued_us": 1503, "end_us": 6503, "ok": False}],
        "t0_source": "start_on", "start_on": {"la": 6, "edge": "falling", "timeout_us": 1000, "seen": False}})
    a, b = r.waits
    assert a.edge_from_poll and a.fpga_ts is None and a.edge_time == pytest.approx(1490e-6)
    assert not b.ok and b.edge_time is None
    text = r.timeline()
    assert "(pod's poll time)" in text and "no falling edge on LA2 within 5.000 ms" in text
    assert text.splitlines()[0] == "t0: falling edge on LA6: none within 1.000 ms"


def test_a_saved_run_keeps_the_wait_fields(tmp_path):
    pod, bp = make()
    pod.step_extra = {"wait_for": dict(WAIT_STEP)}
    pod.result_extra = {"t0_source": "start_on", "t0_edge_fpga_ts": 99,
                        "start_on": {"la": 6, "edge": "edge", "timeout_us": 2_000_000, "seen": True, "waited_us": 50}}
    r = handshake(bp)
    path = r.save(tmp_path / "w.seq.json.gz")
    back = SequenceResult.load(path)
    assert back.t0_source == "start_on" and back.t0_edge_fpga_ts == 99
    assert (back.start_on.la, back.start_on.edge, back.start_on.seen) == (6, "edge", True)
    assert back.start_on.waited == pytest.approx(50e-6)
    w = back.waits[0]
    assert w.edge_time == pytest.approx(1203.5e-6) and w.waited == pytest.approx(1199.5e-6) and w.la == 2
    assert back.timeline() == r.timeline()


# -- faults and the error code ---------------------------------------------------------------

def test_a_wait_timeout_is_a_dut_fault_that_fails_by_default():
    pod, bp = make()
    pod.inject = [{"cat": "wait_timeout", "step": 1, "line": 3, "message": "bp.wait_for: no rising edge on LA2 within 10000 us"}]
    with pytest.raises(SequenceFaultError) as ei:
        handshake(bp)
    assert not isinstance(ei.value, SequenceBenchError)
    f = ei.value.faults[0]
    assert f.cat == "wait_timeout" and f.owner == "dut" and f.action == "fail"
    assert ei.value.result.verdict == "failed"


def test_a_start_timeout_is_a_bench_fault_that_fails_by_default():
    pod, bp = make()
    pod.inject = [{"cat": "start_timeout", "message": "start_on: no rising edge on LA6 within 10000000 us"}]
    with pytest.raises(SequenceBenchError) as ei:
        handshake(bp)
    f = ei.value.faults[0]
    assert f.cat == "start_timeout" and f.owner == "bench" and f.action == "fail"
    assert ei.value.result.verdict == "error"


def test_the_policy_can_relax_a_wait_timeout():
    pod, bp = make()
    pod.inject = [{"cat": "wait_timeout", "step": 1, "line": 3, "message": "no edge"}]
    pod.status_override = "done"

    @on_pod(faults={"wait_timeout": "warn"})
    def lenient(bp):
        bp.wait_for(rising("ACK"), timeout=1 * ms)

    with pytest.warns(F.BenchPodFaultWarning, match="no edge"):
        r = lenient(bp)
    assert r.faults[0].action == "warn"


def test_bp0113_is_in_the_catalog_and_a_refused_start_on_is_a_bench_fault_that_says_why():
    entry = error_catalog()["codes"]["BP0113"]
    assert entry["name"] == "seq_wait_unavailable"
    assert set(entry["args"]) >= {"step", "line", "reason", "detail", "fix"}
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0113", values={
        "name": "seq_wait_unavailable", "step": -1, "line": 0, "reason": "capture",
        "detail": "start_on: a run's capture cannot run with start_on yet", "fix": "capture without start_on"})

    @on_pod(start_on=rising("TRIG"))
    def f(bp):
        bp.gpio("REQ").high()

    with pytest.raises(SequenceBenchError) as ei:
        f(bp)
    fault = ei.value.faults[0]
    assert fault.code == "BP0113" and fault.step is None and fault.line is None
    assert fault.message == ("start_on cannot wait for its edge (capture): start_on: a run's capture cannot run with "
                             "start_on yet; capture without start_on")


def test_a_refused_wait_step_names_its_step_and_line():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0113", values={
        "name": "seq_wait_unavailable", "step": 1, "line": 3, "reason": "pin",
        "detail": "the pod drives LA2", "fix": "make the pin an input"})
    with pytest.raises(SequenceBenchError) as ei:
        handshake(bp)
    fault = ei.value.faults[0]
    assert fault.code == "BP0113" and fault.step == 1 and fault.line == 3 and "cannot wait for its edge (pin)" in fault.message


def test_other_firmware_errors_stay_firmware_errors():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0105", values={})
    with pytest.raises(Exception) as ei:
        handshake(bp)
    assert "BP0105" in str(ei.value) or getattr(ei.value, "code", "") == "BP0105"


# -- captures include the edge's pin ---------------------------------------------------------

def test_the_default_capture_includes_the_wait_and_start_on_pins():
    plan = [{"request": {"cmd": "gpio", "la": 1}}, {"request": {"cmd": "sequence", "op": "wait_for", "la": 2}},
            {"request": {"cmd": "gpio", "la": 3}}]
    names = {"TRIG": "LA6", "ACK": "LA2"}
    assert _driven_channels(plan, names, {}) == [1, 2, 3]
    assert _driven_channels(plan, names, {"start_on": {"la": "TRIG", "edge": "rising"}}) == [1, 2, 3, 6]
    assert _driven_channels(plan, names, {"start_on": {"la": "LA9", "edge": "edge"}}) == [1, 2, 3, 9]
    assert _driven_channels(plan, names, {"start_on": {"la": 11, "edge": "edge"}}) == [1, 2, 3, 11]


# -- offline: the real compiler --------------------------------------------------------------

@needs_engine
def test_check_compiles_a_wait_and_every_edge_form():
    info = handshake.check()
    assert info.steps == 5

    @on_pod
    def forms(bp):
        bp.wait_for(falling("ACK"), timeout=1 * ms)
        bp.wait_for(edge(2), timeout=1 * ms)
        bp.wait_for("ACK", edge="rising", timeout=1 * ms)

    assert forms.check().steps == 3


@needs_engine
def test_the_timeline_shows_a_wait_and_the_reaction_time():
    tl = handshake.timeline(wiring=WIRING)
    wait = tl.steps[1]
    assert wait.cmd == "wait_for" and wait.level == "wait"
    assert wait.wait == {"la": 2, "edge": "rising", "timeout_us": 10000}
    assert wait.request["op"] == "wait_for"
    after = tl.steps[2]
    assert after.after_edge and after.planned == pytest.approx(60e-6, abs=1e-6)   # the reaction time
    assert tl.steps[3].planned == pytest.approx(160e-6, abs=1e-6)                 # 100 us later
    text = str(tl)
    assert "note" in text.splitlines()[0]
    assert "waits for a rising edge on LA2, up to 10.000 ms" in text and "after the edge" in text


@needs_engine
def test_a_long_wait_moves_the_first_step_to_2_06_ms():
    @on_pod
    def slow(bp):
        bp.wait_for(rising("ACK"), timeout=200 * ms)
        bp.gpio("DATA").high()
        sleep(1 * ms)
        bp.gpio("DATA").low()

    tl = slow.timeline(wiring=WIRING)
    assert tl.steps[1].after_edge and tl.steps[1].planned == pytest.approx(2.06e-3, abs=2e-6)
    assert tl.steps[2].planned == pytest.approx(3.06e-3, abs=2e-6)


@needs_engine
def test_a_step_far_from_the_edge_keeps_its_offset():
    @on_pod
    def late(bp):
        bp.wait_for(rising("ACK"), timeout=10 * ms)
        sleep(1 * ms)
        bp.gpio("DATA").high()

    tl = late.timeline(wiring=WIRING)
    assert not tl.steps[1].after_edge and tl.steps[1].planned == pytest.approx(1e-3, abs=1e-6)


@needs_engine
def test_start_on_is_planned_with_a_wiring_name_and_without_one():
    @on_pod(start_on=rising("TRIG"))
    def go(bp):
        bp.gpio("DATA").high()
        sleep(100 * us)
        bp.gpio("DATA").low()

    tl = go.timeline(wiring=WIRING)
    assert tl.steps[0].after_edge and tl.steps[0].planned >= 2.0e-3 - 1e-6      # the default 10 s timeout: 2.06 ms
    # a pin name the wiring lacks stands in for a free channel: the plan is the same
    @on_pod(start_on=rising("UNWIRED"), start_timeout=50 * ms)
    def quick(bp):
        bp.gpio("DATA").high()

    assert quick.timeline(wiring=WIRING).steps[0].planned == pytest.approx(60e-6, abs=1e-6)   # <= 100 ms: 60 us


@needs_engine
def test_a_wait_on_a_driven_pin_name_is_planned_like_any_pin():
    @on_pod
    def odd(bp):
        bp.wait_for(rising("NOPE"), timeout=1 * ms)

    # the engine resolves the name on the pod; offline the plan stays usable
    assert odd.check().steps == 1


def test_a_start_timeout_above_the_runs_timeout_is_refused_before_anything_is_sent():
    """The pod's timeout_s counts from the start of the wait, so start_on could never wait that long."""
    from embeddedci.benchpod.sequences import wire as W

    class Pod:
        def __init__(self):
            self.sent = []

        def command(self, req):
            self.sent.append(req)
            return {}

    pod = Pod()
    opts = W.run_options(start_on=6, start_timeout=30.0)
    with pytest.raises(ValueError, match="start_timeout.*timeout"):
        W.SequenceWire(pod).run({}, timeout_s=10.0, options=opts, wiring={})
    with pytest.raises(ValueError, match="start_timeout.*timeout"):
        W.SequenceWire(pod).run({}, options=W.run_options(start_on=6, start_timeout=120.0), wiring={})
    assert not pod.sent
