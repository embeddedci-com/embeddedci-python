"""The result model as users read it: print(r), the short repr, one time format, tasks by name."""

from __future__ import annotations

import pytest

from embeddedci.benchpod import SequenceResult
from embeddedci.benchpod.sequences.result import format_time

STEPS = [
    {"i": 0, "line": 5, "cmd": "gpio", "sec": "body", "planned_us": 0, "issued_us": 3, "end_us": 40, "late_us": 3,
     "level": "hard", "fpga_ts": 99, "masked_ns": 700},
    {"i": 2, "line": 7, "cmd": "gpio", "sec": "body", "planned_us": 1000, "issued_us": 1013, "late_us": 13, "ok": False,
     "level": "bounded", "task": 1},
]
TASKS = [{"task": 1, "name": "heartbeat", "line": 6, "start_us": 0, "end_us": 1050, "end": "done"}]


def test_format_time_picks_the_unit_and_keeps_three_digits():
    assert [format_time(t) for t in (0, 8e-7, 3.2e-6, 0.01, 1.25, 0.0009999, None)] == [
        "0 us", "800 ns", "3.2 us", "10 ms", "1.25 s", "1 ms", "-"]


def test_print_shows_what_ran_and_the_repr_is_short():
    r = SequenceResult.from_json({"steps": STEPS, "tasks": TASKS}, source="")
    r.name, r.verdict = "pulse", "failed"
    text = str(r)
    assert text.splitlines()[0] == "FAILED: pulse 2 steps, worst late 13 us (line 7)"
    assert "FAILED" in next(ln for ln in text.splitlines() if ln.lstrip().startswith("7"))
    assert repr(r) == "SequenceResult(verdict='failed', steps=2, faults=0, value=None)"
    assert repr(r.steps[0]) == "SequenceStep(line=5, call='gpio', level='hard', planned=0.0, late=3e-06, ok=True)"
    assert r.levels == {"hard": 1, "bounded": 1}


def test_step_diagnostics_hold_the_executor_numbers():
    r = SequenceResult.from_json({"steps": STEPS})
    assert r.steps[0].diagnostics == {"fpga_ticks": 99, "masked": pytest.approx(7e-7)}
    assert r.steps[1].diagnostics == {"task_no": 1}


def test_tasks_are_found_by_name_and_steps_name_their_task():
    r = SequenceResult.from_json({"steps": STEPS, "tasks": TASKS})
    assert r.tasks["heartbeat"] is r.tasks[0]
    assert [s.task for s in r.steps] == ["body", "heartbeat"]
    assert r.tasks["heartbeat"].steps == [r.steps[1]]
    with pytest.raises(KeyError, match="no task named 'nope'"):
        r.tasks["nope"]


def test_result_diagnostics_are_in_seconds_without_unit_suffixes():
    r = SequenceResult.from_json({"steps": STEPS, "timing": {"fpga": {"clk_hz": 24000000, "ppm": 1.5,
                                  "arm_ns": 2500, "slack_ns": 90000, "gap_ns": 4000},
                                  "yield": {"tick": 3, "serve_max_ns": 1200}}}, source="")
    d = r.diagnostics
    assert d["fpga"]["arm"] == pytest.approx(2.5e-6) and d["fpga"]["slack"] == pytest.approx(9e-5)
    assert d["fpga"]["clock_hz"] == 24000000 and "arm_ns" not in d["fpga"]
    assert d["yield"]["serve_max"] == pytest.approx(1.2e-6) and d["yield"]["ticks"] == 3


def test_a_read_steps_value_is_the_number_and_the_reply_keeps_the_dict():
    steps = [{"i": 0, "line": 3, "cmd": "adc_read", "sec": "body", "data": {"value": 1.6}},
             {"i": 1, "line": 4, "cmd": "power_status", "sec": "body", "data": {"on": True, "mv": 5000}},
             {"i": 2, "line": 5, "cmd": "gpio", "sec": "body"}]
    r = SequenceResult.from_json({"steps": steps})
    a, b, c = r.steps
    assert a.value == 1.6 and a.reply == {"value": 1.6}
    assert b.value == {"on": True, "mv": 5000} and b.reply == b.value      # several keys: the reply is the value
    assert c.value is None and c.reply is None


def test_the_saved_file_keeps_the_reply_under_data(tmp_path):
    import json

    from embeddedci.benchpod.sequences.store import dump_result
    steps = [{"i": 0, "line": 3, "cmd": "adc_read", "sec": "body", "data": {"value": 1.6}, "fpga_ts": 7}]
    r = SequenceResult.from_json({"steps": steps, "t0_edge_fpga_ts": 9})
    doc = json.loads(json.dumps(dump_result(r)))
    saved = doc["steps"][0]
    assert saved["data"] == {"value": 1.6} and saved["fpga_ts"] == 7 and "value" not in saved and "reply" not in saved
    assert "fpga_ticks" not in saved and doc["t0_edge_fpga_ts"] == 9
    path = tmp_path / "run.seq.json"
    r.save(path)
    back = SequenceResult.load(path)
    assert back.steps[0].value == 1.6 and back.steps[0].reply == {"value": 1.6}
    assert back.steps[0].fpga_ticks == 7 and back.t0_edge_fpga_ticks == 9
