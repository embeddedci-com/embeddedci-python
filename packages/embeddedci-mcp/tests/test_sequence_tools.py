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
