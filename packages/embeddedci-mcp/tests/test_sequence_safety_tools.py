"""run_sequence and check_sequence for the phase 4 to 5b SDK features (hard timing, control flow, waits, safety):
the run options reach the pod, and the new result sections come back in the tool output. A fake pod
(the SDK suite's SeqPod) answers; nothing here touches hardware."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

SDK_TESTS = Path(__file__).resolve().parents[2] / "embeddedci" / "tests"
sys.path.insert(0, str(SDK_TESTS))
seq_fake = pytest.importorskip("seq_fake")

from embeddedci.benchpod import BenchPod, Wiring  # noqa: E402
from embeddedci.benchpod.sequences import core as seq_core  # noqa: E402

import embeddedci_mcp.session as session_mod  # noqa: E402

from conftest import call  # noqa: E402

SAFE = '''def charge(bp):
    with prepare():
        bp.power_on("5v")
    with safe_state():
        bp.gpio(13).low()
        bp.power_off("5v")
    try:
        monitor(bp.gpio(6).read() == 0, every=100 * us, on_fail="safe_state", name="estop")
        bp.gpio(13).high(max_duration=50 * ms)
        sleep(40 * ms)
        bp.gpio(13).low()
    finally:
        bp.power_off("5v")
'''

LONG = SAFE.replace("sleep(40 * ms)", "sleep(3)").replace("max_duration=50 * ms", "max_duration=4")   # planned 3 s: polled

LOOP = '''def ramp(bp, n=3):
    try:
        for i in range(n):
            bp.gpio(13).pulse(5 * us, 1)
            sleep(10 * ms)
    finally:
        bp.gpio(13).low()
'''

RESULT_EXTRA = {
    "monitors": [{"m": 0, "name": "estop", "line": 8, "every_us": 100, "on_fail": "safe_state", "confirm": 1,
                  "start_us": 0, "end_us": 5213.5, "samples": 52, "violations": 1, "first_violation_us": 5180.4,
                  "first_value": [1], "min": [0], "max": [1], "max_gap_us": 104.2, "slipped": 3, "max_slip_us": 14.1,
                  "tripped": True, "reaction_us": 21.3}],
    "safe_state": {"reason": "monitor", "monitor": 0, "trigger_us": 5180.4, "first_effect_us": 5201.7,
                   "reaction_us": 21.3, "ok": True, "failed_steps": 0, "ignored": 1},
    "link": {"timeout_ms": 2000, "last_seen_us": 8120.0, "lost": None},
    "max_duration": [{"i": 5, "line": 9, "output": "LA13", "limit_us": 50000, "set_us": 1000.1,
                      "reset_us": 5230.2, "late_us": 13.0, "expired": False, "at_run_end": True, "reset_ok": True}],
    "timing": {"bounded_steps": 2, "hard_steps": 1, "misses": 3, "max_misses": 2, "load_pct": 72.5,
               "monitor_ns": 780000, "yields": 4, "late_decisions": 1, "late_decision_max_us": 9.5,
               "fpga": {"ppm": 39.2, "lead_min_ns": 2100, "lead_min_step": 2, "slack_ns": 900,
                        "broken": {"off_plan": 2, "flags": 0, "not_applied": 0, "failed": 0, "off_max_ns": 140}},
               "yield": {"tick": 3, "mon_sleep": 40, "served": 5, "busy": 2, "busy_kind": 15, "serve_max_ns": 330000}},
}


@pytest.fixture(autouse=True)
def _no_collection():
    seq_core.collect_results(None)
    yield


@pytest.fixture
def pod(monkeypatch):
    p = seq_fake.SeqPod(features_rev=36, flow=True)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=p, lease=False, api_key="", api_base="",
                                                wiring=Wiring.preset()))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    return p


def last_run(p):
    return [q for q in p.requests if q.get("op") == "run"][-1]


# -- the run options ------------------------------------------------------------------------------------

def test_the_safety_and_start_options_reach_the_pod(pod):
    call("run_sequence", steps="all", source=LONG, safe_state_on="any_fault", link_timeout_s=5, require="hard")
    run = last_run(pod)
    assert run.get("safe_state_on") == "any_fault" and run.get("link_timeout_ms") == 5000 and run.get("require") == "hard"
    call("run_sequence", steps="all", source=LONG, link_timeout_s=0)
    assert last_run(pod).get("link_timeout_ms") == 0
    call("run_sequence", steps="all", source=SAFE, start_on="READY", start_timeout_s=0.05)
    run = last_run(pod)
    assert run.get("start_on").get("edge") == "rising" and run.get("start_timeout_ms") == 50
    call("run_sequence", steps="all", source=SAFE, start_on={"la": 6, "edge": "falling"})
    assert last_run(pod).get("start_on") == {"la": "LA6", "edge": "falling"}


def test_explicit_heartbeat_polls_even_short_runs(pod):
    call("run_sequence", steps="all", source=SAFE, link_timeout_s=0.2)
    assert last_run(pod)["async"] and last_run(pod)["link_timeout_ms"] == 200


def test_one_second_run_forwards_explicit_heartbeat(pod):
    program = SAFE.replace("sleep(40 * ms)", "sleep(1)").replace("max_duration=50 * ms", "max_duration=2")
    call("run_sequence", source=program, link_timeout_s=0.2)
    req = last_run(pod)
    assert (req.get("async"), req.get("link_timeout_ms")) == (True, 200)


def test_without_the_options_none_are_sent(pod):
    call("run_sequence", steps="all", source=SAFE)
    run = last_run(pod)
    assert not {"safe_state_on", "link_timeout_ms", "start_on", "start_timeout_ms", "require"} & set(run)


def test_bad_option_values_are_tool_errors(pod):
    with pytest.raises(ToolError, match="start_timeout_s needs start_on"):
        call("run_sequence", steps="all", source=SAFE, start_timeout_s=1)
    with pytest.raises(ToolError, match="invalid argument"):
        call("run_sequence", steps="all", source=SAFE, link_timeout_s=0.1)       # 0.2 to 600 seconds, or 0
    with pytest.raises(ToolError):
        call("run_sequence", steps="all", source=SAFE, safe_state_on="never")
    with pytest.raises(ToolError, match="start_timeout_s needs start_on"):
        call("check_sequence", source=SAFE, start_timeout_s=1)


def test_safety_on_a_pod_without_the_feature_is_refused_before_anything_runs(monkeypatch):
    old = seq_fake.SeqPod(features_rev=35, flow=True)
    monkeypatch.setattr(session_mod, "BenchPod",
                        lambda c, **k: BenchPod(transport=old, lease=False, api_key="", api_base="",
                                                wiring=Wiring.preset()))
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    with pytest.raises(ToolError, match="4\\.1\\.0"):
        call("run_sequence", steps="all", source=SAFE)
    assert old.runs == 0


# -- the result sections ---------------------------------------------------------------------------------

def test_a_tripped_run_returns_monitors_safe_state_max_duration_and_a_summary(pod):
    pod.inject = [{"cat": "monitor", "step": 3, "line": 8, "monitor": 0, "message": "monitor 0: condition not met"}]
    pod.result_extra = RESULT_EXTRA
    r = call("run_sequence", steps="all", source=SAFE)
    assert r.get("verdict") == "failed"
    f = r["faults"][0]
    assert (f.get("category"), f.get("owner"), f.get("line"), f.get("monitor")) == ("monitor", "dut", 8, 0)
    mon = r["monitors"][0]
    assert (mon.get("name"), mon.get("line"), mon.get("every_us"), mon.get("on_fail"), mon.get("samples"), mon.get("violations")) == \
        ("estop", 8, 100.0, "safe_state", 52, 1)
    assert mon.get("first_violation_us") == 5180.4 and mon.get("first_value") == [1] and mon.get("slipped") == 3
    assert mon.get("max_gap_us") == 104.2 and mon.get("tripped") is True and mon.get("reaction_us") == 21.3
    ss = r["safe_state"]
    assert (ss.get("reason"), ss.get("monitor"), ss.get("ok"), ss.get("ignored")) == ("monitor", 0, True, 1)
    assert ss.get("trigger_us") == 5180.4 and ss.get("first_effect_us") == 5201.7 and ss.get("reaction_us") == 21.3
    md = r["max_duration"][0]
    assert (md.get("output"), md.get("limit_us"), md.get("at_run_end"), md.get("expired"), md.get("late_us")) == ("LA13", 50000.0, True, None, 13.0)
    assert "lost" not in r["link"] and r.get("link").get("timeout_s") == 2.0
    lines = r["summary"].splitlines()
    assert lines[0].startswith("FAILED (device)")
    assert "line 8: monitor" in lines[0]
    assert any("reason monitor 'estop' (line 8) at 5.18 ms" in ln and "reaction 21.3 us" in ln for ln in lines)
    assert "safe_state ran (monitor 0)" in r.get("table")


def test_the_timing_section_has_the_load_misses_fpga_and_yield_info(pod):
    pod.result_extra = RESULT_EXTRA
    r = call("run_sequence", steps="all", detail="debug", source=SAFE, faults={"timing": "warn", "monitor": "warn", "max_duration": "warn"})
    t = r["timing"]
    plain = call("run_sequence", steps="all", source=SAFE, faults={"timing": "warn", "monitor": "warn", "max_duration": "warn"})["timing"]
    assert "yield_info" not in plain and "lead_min_ns" not in plain.get("fpga", {}) and plain["fpga"]["ppm"] == 39.2
    assert (t.get("hard_steps"), t.get("misses"), t.get("max_misses"), t.get("load_pct"), t.get("monitor_us"), t.get("yields")) == \
        (1, 3, 2, 72.5, 780.0, 4)
    assert t.get("fpga").get("ppm") == 39.2 and t.get("fpga").get("lead_min_ns") == 2100 and t.get("fpga").get("lead_min_step") == 2
    assert t.get("fpga").get("broken") == {"off_plan": 2, "flags": 0, "not_applied": 0, "failed": 0, "off_max_ns": 140}
    assert t.get("yield_info").get("served") == 5 and t.get("yield_info").get("busy") == 2 and t.get("yield_info").get("busy_kind") == 15
    assert t.get("late_decisions") == 1 and t.get("late_decision_max_us") == 9.5
    health = " | ".join(t["health"])
    assert "hard guarantee broken: 2 step(s) off plan (worst 140 ns)" in health
    assert "3 timing miss(es), over max_misses=2" in health and "pod load 72 %" in health or "pod load 73 %" in health
    assert "1 decision(s) came late" in health and "2 command(s) waited" in health
    assert "hard guarantee broken" in r.get("summary")


def test_a_lost_link_and_a_failed_safe_state_step_are_in_the_summary(pod):
    pod.inject = [{"cat": "connection", "message": "no command within link_timeout_ms"},
                  {"cat": "safe_state", "step": 10, "line": 6, "message": "a safe_state step failed"}]
    pod.result_extra = {
        "link": {"timeout_ms": 2000, "last_seen_us": 8120.0, "lost": "timeout", "lost_us": 9014.2},
        "safe_state": {"reason": "link", "trigger_us": 9014.2, "first_effect_us": 9030.0, "reaction_us": 15.8,
                       "ok": False, "failed_steps": 1, "ignored": 0}}
    r = call("run_sequence", steps="all", source=SAFE)
    assert r.get("verdict") == "error"
    assert r.get("link").get("lost") == "timeout" and r.get("link").get("lost_at_us") == 9014.2
    assert r.get("safe_state").get("ok") is None and r.get("safe_state").get("failed_steps") == 1
    assert "link lost (timeout) at 9.01 ms" in r.get("summary")
    assert "1 safe_state step(s) FAILED" in r.get("summary")
    assert "fault safe_state (bench) at line 6" in r.get("summary")


def test_a_clean_run_has_empty_safety_sections_and_a_short_summary(pod):
    r = call("run_sequence", steps="all", source=SAFE)
    assert "monitors" not in r and "safe_state" not in r and "link" not in r and "max_duration" not in r
    assert r.get("summary").startswith("PASSED:")
    assert r.get("t0_source") == "timer" and r.get("start_on") is None and r.get("steps_truncated") is None


def test_loop_occurrences_waits_and_deadlines_come_back_with_their_fields(pod):
    def occ(k, planned, **kw):
        d = {"i": 4, "line": 4, "cmd": "gpio", "sec": "body", "planned_us": planned, "started_us": planned + 1,
             "end_us": planned + 12, "late_us": 1, "ok": True, "level": "hard", "resource": "fpga", "iter": [k]}
        d.update(kw)
        return d

    pod.canned_steps = [
        occ(0, 0), occ(1, 10000, after_decision=True, data={"value": 1.6}),
        {"i": 6, "line": 8, "cmd": "wait_for", "sec": "body", "la": 6, "edge": "rising", "ok": True,
         "planned_us": 0, "timeout_us": 10000, "measured_us": 1203.5, "waited_us": 1199.5},
        {"i": 7, "line": 9, "cmd": "uart.wait_for", "sec": "body", "la": 3, "edge": "uart", "ok": True,
         "timeout_us": 5000, "measured_us": 2000, "waited_us": 1900, "after_edge": True},
        {"i": 9, "line": 11, "cmd": "deadline", "sec": "body", "ok": True, "waited_us": 5014, "expired": True},
    ]
    pod.result_extra = {"steps_truncated": {"dropped": 62, "per_step": [
        {"i": 4, "count": 190, "faults": 1, "late_min_ns": 120, "late_max_ns": 3200, "late_mean_ns": 410}]}}
    r = call("run_sequence", steps="all", source=LOOP)
    s = r["steps"]
    assert [x.get("iter") for x in s[:2]] == [[0], [1]] and s[1].get("after_decision") is True and s[1].get("value") == {"value": 1.6}
    assert s[0].get("level") == "hard" and not s[0].get("wait")
    assert (s[2].get("wait"), s[2].get("event_time_us"), s[2].get("waited_us")) == ("edge", 1203.5, 1199.5)
    assert (s[3].get("wait"), s[3].get("after_edge")) == ("uart", True)
    assert s[4].get("expired") is True and s[4].get("waited_us") == 5014.0
    st = r["steps_truncated"]
    assert st.get("dropped") == 62 and st.get("per_step")[0].get("count") == 190 and st.get("per_step")[0].get("late_max_us") == 3.2
    assert "62 step occurrences are not listed" in r.get("table")


def test_start_on_result(pod):
    pod.result_extra = {"t0_source": "start_on",
                        "start_on": {"la": 6, "edge": "rising", "timeout_us": 2000000, "seen": True,
                                     "waited_us": 3400}}
    r = call("run_sequence", steps="all", source=SAFE, start_on=6, start_timeout_s=2)
    assert r.get("t0_source") == "start_on"
    assert r.get("start_on") == {"la": 6, "edge": "rising", "timeout_s": 2.0, "seen": True, "waited_us": 3400.0}


# -- checks inside a loop -------------------------------------------------------------------------------

def test_after_takes_an_iteration(pod):
    from embeddedci_mcp.server import _after

    ref = _after({"step": 4, "iter": 2})
    assert (ref.by, ref.ref, ref.iteration) == ("index", 4, (2,))
    ref = _after({"line": 12, "iter": [1, 0]})
    assert (ref.by, ref.ref, ref.iteration) == ("line", 12, (1, 0))
    assert _after({"step": 4}).iteration is None and _after(0.002) == 0.002
    for bad in ({"iter": 2}, {"step": 4, "line": 5}, {"x": 1}):
        with pytest.raises(ValueError, match="after is"):
            _after(bad)


# -- the offline plan -----------------------------------------------------------------------------------

def test_check_sequence_lists_monitors_flow_and_max_duration():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=SAFE, args={})
    assert r.get("ok")
    mon = r["monitors"][0]
    assert (mon.get("name"), mon.get("read"), mon.get("every_us"), mon.get("on_fail")) == ("estop", "gpio", 100.0, "safe_state")
    assert mon.get("load_pct") == 20.0 and mon.get("cost_us") == 20.0 and r.get("monitor_load_pct") == 20.0
    by_line = {s.get("line"): s for s in r.get("plan")}
    assert by_line[9].get("max_duration_us") == 50000.0
    assert {s.get("section") for s in r.get("plan")} >= {"prepare", "body", "safe_state", "finally"}
    assert any(s.get("section") == "safe_state" for s in r.get("plan"))
    assert "monitor" in r.get("table")


def test_check_sequence_lists_loops():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=LOOP, args={"n": 2})
    loop = [f for f in r.get("flow") if f.get("kind") == "loop"][0]
    assert loop.get("range") == [0, 2, 1] and not loop.get("while_loop")
    assert [s.get("loops") for s in r.get("plan") if s.get("command") == "gpio.pulse"] == [1]


def test_check_sequence_refuses_an_adc_monitor_under_500_us():
    pytest.importorskip("wasmtime")
    src = ("def f(bp):\n    monitor(bp.adc_read('ext') > 1.0, every=200 * us)\n    bp.gpio(13).high()\n"
           "    sleep(5 * ms)\n")
    with pytest.raises(ToolError, match="500 us|every"):
        call("check_sequence", source=src, args={})


def test_check_sequence_takes_start_on():
    pytest.importorskip("wasmtime")
    r = call("check_sequence", source=SAFE, args={}, start_on="READY", start_timeout_s=0.05)
    assert r.get("ok")
