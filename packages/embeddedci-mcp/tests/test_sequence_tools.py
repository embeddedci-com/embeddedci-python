"""run_sequence and check_sequence over a fake pod that speaks the ``sequence`` verb (the SDK suite's
SeqPod). Nothing here touches hardware."""

from __future__ import annotations

import re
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
    r = call("run_sequence", steps="all", source=PULSE, args={"width": 0.002})
    assert r.get("status") == "done" and r.get("verdict") == "passed" and r.get("value") == 3.71
    assert [s.get("command") for s in r.get("steps")] == ["gpio.high", "gpio.low"]
    assert r.get("steps")[1].get("planned_us") == 2000.0 and r.get("steps")[0].get("late_us") == 3.0
    assert r.get("steps")[0].get("line") == 3 and r.get("worst_late_us") == 3.0
    assert "gpio.low" in r.get("table") and "planned" in r.get("table")
    assert seq_pod.requests[-1].get("args") == {"width": 0.002}


def test_run_sequence_reports_faults_instead_of_raising(seq_pod):
    seq_pod.inject = [{"cat": "bus", "line": 4, "code": "BP0042", "message": "I2C NACK"}]
    r = call("run_sequence", steps="all", source=PULSE)
    assert r.get("status") == "failed" and r.get("verdict") == "failed"
    assert r.get("faults")[0].get("category") == "bus" and r.get("faults")[0].get("owner") == "dut"
    assert r.get("faults")[0].get("line") == 4 and r.get("faults")[0].get("code") == "BP0042"
    warned = call("run_sequence", steps="all", source=PULSE, faults={"bus": "warn"})
    assert warned.get("faults")[0].get("action") == "warn" and warned.get("warnings")


def test_run_sequence_compile_error_names_line_column_and_fix(seq_pod):
    src = "def f(bp):\n    bp.gpio(3).high()\n    time.sleep(1)\n"
    with pytest.raises(ToolError) as err:
        call("run_sequence", steps="all", source=src)
    text = str(err.value)
    assert "line 3" in text and "column" in text and "time.sleep" in text and "Fix:" in text


def test_run_sequence_syntax_error_and_bad_arguments(seq_pod):
    with pytest.raises(ToolError, match="line 2"):
        call("run_sequence", steps="all", source="def f(bp):\n    x = (\n")
    with pytest.raises(ToolError, match="invalid argument"):
        call("run_sequence", steps="all", source=PULSE, args={"nope": 1})
    with pytest.raises(ToolError, match="NotConnectedError"):
        SESSION.disconnect()
        call("run_sequence", steps="all", source=PULSE)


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
    assert r.get("ok") and r.get("engine") == "offline" and r.get("steps") >= 2
    assert [s.get("command") for s in r.get("plan")] == ["gpio.high", "gpio.low"]
    assert r.get("plan")[1].get("planned_us") == 2000.0 and r.get("duration_us") >= 2000.0
    plain = call("check_sequence", source=PULSE)
    assert plain.get("plan") is not None and plain.get("params")[0].get("name") == "width"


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
    assert r.get("ok") and r.get("engine") == "pod" and r.get("plan") is None
    assert "dry run" in r.get("note") and "no planned timeline" in r.get("note")
    assert seq_pod.requests[-1].get("dry_run") is True and seq_pod.runs == 0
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
        "trigger_out": {"la": 9, "started_us": -13, "effect_us": -0.4, "late_ns": 120, "ok": True, "with_step": 0},
        "mark_steps": {"la": 10}}
    r = call("run_sequence", steps="all", source=TIMED, require="bounded", trigger_out=9, mark_steps="LA10", allow_overlap=True)
    run = [q for q in seq_pod.requests if q.get("op") == "run"][-1]
    assert run.get("require") == "bounded" and run.get("trigger_out") == "LA9" and run.get("mark_steps") == "LA10"
    assert run.get("allow_overlap") is True
    a, b, c = r.get("steps")
    assert (a.get("level"), a.get("resource"), a.get("effect_us"), a.get("masked_us"), a.get("late_ns")) == ("bounded", "fpga", 0.2, 12.1, 120)
    assert b.get("chained") is True and b.get("trigger") is True and b.get("overlapped_with") == 0
    assert c.get("level") == "best_effort" and c.get("effect_us") is None
    assert {k: r.get("timing")[k] for k in ("bounded_steps", "max_late_us", "max_late_step", "max_masked_us")} == {
        "bounded_steps": 2, "max_late_us": 0.4, "max_late_step": 1, "max_masked_us": 12.1}
    assert "health" not in r["timing"] and "fpga" not in r["timing"]
    assert r.get("trigger_out").get("la") == 9 and r.get("trigger_out").get("effect_us") == -0.4 and r.get("trigger_out").get("with_step") == 0
    assert r.get("mark_steps") == 10
    assert "level" in r.get("table").splitlines()[0]


def test_run_sequence_without_options_sends_none_and_a_late_bounded_step_is_a_warning(seq_pod):
    seq_pod.inject = [{"cat": "timing", "step": 0, "line": 3, "message": "step 0 ran 3.2 us late; its bound is 2 us"}]
    seq_pod.status_override = "done"
    r = call("run_sequence", steps="all", source=PULSE)
    run = [q for q in seq_pod.requests if q.get("op") == "run"][-1]
    assert not {"require", "trigger_out", "mark_steps", "allow_overlap"} & set(run)
    assert r.get("verdict") == "passed" and r.get("faults")[0].get("category") == "timing" and r.get("faults")[0].get("action") == "warn"
    assert r.get("warnings") and r.get("timing") is None
    strict = call("run_sequence", steps="all", source=PULSE, faults={"timing": "fail"})     # a failing verdict is a result here
    assert strict.get("verdict") == "error" and strict.get("faults")[0].get("action") == "fail"


def test_run_sequence_schedule_conflict_and_level_refusals_are_tool_errors_at_the_line(seq_pod):
    from embeddedci.benchpod.errors import firmware_error

    seq_pod.run_error = firmware_error("", cmd="sequence", code="BP0110", values={
        "step": 2, "line": 4, "other": 0, "resource": "fpga", "detail": "step 2 comes 1 us after step 0"})
    with pytest.raises(ToolError) as err:
        call("run_sequence", steps="all", source=TIMED)
    text = str(err.value)
    assert "BP0110 schedule conflict, line 4" in text and ("come too close" in text or "collides" in text)
    assert "allow_overlap" in text
    seq_pod.run_error = firmware_error("", cmd="sequence", code="BP0111", values={
        "step": 4, "line": 6, "level": "best_effort", "required": "bounded", "detail": "power_status is not split"})
    with pytest.raises(ToolError) as err:
        call("run_sequence", steps="all", source=TIMED, require="bounded")
    assert "BP0111 timing level not met, line 6" in str(err.value) and "would run best effort" in str(err.value)


def test_run_sequence_bad_timing_arguments(seq_pod):
    with pytest.raises(ToolError, match="require"):
        call("run_sequence", steps="all", source=PULSE, require="soft")
    with pytest.raises(ToolError, match="trigger_out"):
        call("run_sequence", steps="all", source=PULSE, trigger_out=15)


def test_the_timing_options_are_refused_by_a_pod_without_timing_levels(monkeypatch):
    old = seq_fake.SeqPod(features_rev=30)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=old, lease=False, api_key="", api_base="",
                                                wiring=Wiring.preset()))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert call("run_sequence", steps="all", source=PULSE).get("verdict") == "passed"
    with pytest.raises(ToolError, match="sequence_timing|firmware"):
        call("run_sequence", steps="all", source=PULSE, require="bounded")


def test_check_sequence_shows_levels_and_runs_the_schedule_check():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=TIMED, args={})
    assert [(s.get("command"), s.get("level"), s.get("resource")) for s in r.get("plan")] == [
        ("gpio.high", "hard", "fpga"), ("gpio.low", "hard", "fpga"), ("power_status", "best_effort", None)]
    assert r.get("plan")[0].get("effect_us") is not None and "level" in r.get("table").splitlines()[0]
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=TIMED, args={}, require="bounded")
    assert "BP0111 timing level not met, line 6" in str(err.value) and "Fix:" in str(err.value)
    tight = "def tight(bp):\n    bp.gpio(3).high()\n    sleep(1 * us)\n    bp.gpio(4).low()\n"
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=tight, args={})
    assert "BP0110" in str(err.value) and "line 4" in str(err.value) and "FPGA" in str(err.value).replace("fpga", "FPGA")
    ok = call("check_sequence", source=tight, args={}, allow_overlap=True)
    assert [s.get("overlapped_with") for s in ok.get("plan")] == [None, 0]
    chained = call("check_sequence", source="def c(bp):\n    bp.gpio(3).high()\n    bp.gpio(3).low()\n", args={})
    assert [s.get("chained") for s in chained.get("plan")] == [None, True]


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
    r = call("run_sequence", steps="all", source=PULSE)
    assert "capture" not in r and "capture_checks" not in r and "verdict_reason" not in r
    assert r.get("steps")[0].get("measured_us") is None and r.get("steps")[0].get("measured_offset_us") is None


def test_run_sequence_capture_returns_measured_times(captured):
    r = call("run_sequence", steps="all", source=PULSE, args={"width": 0.001}, capture=True)
    assert r.get("verdict") == "passed"
    s0, s1 = r["steps"]
    assert abs(s0["measured_us"]) < 1.5 and abs(s1["measured_us"] - 1003.0) < 1.5
    assert 2.0 < s1["measured_offset_us"] < 5.0
    assert r.get("capture").get("la_rate_hz") == 1_000_000 and r.get("capture").get("la_t0_sample") == 100.0
    assert r.get("capture").get("error") is None and r.get("capture").get("t0_uncertainty_ns") == 100
    assert "measured" in r.get("table")
    assert captured.capture_requests[-1].get("la") == ["LA3"]


def test_run_sequence_capture_object_is_passed_on(captured):
    call("run_sequence", steps="all", source=PULSE, capture={"la": [3, 4], "pre": 0.0002, "post": 0.002, "rate": 6000000})
    assert captured.capture_requests[-1] == {"la": ["LA3", "LA4"], "rate_hz": 6000000, "pre_us": 200, "post_us": 2000}
    with pytest.raises(ToolError, match="invalid argument"):
        call("run_sequence", steps="all", source=PULSE, capture={"nope": 1})


def test_run_sequence_checks_pass_and_fail(captured):
    ok = call("run_sequence", steps="all", source=PULSE, capture=True, capture_checks=[
        {"check": "assert_timing", "tol": 10e-6},
        {"check": "responds_within", "signal": 3, "edge": "falling", "within": 1.1e-3, "after": {"step": 0}},
        {"check": "stays_in", "signal": 3, "lo": 0, "hi": 1, "during": [0, 0.0005]}])
    assert ok.get("verdict") == "passed"
    assert [c.get("check") for c in ok.get("capture_checks")] == ["assert_timing", "responds_within", "stays_in"]
    assert all(c.get("status") == "passed" for c in ok.get("capture_checks"))
    assert 1.0e-3 < ok.get("capture_checks")[1].get("measured") < 1.01e-3

    bad = call("run_sequence", steps="all", source=PULSE, capture=True, capture_checks=[{"check": "assert_timing", "tol": 1e-6}])
    assert bad.get("verdict") == "error"            # a timing fault is the bench's
    assert bad.get("capture_checks")[0].get("status") == "failed" and bad.get("capture_checks")[0].get("measured") > 1e-6
    assert {f.get("category") for f in bad.get("faults")} == {"timing"}
    bad = call("run_sequence", steps="all", source=PULSE, capture=True, capture_checks=[
        {"check": "responds_within", "signal": 3, "edge": "falling", "within": 0.5e-3, "after": {"step": 0}}])
    assert bad.get("verdict") == "failed" and bad.get("capture_checks")[0].get("message")
    assert {f.get("category") for f in bad.get("faults")} == {"expect"}


def test_run_sequence_dut_check_failure_is_failed(captured):
    r = call("run_sequence", steps="all", source=PULSE, capture=True,
             capture_checks=[{"check": "cycle_time", "signal": 3, "period": 1e-3, "tol": 1e-4}])
    assert r.get("verdict") in ("failed", "inconclusive")
    r = call("run_sequence", steps="all", source=PULSE, capture=True,
             capture_checks=[{"check": "responds_within", "signal": 3, "edge": "rising", "within": 1e-6,
                      "after": 0.002}])
    assert r.get("verdict") == "failed" and r.get("capture_checks")[0].get("status") == "failed"


def test_run_sequence_check_without_data_is_inconclusive(captured):
    captured.capture_report = seq_capture.report(4000, error={"reason": "overflow", "message": "PSRAM overflow"})
    captured.capture_words = []
    r = call("run_sequence", steps="all", source=PULSE, capture=True, capture_checks=[{"check": "stays_in", "signal": 3, "lo": 0, "hi": 1}])
    assert r.get("verdict") == "inconclusive" and r.get("verdict_reason")
    assert r.get("capture_checks")[0].get("status") == "inconclusive"
    assert any(f.get("category") == "capture" for f in r.get("faults"))


def test_run_sequence_checks_need_capture_and_valid_fields(captured):
    with pytest.raises(ToolError, match="checks need capture"):
        call("run_sequence", steps="all", source=PULSE, capture_checks=[{"check": "assert_timing"}])
    with pytest.raises(ToolError, match="needs signal, lo, hi"):
        call("run_sequence", steps="all", source=PULSE, capture=True, capture_checks=[{"check": "stays_in"}])
    with pytest.raises(ToolError, match="after is"):
        call("run_sequence", steps="all", source=PULSE, capture=True,
             capture_checks=[{"check": "responds_within", "signal": 3, "edge": "rising", "within": 1e-3, "after": {"x": 1}}])


def test_check_sequence_shows_the_capture_window():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=PULSE, args={"width": 0.002}, capture=True)
    w = r["capture_window"]
    assert w.get("la_rate_hz") and w.get("la_samples") > 0 and w.get("pre_us") == 100 and w.get("truncated") is False
    assert w.get("stop_us") > 2000
    long = call("check_sequence", source=PULSE, args={"width": 0.5}, capture={"rate": 12000000})
    assert long.get("capture_window").get("truncated") is True
    assert call("check_sequence", source=PULSE, args={"width": 0.002}).get("capture_window") is None


def test_check_sequence_simulates_with_inputs_and_hides_the_json_unless_debug():
    plain = call("check_sequence", source=TIMED, args={})
    assert all("request" not in st for st in plain["plan"]) and not plain.get("prog_bytes")
    dbg = call("check_sequence", source=TIMED, args={}, detail="debug")
    assert any(st.get("request") for st in dbg["plan"]) and dbg.get("prog_bytes")
    sim = call("check_sequence", source=TIMED, args={}, simulate={"inputs": {}})
    assert sim["simulated"]["verdict"] == "passed" and "PASSED" in sim["simulated"]["summary"]
    with pytest.raises(ToolError, match="simulate takes inputs and replies"):
        call("check_sequence", source=TIMED, args={}, simulate={"nope": 1})
