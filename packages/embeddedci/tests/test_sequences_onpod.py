"""@on_pod against the fake pod: compile, cache, run, results, compile errors at the user's line."""

from __future__ import annotations

import traceback

import pytest

from embeddedci.benchpod import (BenchPod, SequenceCompileError, SequenceResult, SequenceSourceError, ms, on_pod,
                                 on_pod_source, sleep, us)
from embeddedci.benchpod.errors import ConnectionClosedError, UnsupportedFeatureError, firmware_error
from embeddedci.benchpod.sequences import core as seq_core
from seq_fake import NO_PROGRAM, SeqPod


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


@on_pod
def pulse(bp, width=1 * ms):
    bp.gpio("WAKE").high()
    sleep(width)
    bp.gpio("WAKE").low()


def test_source_and_position():
    assert pulse.source.startswith("@on_pod\ndef pulse(bp, width=1 * ms):")
    assert pulse.filename == __file__ and pulse.line_offset > 0
    first = pulse.source.splitlines()[0]
    with open(__file__) as fh:
        assert fh.read().splitlines()[pulse.line_offset] == first      # line_offset + 1 is its first line
    assert pulse.__name__ == "pulse"


def test_calling_it_runs_it():
    pod, bp = make()
    r = pulse(bp)
    assert isinstance(r, SequenceResult) and r.verdict == "passed" and r.status == "done" and r.ok
    assert r.value == 3.71 and r.source == pulse.source
    assert [s.cmd for s in r.steps] == ["gpio.high", "gpio.low"]
    assert r.steps[1].planned == pytest.approx(1e-3) and r.steps[1].late == pytest.approx(3e-6)
    # lines are file lines: the pod added line_offset
    assert r.steps[0].line == pulse.line_offset + 3
    sent = [q for q in pod.requests if q["cmd"] == "sequence"]
    assert [q["op"] for q in sent] == ["compile", "run"]
    assert sent[0]["line_offset"] == pulse.line_offset and sent[1]["async"] is False


def test_compiled_once_per_connection_and_recompiled_when_gone():
    pod, bp = make()
    pulse(bp)
    pulse(bp)
    assert pod.compiles == 1 and pod.runs == 2
    pod.source = None                           # the pod lost the program (restart, another compile)
    pulse(bp)
    assert pod.compiles == 2 and pod.runs == 3

    @on_pod
    def other(bp):
        bp.gpio("A").low()
    other(bp)
    pulse(bp)                                   # the pod holds `other` now: send ours again
    assert pod.compiles == 4


def test_arguments_bind_like_python_and_go_to_the_pod():
    pod, bp = make()
    pulse(bp, 2 * ms)
    pulse(bp, width=3 * ms)
    runs = [q for q in pod.requests if q.get("op") == "run"]
    assert [q["args"] for q in runs] == [{"width": 2e-3}, {"width": 3e-3}]
    with pytest.raises(TypeError, match="pulse"):
        pulse(bp, 1, 2)
    with pytest.raises(TypeError, match="argument 'width'"):
        pulse(bp, width=object())
    pulse(bp, width=b"\x01\x02")
    assert pod.requests[-1]["args"] == {"width": {"b64": "AQI="}}


def test_run_options():
    pod, bp = make()

    @on_pod(timeout=10 * 1.0, async_=None)
    def slow(bp):
        bp.gpio(1).low()

    slow(bp)
    run = [q for q in pod.requests if q.get("op") == "run"][-1]
    assert run["timeout_s"] == 10.0 and run["async"] is False       # LAN: sync up to 60 s
    with pytest.raises(ValueError, match="timeout"):
        @on_pod(timeout=700)
        def too_long(bp):
            pass

    @on_pod(timeout=90.0)
    def long(bp):
        bp.gpio(1).low()
    pod.async_polls = 1
    r = long(bp)
    assert [q.get("async") for q in pod.requests if q.get("op") == "run"][-1] is True
    assert r.verdict == "passed" and any(q.get("op") == "status" for q in pod.requests)


def test_bad_function_policy_fails_at_decoration():
    with pytest.raises(ValueError, match="unknown fault key"):
        @on_pod(faults={"nonsense": "fail"})
        def f(bp):
            pass


def test_compile_error_points_at_the_users_line():
    @on_pod
    def bad(bp):
        bp.gpio("WAKE").high()
        time.sleep(0.001)                       # noqa: F821

    pod, bp = make()
    with pytest.raises(SequenceCompileError) as ei:
        bad(bp)
    e = ei.value
    assert e.filename == __file__ and e.message.startswith("time.sleep runs on the PC")
    assert e.line == bad.line_offset + 4 and e.col > 0 and "sleep(" in e.fix
    assert f"{__file__}:{e.line}:" in str(e) and "fix:" in str(e)
    last = traceback.extract_tb(e.__traceback__)[-1]     # the frame the report ends on is the user's line
    assert last.filename == __file__ and last.lineno == e.line
    assert "time.sleep(0.001)" in (last.line or "")


def test_while_is_refused_with_the_phase_hint():
    @on_pod
    def loop(bp):
        while True:
            bp.gpio(1).low()

    _, bp = make()
    with pytest.raises(SequenceCompileError, match="not supported in sequences yet"):
        loop(bp)


def test_pod_without_the_verb():
    pod, bp = make()
    pod.command_orig = pod.command

    def refuse(req):
        if req["cmd"] == "sequence":
            raise firmware_error("", cmd="sequence", code="BP0002", values={"cmd": "sequence"})
        return pod.command_orig(req)
    pod.command = refuse
    with pytest.raises(UnsupportedFeatureError, match="no sequence command"):
        pulse(bp)


def test_connection_lost_is_a_connection_fault():
    pod, bp = make()
    pod.lose_link_on_run = True
    from embeddedci.benchpod import SequenceBenchError
    with pytest.raises(SequenceBenchError) as ei:
        pulse(bp)
    r = ei.value.result
    assert r.status == "failed" and r.verdict == "error"
    assert [f.cat for f in r.faults] == ["connection"] and "finally" in r.faults[0].message


def test_refused_program_is_a_step_error():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0099",
                                   values={"step": 1, "line": pulse.line_offset + 5})
    from embeddedci.benchpod import SequenceBenchError
    with pytest.raises(SequenceBenchError) as ei:
        pulse(bp)
    f = ei.value.faults[0]
    assert f.cat == "step_error" and f.step == 1 and f.code == "BP0099" and ei.value.result.status == "refused"
    last = traceback.extract_tb(ei.value.__traceback__)[-1]
    assert last.filename == __file__ and last.lineno == pulse.line_offset + 5


def test_other_refusals_raise_as_they_are():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0002", values={})
    with pytest.raises(Exception) as ei:
        pulse(bp)
    assert type(ei.value).__name__ in ("UnsupportedFeatureError", "FirmwareError")


def test_on_pod_source_for_text():
    fn = on_pod_source('''
        def blink(bp, n=2):
            bp.gpio(3).high()
    ''', filename="gen.py", line_offset=10)
    pod, bp = make()
    r = fn(bp, n=3)
    assert r.steps[0].cmd == "gpio.high" and fn.line_offset == 10 and fn.filename == "gen.py"
    assert pod.requests[-1]["args"] == {"n": 3}
    with pytest.raises(SequenceSourceError):
        on_pod_source("x = 1")


def test_function_without_source():
    ns: dict = {}
    exec("def f(bp):\n    pass\n", ns)
    with pytest.raises(SequenceSourceError, match="on_pod_source"):
        on_pod(ns["f"])


def test_result_timeline_and_assert_timing():
    pod, bp = make(late_us=250)
    r = pulse(bp)
    text = r.timeline()
    assert "planned" in text and "gpio.low" in text and "250 us" in text
    with pytest.raises(AssertionError, match="2 of 2 steps started more than 100 us late"):
        r.assert_timing(tol=100 * us)
    r.assert_timing(tol=300 * us)
    pod2, bp2 = make(late_us=3)
    pulse(bp2).assert_timing(tol=10 * us)


def test_connection_closed_error_type():
    assert issubclass(ConnectionClosedError, Exception) and seq_core.NO_PROGRAM == "seq_no_program" and NO_PROGRAM
