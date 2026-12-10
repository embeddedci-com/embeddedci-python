"""run_sequence and check_sequence over a fake pod that speaks the ``sequence`` verb (the SDK suite's
SeqPod). Nothing here touches hardware."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import anyio
import pytest
from mcp.server.fastmcp.exceptions import ToolError

SDK_TESTS = Path(__file__).resolve().parents[2] / "embeddedci" / "tests"
sys.path.insert(0, str(SDK_TESTS))
seq_fake = pytest.importorskip("seq_fake")
seq_capture = pytest.importorskip("seq_capture")

from embeddedci.benchpod import BenchPod, Wiring  # noqa: E402
from embeddedci.benchpod.sequences import EngineUnavailableError  # noqa: E402
from embeddedci.benchpod.sequences import core as seq_core  # noqa: E402

import embeddedci_mcp.server as server_mod  # noqa: E402
import embeddedci_mcp.session as session_mod  # noqa: E402
from embeddedci_mcp.server import mcp  # noqa: E402
from embeddedci_mcp.session import SESSION  # noqa: E402

from conftest import call  # noqa: E402

PULSE = '''@on_pod
def pulse(bp, width=1 * ms):
    bp.gpio(3).high()
    sleep(width)
    bp.gpio(3).low()
'''


@pytest.fixture(autouse=True)
def _no_collection():
    """The SDK's pytest plugin turns an inconclusive run into a FAILED test; these tests read verdicts."""
    seq_core.collect_results(None)
    yield


@pytest.fixture
def seq_pod(monkeypatch):
    pod = seq_fake.SeqPod()
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=pod, lease=False, api_key="", api_base="",
                                                wiring=Wiring.preset()))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    return pod


def test_run_sequence_renders_the_result(seq_pod):
    r = call("run_sequence", source=PULSE, args={"width": 0.002})
    assert r["status"] == "done" and r["verdict"] == "passed" and r["value"] == 3.71
    assert [s["command"] for s in r["steps"]] == ["gpio.high", "gpio.low"]
    assert r["steps"][1]["planned_us"] == 2000.0 and r["steps"][0]["late_us"] == 3.0
    assert r["steps"][0]["line"] == 3 and r["worst_late_us"] == 3.0
    assert "gpio.low" in r["table"] and "planned" in r["table"]
    assert seq_pod.requests[-1]["args"] == {"width": 0.002}


def test_run_sequence_reports_faults_instead_of_raising(seq_pod):
    seq_pod.inject = [{"cat": "bus", "line": 4, "code": "BP0042", "message": "I2C NACK"}]
    r = call("run_sequence", source=PULSE)
    assert r["status"] == "failed" and r["verdict"] == "failed"
    assert r["faults"][0]["category"] == "bus" and r["faults"][0]["owner"] == "dut"
    assert r["faults"][0]["line"] == 4 and r["faults"][0]["code"] == "BP0042"
    warned = call("run_sequence", source=PULSE, faults={"bus": "warn"})
    assert warned["faults"][0]["action"] == "warn" and warned["warnings"]


def test_run_sequence_compile_error_names_line_column_and_fix(seq_pod):
    src = "def f(bp):\n    bp.gpio(3).high()\n    time.sleep(1)\n"
    with pytest.raises(ToolError) as err:
        call("run_sequence", source=src)
    text = str(err.value)
    assert "line 3" in text and "column" in text and "time.sleep" in text and "Fix:" in text


def test_run_sequence_syntax_error_and_bad_arguments(seq_pod):
    with pytest.raises(ToolError, match="line 2"):
        call("run_sequence", source="def f(bp):\n    x = (\n")
    with pytest.raises(ToolError, match="invalid argument"):
        call("run_sequence", source=PULSE, args={"nope": 1})
    with pytest.raises(ToolError, match="NotConnectedError"):
        SESSION.disconnect()
        call("run_sequence", source=PULSE)


def test_cancelling_a_long_run_aborts_it_on_the_pod(seq_pod):
    seq_pod.async_polls = 10_000

    async def main():
        with anyio.move_on_after(0.5):
            await mcp.call_tool("run_sequence", {"source": PULSE, "args": {"width": 5}, "timeout_s": 30})

    anyio.run(main)
    deadline = time.monotonic() + 5
    while not seq_pod.aborted and time.monotonic() < deadline:
        time.sleep(0.05)
    assert seq_pod.aborted


def test_check_sequence_offline_with_a_timeline():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=PULSE, args={"width": 0.002})
    assert r["ok"] and r["engine"] == "offline" and r["steps"] >= 2
    assert [s["command"] for s in r["timeline"]] == ["gpio.high", "gpio.low"]
    assert r["timeline"][1]["planned_us"] == 2000.0 and r["duration_us"] >= 2000.0
    plain = call("check_sequence", source=PULSE)
    assert plain["timeline"] is None and plain["params"][0]["name"] == "width"


def test_check_sequence_offline_compile_error():
    pytest.importorskip("wasmtime")
    with pytest.raises(ToolError) as err:
        call("check_sequence", source="def f(bp):\n    x = 1 +\n")
    assert "line 2" in str(err.value) and "Fix:" in str(err.value)


@pytest.fixture
def no_engine(monkeypatch):
    import embeddedci.benchpod.sequences as seq

    def missing(*a, **k):
        raise EngineUnavailableError("this needs the sequence engine: pip install 'embeddedci[sequences]'.")

    monkeypatch.setattr(seq, "load_engine", missing)


def test_check_sequence_without_engine_or_pod_says_how_to_install(no_engine):
    with pytest.raises(ToolError, match=r"embeddedci\[sequences\]"):
        call("check_sequence", source=PULSE)


def test_check_sequence_without_engine_falls_back_to_the_pod(no_engine, seq_pod):
    r = call("check_sequence", source=PULSE, args={"width": 0.002})
    assert r["ok"] and r["engine"] == "pod" and r["timeline"] is None
    assert "dry run" in r["note"] and "no planned timeline" in r["note"]
    assert seq_pod.requests[-1]["dry_run"] is True and seq_pod.runs == 0
    with pytest.raises(ToolError, match="line 3"):
        call("check_sequence", source="def f(bp):\n    bp.gpio(3).high()\n    time.sleep(1)\n")


# -- timing levels (phase 2) ------------------------------------------------------------------

TIMED = '''def edge(bp):
    bp.gpio(3).high()
    sleep(1 * ms)
    bp.gpio(3).low()
    sleep(100 * us)
    bp.power_status()
'''


def test_run_sequence_sends_the_timing_options_and_renders_the_level_fields(seq_pod):
    seq_pod.step_extra = {
        "gpio.high": {"level": "bounded", "resource": "fpga", "effect_us": 0.2, "masked_ns": 12100, "late_ns": 120},
        "gpio.low": {"level": "bounded", "resource": "fpga", "effect_us": 1000.4, "masked_ns": 11800, "late_ns": 400,
                     "chained": True, "conflict_with": 0, "trigger": True},
        "power_status": {"level": "best_effort"},
    }
    seq_pod.result_extra = {
        "timing": {"bounded_steps": 2, "max_late_us": 0.4, "max_late_step": 1, "max_masked_ns": 12100},
        "trigger_out": {"la": 9, "issued_us": -13, "effect_us": -0.4, "late_ns": 120, "ok": True, "with_step": 0},
        "mark_steps": {"la": 10}}
    r = call("run_sequence", source=TIMED, require="bounded", trigger_out=9, mark_steps="LA10", allow_overlap=True)
    run = [q for q in seq_pod.requests if q.get("op") == "run"][-1]
    assert run["require"] == "bounded" and run["trigger_out"] == "LA9" and run["mark_steps"] == "LA10"
    assert run["allow_overlap"] is True
    a, b, c = r["steps"]
    assert (a["level"], a["resource"], a["effect_us"], a["masked_us"], a["late_ns"]) == ("bounded", "fpga", 0.2, 12.1, 120)
    assert b["chained"] is True and b["trigger"] is True and b["overlapped_with"] == 0
    assert c["level"] == "best_effort" and c["effect_us"] is None
    assert {k: r["timing"][k] for k in ("bounded_steps", "max_late_us", "max_late_step", "max_masked_us")} == {
        "bounded_steps": 2, "max_late_us": 0.4, "max_late_step": 1, "max_masked_us": 12.1}
    assert r["timing"]["health"] == [] and r["timing"]["fpga"] is None
    assert r["trigger_out"]["la"] == 9 and r["trigger_out"]["effect_us"] == -0.4 and r["trigger_out"]["with_step"] == 0
    assert r["mark_steps"] == 10
    assert "level" in r["table"].splitlines()[0]


def test_run_sequence_without_options_sends_none_and_a_late_bounded_step_is_a_warning(seq_pod):
    seq_pod.inject = [{"cat": "timing", "step": 0, "line": 3, "message": "step 0 ran 3.2 us late; its bound is 2 us"}]
    seq_pod.status_override = "done"
    r = call("run_sequence", source=PULSE)
    run = [q for q in seq_pod.requests if q.get("op") == "run"][-1]
    assert not {"require", "trigger_out", "mark_steps", "allow_overlap"} & set(run)
    assert r["verdict"] == "passed" and r["faults"][0]["category"] == "timing" and r["faults"][0]["action"] == "warn"
    assert r["warnings"] and r["timing"] is None
    strict = call("run_sequence", source=PULSE, faults={"timing": "fail"})     # a failing verdict is a result here
    assert strict["verdict"] == "error" and strict["faults"][0]["action"] == "fail"


def test_run_sequence_schedule_conflict_and_level_refusals_are_tool_errors_at_the_line(seq_pod):
    from embeddedci.benchpod.errors import firmware_error

    seq_pod.run_error = firmware_error("", cmd="sequence", code="BP0110", values={
        "step": 2, "line": 4, "other": 0, "resource": "fpga", "detail": "step 2 comes 1 us after step 0"})
    with pytest.raises(ToolError) as err:
        call("run_sequence", source=TIMED)
    text = str(err.value)
    assert "SequenceScheduleError: line 4" in text and "collides with step 0 on fpga" in text
    assert "allow_overlap" in text
    seq_pod.run_error = firmware_error("", cmd="sequence", code="BP0111", values={
        "step": 4, "line": 6, "level": "best_effort", "required": "bounded", "detail": "power_status is not split"})
    with pytest.raises(ToolError) as err:
        call("run_sequence", source=TIMED, require="bounded")
    assert "SequenceLevelError: line 6" in str(err.value) and "would run best effort" in str(err.value)


def test_run_sequence_bad_timing_arguments(seq_pod):
    with pytest.raises(ToolError, match="require"):
        call("run_sequence", source=PULSE, require="soft")
    with pytest.raises(ToolError, match="trigger_out"):
        call("run_sequence", source=PULSE, trigger_out=15)


def test_the_timing_options_are_refused_by_a_pod_without_timing_levels(monkeypatch):
    old = seq_fake.SeqPod(features_rev=30)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=old, lease=False, api_key="", api_base="",
                                                wiring=Wiring.preset()))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert call("run_sequence", source=PULSE)["verdict"] == "passed"
    with pytest.raises(ToolError, match="sequence_timing|firmware"):
        call("run_sequence", source=PULSE, require="bounded")


def test_check_sequence_shows_levels_and_runs_the_schedule_check():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=TIMED, args={})
    assert [(s["command"], s["level"], s["resource"]) for s in r["timeline"]] == [
        ("gpio.high", "hard", "fpga"), ("gpio.low", "hard", "fpga"), ("power_status", "best_effort", "")]
    assert r["timeline"][0]["effect_us"] is not None and "level" in r["table"].splitlines()[0]
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=TIMED, args={}, require="bounded")
    assert "SequenceLevelError: line 6" in str(err.value) and "Fix:" in str(err.value)
    tight = "def tight(bp):\n    bp.gpio(3).high()\n    sleep(1 * us)\n    bp.gpio(4).low()\n"
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=tight, args={})
    assert "SequenceScheduleError: line 4" in str(err.value) and "fpga" in str(err.value)
    ok = call("check_sequence", source=tight, args={}, allow_overlap=True)
    assert [s["overlapped_with"] for s in ok["timeline"]] == [None, 0]
    chained = call("check_sequence", source="def c(bp):\n    bp.gpio(3).high()\n    bp.gpio(3).low()\n", args={})
    assert [s["chained"] for s in chained["timeline"]] == [False, True]


# -- measured runs (phase 3) ------------------------------------------------------------------

def _plan(*reqs):
    return [{"i": i, "line": 0, "builtin": r.get("builtin", r["cmd"]), "section": "body", "planned_us": 0,
             "effect_us": None, "request": {k: v for k, v in r.items() if k != "builtin"}}
            for i, r in enumerate(reqs)]


@pytest.fixture
def captured(seq_pod, monkeypatch):
    """A pod whose run returns a capture: WAKE (LA3) high at 0, low 1.003 ms after."""
    gp = lambda level: {"cmd": "gpio", "la": 3, "mode": "output", "level": level}  # noqa: E731
    monkeypatch.setattr(seq_core, "_plan_steps", lambda *a, **k: _plan(gp(1), gp(0)))
    n = 4000
    seq_pod.step_overrides[0] = {"level": "bounded", "effect_us": 0, "resource": "fpga"}
    seq_pod.step_overrides[1] = {"level": "bounded", "effect_us": 1000, "resource": "fpga"}
    seq_pod.capture_words = seq_capture.words(n, {3: [(0.0, 1), (0.001003, 0)]})
    seq_pod.capture_report = seq_capture.report(n)
    return seq_pod


def test_run_sequence_without_capture_has_no_measured_fields(seq_pod):
    r = call("run_sequence", source=PULSE)
    assert r["capture"] is None and r["capture_checks"] == [] and r["verdict_reason"] == ""
    assert r["steps"][0]["measured_us"] is None and r["steps"][0]["error_us"] is None


def test_run_sequence_capture_returns_measured_times(captured):
    r = call("run_sequence", source=PULSE, args={"width": 0.001}, capture=True)
    assert r["verdict"] == "passed"
    s0, s1 = r["steps"]
    assert abs(s0["measured_us"]) < 1.5 and abs(s1["measured_us"] - 1003.0) < 1.5
    assert 2.0 < s1["error_us"] < 5.0
    assert r["capture"]["la_rate_hz"] == 1_000_000 and r["capture"]["la_t0_sample"] == 100.0
    assert r["capture"]["error"] is None and r["capture"]["t0_uncertainty_ns"] == 100
    assert "measured" in r["table"]
    assert captured.capture_requests[-1]["la"] == ["LA3"]


def test_run_sequence_capture_object_is_passed_on(captured):
    call("run_sequence", source=PULSE, capture={"la": [3, 4], "pre": 0.0002, "post": 0.002, "rate": 6000000})
    assert captured.capture_requests[-1] == {"la": ["LA3", "LA4"], "rate_hz": 6000000, "pre_us": 200, "post_us": 2000}
    with pytest.raises(ToolError, match="invalid argument"):
        call("run_sequence", source=PULSE, capture={"nope": 1})


def test_run_sequence_checks_pass_and_fail(captured):
    ok = call("run_sequence", source=PULSE, capture=True, checks=[
        {"check": "assert_timing", "tol": 10e-6},
        {"check": "responds_within", "signal": 3, "edge": "falling", "within": 1.1e-3, "after": {"step": 0}},
        {"check": "stays_in", "signal": 3, "lo": 0, "hi": 1, "during": [0, 0.0005]}])
    assert ok["verdict"] == "passed"
    assert [c["check"] for c in ok["capture_checks"]] == ["assert_timing", "responds_within", "stays_in"]
    assert all(c["status"] == "passed" for c in ok["capture_checks"])
    assert 1.0e-3 < ok["capture_checks"][1]["measured"] < 1.01e-3

    bad = call("run_sequence", source=PULSE, capture=True, checks=[{"check": "assert_timing", "tol": 1e-6}])
    assert bad["verdict"] == "error"            # a timing fault is the bench's
    assert bad["capture_checks"][0]["status"] == "failed" and bad["capture_checks"][0]["measured"] > 1e-6
    assert {f["category"] for f in bad["faults"]} == {"timing"}
    bad = call("run_sequence", source=PULSE, capture=True, checks=[
        {"check": "responds_within", "signal": 3, "edge": "falling", "within": 0.5e-3, "after": {"step": 0}}])
    assert bad["verdict"] == "failed" and bad["capture_checks"][0]["message"]
    assert {f["category"] for f in bad["faults"]} == {"expect"}


def test_run_sequence_dut_check_failure_is_failed(captured):
    r = call("run_sequence", source=PULSE, capture=True,
             checks=[{"check": "cycle_time", "signal": 3, "period": 1e-3, "tol": 1e-4}])
    assert r["verdict"] in ("failed", "inconclusive")
    r = call("run_sequence", source=PULSE, capture=True,
             checks=[{"check": "responds_within", "signal": 3, "edge": "rising", "within": 1e-6,
                      "after": 0.002}])
    assert r["verdict"] == "failed" and r["capture_checks"][0]["status"] == "failed"


def test_run_sequence_check_without_data_is_inconclusive(captured):
    captured.capture_report = seq_capture.report(4000, error={"reason": "overflow", "message": "PSRAM overflow"})
    captured.capture_words = []
    r = call("run_sequence", source=PULSE, capture=True, checks=[{"check": "stays_in", "signal": 3, "lo": 0, "hi": 1}])
    assert r["verdict"] == "inconclusive" and r["verdict_reason"]
    assert r["capture_checks"][0]["status"] == "inconclusive"
    assert any(f["category"] == "capture" for f in r["faults"])


def test_run_sequence_checks_need_capture_and_valid_fields(captured):
    with pytest.raises(ToolError, match="checks need capture"):
        call("run_sequence", source=PULSE, checks=[{"check": "assert_timing"}])
    with pytest.raises(ToolError, match="needs signal, lo, hi"):
        call("run_sequence", source=PULSE, capture=True, checks=[{"check": "stays_in"}])
    with pytest.raises(ToolError, match="after is"):
        call("run_sequence", source=PULSE, capture=True,
             checks=[{"check": "responds_within", "signal": 3, "edge": "rising", "within": 1e-3, "after": {"x": 1}}])


def test_check_sequence_shows_the_capture_window():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=PULSE, args={"width": 0.002}, capture=True)
    w = r["capture_window"]
    assert w["la_rate_hz"] and w["la_samples"] > 0 and w["pre_us"] == 100 and w["truncated"] is False
    assert w["stop_us"] > 2000
    long = call("check_sequence", source=PULSE, args={"width": 0.5}, capture={"rate": 12000000})
    assert long["capture_window"]["truncated"] is True
    assert call("check_sequence", source=PULSE, args={"width": 0.002})["capture_window"] is None
