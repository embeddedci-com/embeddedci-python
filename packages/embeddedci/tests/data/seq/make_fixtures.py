"""Rebuilds the saved sequence runs in this folder (``python tests/data/seq/make_fixtures.py``).

The pod's result is written out by hand (microseconds, as the pod sends it), read with
``SequenceResult.from_json`` and saved with ``save_result``: the files are what a test run keeps in
``seq/<n>-<name>.seq.json.gz``. No pod is needed. The files are checked in so the report tests do not
depend on the SDK's own naming; run this only to refresh them.
"""

from __future__ import annotations

import pathlib

from embeddedci.benchpod.sequences.result import SequenceResult
from embeddedci.benchpod.sequences.store import save_result

HERE = pathlib.Path(__file__).parent

SOURCE = '''@on_pod
def charge(bp, hold=40 * ms):
    with setup():
        bp.power_on("5v")
    with safe_state():
        bp.gpio("CHG_EN").low()
        bp.power_off("5v")
    try:
        monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state", name="estop")
        with task(name="heartbeat"):
            bp.gpio("HB").high()
            sleep(2 * ms)
            bp.gpio("HB").low()
        bp.gpio("CHG_EN").high(max_duration=50 * ms)
        sleep(hold)
        bp.gpio("CHG_EN").low()
        check(bp.gpio("DONE").read() == 1, "DONE is high after the charge")
    finally:
        bp.power_off("5v")
'''

FAILED = {
    "status": "failed", "run_id": 41,
    "steps": [
        {"i": 0, "line": 4, "cmd": "power_on", "sec": "setup", "ok": True, "planned_us": 0, "issued_us": 12, "end_us": 1850, "late_us": 12},
        {"i": 1, "line": 11, "cmd": "gpio", "sec": "body", "task": 1, "ok": True, "planned_us": 0, "issued_us": 2, "end_us": 41,
         "late_us": 2, "level": "hard", "resource": "fpga", "effect_us": 0.04, "late_ns": 40, "fpga_ts": 1},
        {"i": 2, "line": 14, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 0, "issued_us": 44, "end_us": 85,
         "late_us": 44, "level": "bounded", "resource": "fpga", "effect_us": 45.2, "late_ns": 43900, "masked_ns": 1200},
        {"i": 3, "line": 13, "cmd": "gpio", "sec": "body", "task": 1, "ok": True, "planned_us": 2000, "issued_us": 2001, "end_us": 2040,
         "late_us": 1, "level": "hard", "resource": "fpga", "late_ns": 60, "fpga_ts": 48001},
        {"i": 4, "line": 16, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 40044, "issued_us": 40047, "end_us": 40090,
         "late_us": 3, "level": "bounded", "resource": "fpga", "effect_us": 40049.1, "late_ns": 2900,
         "collided_with": {"task": 1, "i": 3}},
        {"i": 5, "line": 17, "cmd": "gpio.read", "sec": "body", "ok": True, "planned_us": 40044, "issued_us": 40100, "end_us": 40140,
         "late_us": 56, "level": "best_effort", "resource": "fpga"},
        {"i": 6, "line": 19, "cmd": "power_off", "sec": "finally", "ok": True, "planned_us": 0, "issued_us": 9, "end_us": 1700, "late_us": 9},
    ],
    "faults": [
        {"cat": "monitor", "message": "monitor estop: ESTOP read 1, expected 0", "step": 4, "line": 9, "monitor": 0},
        {"cat": "timing", "message": "step started 56 us after its plan (bound 50 us)", "step": 5, "line": 17},
    ],
    "checks": [{"line": 17, "ok": False, "message": "DONE is high after the charge"}],
    "timing": {"bounded_steps": 2, "hard_steps": 2, "fpga": {"clk_hz": 24000000, "t0_ts": 12000, "ppm": 3.2, "arm_ns": 5200, "status_ns": 3000, "slack_ns": 900000, "prep_ns": 4000, "check_ns": 800, "gap_ns": 20000, "lead_min_ns": 40000, "lead_min_step": 1},  "max_late_us": 56, "max_late_step": 5, "max_masked_ns": 1200,
               "misses": 1, "max_misses": 3, "load_pct": 4.5, "yields": 2},
    "tasks": [{"task": 1, "name": "heartbeat", "line": 10, "start_us": 0.0, "end_us": 2040.0, "end": "done"}],
    "monitors": [{"m": 0, "name": "estop", "line": 9, "every_us": 100, "on_fail": "safe_state", "confirm": 1,
                  "start_us": 0, "end_us": 40350.0, "samples": 405, "violations": 1, "first_violation_us": 40300.4,
                  "first_value": [1], "min": [0], "max": [1], "max_gap_us": 104.2, "slipped": 3, "max_slip_us": 14.1,
                  "tripped": True, "reaction_us": 21.3}],
    "safe_state": {"reason": "monitor", "monitor": 0, "trigger_us": 40300.4, "first_effect_us": 40321.7,
                   "reaction_us": 21.3, "ok": True, "failed_steps": 0, "ignored": 0},
    "max_duration": [{"i": 2, "line": 14, "output": "LA13", "limit_us": 50000, "set_us": 44.0, "reset_us": 40321.7,
                      "late_us": 0.0, "expired": False, "at_run_end": False, "reset_ok": True}],
    "link": {"timeout_ms": 2000, "last_seen_us": 40000.0, "lost": None, "lost_us": None},
}

PASSED = {
    "status": "done", "run_id": 42, "value": 1,
    "steps": [
        {"i": 0, "line": 3, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 0, "issued_us": 3, "end_us": 40, "late_us": 3,
         "level": "hard", "resource": "fpga", "late_ns": 50, "fpga_ts": 1},
        {"i": 1, "line": 4, "cmd": "gpio", "sec": "body", "ok": True, "planned_us": 1000, "issued_us": 1004, "end_us": 1040,
         "late_us": 4, "level": "hard", "resource": "fpga", "late_ns": 40, "fpga_ts": 24001},
        {"i": 2, "line": 5, "cmd": "wait_for", "sec": "body", "ok": True, "planned_us": 1000, "issued_us": 1005, "end_us": 3010,
         "la": 4, "edge": "rising", "timeout_us": 10000, "measured_us": 3002.5, "waited_us": 2000.5},
    ],
    "faults": [], "checks": [{"line": 8, "ok": True, "message": "READY high after the ack"}],
    "timing": {"bounded_steps": 0, "hard_steps": 2, "fpga": {"clk_hz": 24000000, "t0_ts": 12000, "ppm": 3.2, "arm_ns": 5200, "status_ns": 3000, "slack_ns": 900000, "prep_ns": 4000, "check_ns": 800, "gap_ns": 20000, "lead_min_ns": 40000, "lead_min_step": 1},  "max_late_us": 0.05, "max_late_step": 0},
}


def build(doc, name, source, filename, run_id=None):
    r = SequenceResult.from_json(doc)
    r.verdict = "passed" if doc["status"] == "done" else "failed"
    r.name, r.source, r.filename, r.line_offset = name, source, filename, 0
    r.args, r.firmware, r.attempt = ({"hold": 0.04} if name == "charge" else {}), "4.0.12", 1
    return r


def main():
    r = build(FAILED, "charge", SOURCE, "tests/test_charger.py")
    r.verdict = "failed"
    for f in r.faults:
        f.action, f.level = ("warn" if f.cat == "timing" else "fail"), "default"
    save_result(r, HERE / "charge-failed.seq.json.gz")
    ok = build(PASSED, "pulse_and_ack", "@on_pod\ndef pulse_and_ack(bp):\n    bp.gpio(\"WAKE\").high()\n    sleep(1 * ms)\n    bp.gpio(\"WAKE\").low()\n    bp.wait_for(rising(\"READY\"), timeout=10 * ms)\n    v = bp.gpio(\"READY\").read()\n    check(v == 1, \"READY high after the ack\")\n    return v\n",
               "tests/test_charger.py")
    save_result(ok, HERE / "pulse-passed.seq.json.gz")


if __name__ == "__main__":
    main()
