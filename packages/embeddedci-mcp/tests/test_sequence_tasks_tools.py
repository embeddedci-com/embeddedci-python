"""run_sequence and check_sequence for tasks (``with task(name=, join=)``, firmware features revision 37): the feature
gate, the result's ``tasks``, a step's ``task`` and ``collided_with``, the summary, the offline plan and the BP0114
refusal. A fake pod (the SDK suite's SeqPod) answers; nothing here touches hardware."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

SDK_TESTS = Path(__file__).resolve().parents[2] / "embeddedci" / "tests"
sys.path.insert(0, str(SDK_TESTS))
seq_fake = pytest.importorskip("seq_fake")

from embeddedci.benchpod import BenchPod, Wiring  # noqa: E402
from embeddedci.benchpod.errors import firmware_error  # noqa: E402
from embeddedci.benchpod.sequences import core as seq_core  # noqa: E402

import embeddedci_mcp.session as session_mod  # noqa: E402

from conftest import call  # noqa: E402

if not hasattr(__import__("embeddedci.benchpod", fromlist=["SequenceTask"]), "SequenceTask"):
    pytest.skip("needs an embeddedci SDK with tasks", allow_module_level=True)

TASK = '''def beat(bp):
    bp.gpio(6).high()
    with task(name="heartbeat", join=True):
        for i in range(3):
            bp.gpio(13).high()
            sleep(500 * us)
            bp.gpio(13).low()
            sleep(500 * us)
    sleep(1 * ms)
    bp.gpio(6).low()
'''

CLASH = '''def clash(bp):
    bp.gpio(13).high()
    with task(name="blink", join=True):
        bp.gpio(13).high()
        sleep(1 * ms)
    bp.gpio(13).low()
'''

CANNED = [
    {"i": 0, "line": 2, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 0, "issued_us": 3, "end_us": 40,
     "late_us": 3},
    {"i": 3, "line": 10, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 1000, "issued_us": 1013,
     "end_us": 1050, "late_us": 13, "collided_with": {"task": 1, "i": 5}},
    {"i": 5, "line": 5, "cmd": "gpio", "sec": "body", "task": 1, "ok": True, "planned_us": 1000, "issued_us": 1003,
     "end_us": 1040, "late_us": 3},
]
TASKS = [{"task": 1, "name": "heartbeat", "line": 3, "start_us": 12.5, "end_us": 3040, "end": "done"}]


@pytest.fixture(autouse=True)
def _no_collection():
    seq_core.collect_results(None)
    yield


def connect(monkeypatch, **kw):
    p = seq_fake.SeqPod(flow=True, **kw)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=p, lease=False, api_key="", api_base="",
                                                wiring=Wiring.preset()))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    return p


@pytest.fixture
def pod(monkeypatch):
    return connect(monkeypatch, features_rev=37)


def test_a_program_with_a_task_on_a_pod_without_the_feature_is_refused_before_anything_runs(monkeypatch):
    old = connect(monkeypatch, features_rev=36)
    with pytest.raises(ToolError, match="sequence_tasks"):
        call("run_sequence", source=TASK)
    assert old.runs == 0


def test_the_result_has_tasks_and_each_step_its_task(pod):
    pod.canned_steps, pod.result_extra = CANNED, {"tasks": TASKS}
    r = call("run_sequence", source=TASK)
    assert r["verdict"] == "passed"
    t, = r["tasks"]
    assert (t["task"], t["name"], t["line"], t["outcome"]) == (1, "heartbeat", 3, "done")
    assert t["start_us"] == 12.5 and t["end_us"] == 3040.0
    assert [s["task"] for s in r["steps"]] == [0, 0, 1]
    assert r["steps"][1]["collided_with"] == {"task": 1, "i": 5} and r["steps"][0]["collided_with"] is None
    assert any("waited for step 5 of task 1" in ln for ln in r["summary"].splitlines())
    assert "heartbeat" in r["table"]


def test_a_failed_task_is_in_the_summary_and_the_fault(pod):
    pod.canned_steps = CANNED
    pod.inject = [{"cat": "wait_timeout", "step": 5, "line": 5, "code": "", "message": "no edge"}]
    pod.result_extra = {"tasks": [{**TASKS[0], "end": "failed"}]}
    pod.status_override = "failed"
    r = call("run_sequence", source=TASK)
    assert r["verdict"] == "failed" and r["faults"][0]["task"] == 1
    assert r["tasks"][0]["outcome"] == "failed"
    assert any("task 1 'heartbeat' (line 3) failed" in ln for ln in r["summary"].splitlines())


def test_a_cancelled_task_is_in_the_summary(pod):
    pod.canned_steps = CANNED
    pod.result_extra = {"tasks": [{**TASKS[0], "end": "cancelled", "end_us": 2000}]}
    r = call("run_sequence", source=TASK)
    assert any("was cancelled at 2.00 ms" in ln for ln in r["summary"].splitlines())


def test_a_run_without_tasks_has_none(pod):
    r = call("run_sequence", source="def f(bp):\n    bp.gpio(13).high()\n    sleep(1 * ms)\n    bp.gpio(13).low()\n")
    assert r["tasks"] == [] and all(s["task"] == 0 and s["collided_with"] is None for s in r["steps"])


def test_the_pods_resource_refusal_is_a_tool_error(pod):
    pod.run_error = firmware_error("", cmd="sequence", code="BP0114", values={
        "step": 5, "line": 4, "col": 9, "task": "blink", "resource": "LA13", "other": 3, "other_task": "body",
        "other_line": 6, "fix": "move both steps into one task"})
    with pytest.raises(ToolError, match="SequenceResourceError: line 4"):
        call("run_sequence", source=CLASH)


def test_check_sequence_lists_tasks_and_possible_conflicts():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=TASK, args={})
    assert r["ok"]
    t, = r["tasks"]
    assert (t["task"], t["name"], t["join"], t["anchored"], t["start_us"]) == (1, "heartbeat", True, True, 0.0)
    assert {s["task"] for s in r["timeline"]} == {0, 1}
    assert r["conflicts_possible"] and set(r["conflicts_possible"][0]) == {"i", "task", "other", "other_task"}
    assert "heartbeat" in r["table"] and "may meet" in r["table"]


def test_check_sequence_refuses_two_cursors_on_one_pin():
    pytest.importorskip("wasmtime")
    with pytest.raises(ToolError, match="SequenceResourceError: line 4") as info:
        call("check_sequence", source=CLASH, args={})
    assert "LA13" in str(info.value)


def test_the_tool_texts_mention_tasks():
    from embeddedci_mcp import server

    text = server.run_sequence.__doc__ + server.check_sequence.__doc__
    assert "with task(" in text and "sequence_tasks" in text
    from embeddedci_mcp.guide import INSTRUCTIONS

    assert "with task(" in INSTRUCTIONS
