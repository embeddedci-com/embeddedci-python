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

from embeddedci.benchpod import BenchPod, Wiring  # noqa: E402
from embeddedci.benchpod.sequences import EngineUnavailableError  # noqa: E402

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
        raise EngineUnavailableError("this needs the offline engine: pip install 'embeddedci[offline]'.")

    monkeypatch.setattr(seq, "load_engine", missing)


def test_check_sequence_without_engine_or_pod_says_how_to_install(no_engine):
    with pytest.raises(ToolError, match=r"embeddedci\[offline\]"):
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
    assert b["chained"] is True and b["trigger"] is True and b["conflict_with"] == 0
    assert c["level"] == "best_effort" and c["effect_us"] is None
    assert r["timing"] == {"bounded_steps": 2, "max_late_us": 0.4, "max_late_step": 1, "max_masked_us": 12.1}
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
        ("gpio.high", "bounded", "fpga"), ("gpio.low", "bounded", "fpga"), ("power_status", "best_effort", "")]
    assert r["timeline"][0]["effect_us"] is not None and "level" in r["table"].splitlines()[0]
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=TIMED, args={}, require="bounded")
    assert "SequenceLevelError: line 6" in str(err.value) and "Fix:" in str(err.value)
    tight = "def tight(bp):\n    bp.gpio(3).high()\n    sleep(1 * us)\n    bp.gpio(4).low()\n"
    with pytest.raises(ToolError) as err:
        call("check_sequence", source=tight, args={})
    assert "SequenceScheduleError: line 4" in str(err.value) and "fpga" in str(err.value)
    ok = call("check_sequence", source=tight, args={}, allow_overlap=True)
    assert [s["conflict_with"] for s in ok["timeline"]] == [None, 0]
    chained = call("check_sequence", source="def c(bp):\n    bp.gpio(3).high()\n    bp.gpio(3).low()\n", args={})
    assert [s["chained"] for s in chained["timeline"]] == [False, True]
