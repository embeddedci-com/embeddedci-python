"""Timed sequences: ``print(...)`` / ``log(...)`` recorded with their time (feature ``sequence_print``, rev 46): the
result model, the feature gate, the saved run and ``simulate()``. Tests that compile or simulate need an engine built
from a firmware with ``sequence_print``; they skip on an older one."""

from __future__ import annotations

import importlib.util

import pytest

from embeddedci.benchpod import BenchPod, SequenceCompileError, SequencePrint, SequenceResult, Wiring, ms, on_pod_source
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences import faults as F
from embeddedci.benchpod.sequences import store
from embeddedci.benchpod.sequences.core import print_features
from seq_fake import SeqPod


def _engine_prints() -> bool:
    if importlib.util.find_spec("wasmtime") is None:
        return False
    from embeddedci.benchpod.sequences.engine import load_engine

    try:
        return bool(load_engine().compile('def s(bp):\n    print("x")\n').get("ok"))
    except Exception:
        return False


needs_print = pytest.mark.skipif(not _engine_prints(), reason="the bundled sequence engine is older than sequence_print (rev 46)")

SRC = '''
def shout(bp, n):
    print("helper", n)


def sweep(bp, n=3):
    with setup():
        print("start")
    for i in range(n):
        v = bp.adc_read("ext")
        print("pass", i, "ext", v, "V")
        shout(bp, i)
        sleep(1 * ms)
    log("done", b"\\x01", [1, 2.5])
'''


@pytest.fixture(autouse=True)
def _no_project_policy():
    seq_core.collect_results(None)
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    kw.setdefault("flow", True)
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def test_prints_are_found_in_the_source():
    assert print_features(SRC) == ["print (line 3)", "print (line 8)", "print (line 11)", "log (line 14)"]
    assert print_features("def f(bp):\n    pass\n") == []
    assert print_features("def f(bp:\n") == []


def test_the_result_reads_the_pods_prints():
    r = SequenceResult.from_json({"ok": True, "status": "done", "steps": [], "faults": [], "checks": [], "prints": [
        {"line": 5, "sec": "body", "t_us": 41, "text": "pass 0 ext 3.3 V"},
        {"line": 9, "sec": "task", "task": 1, "t_us": 1043.5, "text": "x"}], "prints_dropped": 6})
    assert [(p.line, p.sec, p.task, p.text) for p in r.prints] == [(5, "body", None, "pass 0 ext 3.3 V"), (9, "task", 1, "x")]
    assert r.prints[0].t == pytest.approx(41e-6) and r.prints_dropped == 6
    text = str(r)
    assert "prints:" in text and "line 5: pass 0 ext 3.3 V" in text and "6 more not kept" in text
    assert SequenceResult.from_json({"ok": True, "status": "done"}).prints == []


def test_a_saved_run_keeps_its_prints(tmp_path):
    r = SequenceResult(prints=[SequencePrint(line=3, t=0.001, text="hi")], prints_dropped=2)
    path = tmp_path / "run.json.gz"
    store.save_result(r, path)
    back = store.load_result(path)
    assert back.prints == r.prints and back.prints_dropped == 2


def test_a_print_on_a_pod_without_the_feature_is_refused_before_anything_is_sent():
    pod, bp = make(features_rev=45)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\\.1\\.0 or later") as info:
        on_pod_source("def s(bp):\n    print('x')\n")(bp)
    assert info.value.feature == "sequence_print" and "print (line 2)" in str(info.value)
    assert not [q for q in pod.requests if q.get("op") in ("compile", "run")]


def test_a_program_without_a_print_runs_on_an_older_pod_and_one_with_runs_on_a_new_pod():
    pod, bp = make(features_rev=45)
    assert on_pod_source("def s(bp):\n    bp.gpio(1).high()\n")(bp).verdict == "passed"
    pod, bp = make(features_rev=46)
    assert on_pod_source("def s(bp):\n    print('x')\n")(bp).verdict == "passed"


@needs_print
def test_a_sequence_with_print_and_log_compiles_and_simulates_with_times_and_helper_lines():
    fn = on_pod_source(SRC)
    fn.compile()
    r = fn.simulate(inputs={"ext": 3.3})
    texts = [p.text for p in r.prints]
    assert texts[0] == "start" and texts[1] == "pass 0 ext 3.3 V" and texts[2] == "helper 0"
    assert texts[-1] == "done b'\\x01' [1, 2.5]"
    assert [p.line for p in r.prints][:3] == [8, 11, 3]            # setup, the sequence, the helper's own line
    assert r.prints[0].sec == "setup" and r.prints[1].sec == "body"
    times = [p.t for p in r.prints if p.text.startswith("pass")]
    assert times == sorted(times) and times[1] - times[0] >= 1e-3 - 1e-9      # one sleep(1 ms) apart
    assert r.prints_dropped == 0


@needs_print
def test_a_run_keeps_64_lines_and_counts_the_rest():
    fn = on_pod_source("def s(bp):\n    for i in range(70):\n        print(i, i * 0.5)\n        sleep(1 * ms)\n")
    r = fn.simulate()
    assert len(r.prints) == 64 and r.prints_dropped == 6 and r.prints[3].text == "3 1.5"


@needs_print
def test_a_program_that_does_not_print_has_no_prints():
    r = on_pod_source("def s(bp):\n    bp.gpio(1).high()\n").simulate()
    assert r.prints == [] and "prints" not in r.raw


@needs_print
def test_the_pods_refusals_of_print_name_the_line():
    fn = on_pod_source("def s(bp):\n    with safe_state():\n        print('x')\n    bp.gpio(1).high()\n")
    with pytest.raises(SequenceCompileError) as info:
        fn.compile()
    assert info.value.line == 3
    fn = on_pod_source("def s(bp):\n    print(1, 2, 3, 4, 5)\n")
    with pytest.raises(SequenceCompileError, match="4"):
        fn.compile()


def test_a_result_built_with_positional_arguments_keeps_the_old_field_order():
    r = SequenceResult("done", 7, [], [], [], "def f(bp): pass", 3, "failed")
    assert (r.status, r.value, r.source, r.run_id, r.verdict) == ("done", 7, "def f(bp): pass", 3, "failed")
    assert r.prints == [] and r.prints_dropped == 0
