"""Timed sequences: a sequence that calls other functions of its file (``pulse(bp, "A")``, ``v = settle(bp)``).
The SDK sends the functions it calls before it in one source, keeps every function on its own file line, gates the
call on the pod's ``sequence_calls`` feature (rev 45) and inlines the calls the way the pod does for ``simulate()``.

The tests that compile or plan a program with calls need an engine (the bundled WASM) built from a firmware with
``sequence_calls``; they skip on an older one."""

from __future__ import annotations

import importlib.util
import os
import sys
import traceback

import pytest

from embeddedci.benchpod import (BenchPod, SequenceCompileError, SequenceFaultError, SequenceLevelError, SequenceSourceError, Wiring, ms,
                                 on_pod, on_pod_source, sleep, us)
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.pod import check
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences import faults as F
from seq_fake import SeqPod

HAS_WASMTIME = importlib.util.find_spec("wasmtime") is not None


def _engine_takes_calls() -> bool:
    if not HAS_WASMTIME:
        return False
    from embeddedci.benchpod.sequences.engine import load_engine

    probe = "def h(bp):\n    bp.gpio(1).high()\n\ndef s(bp):\n    h(bp)\n"
    try:
        return bool(load_engine().compile(probe).get("ok"))
    except Exception:
        return False


needs_calls = pytest.mark.skipif(not _engine_takes_calls(),
                                 reason="the bundled sequence engine is older than firmware sequence_calls (rev 45)")

WIRING = Wiring.coerce({"version": 2, "la_mv": 3300, "supply": "3v3", "signals": [
    {"name": "STROBE", "la": 3, "direction": "output"},
    {"name": "RESET", "la": 4, "direction": "output"}]})


@pytest.fixture(autouse=True)
def _no_project_policy():
    seq_core.collect_results(None)
    saved = list(F._project)
    F._project.clear()
    yield
    F._project[:] = saved


def make(**kw):
    kw.setdefault("features_rev", 45)
    kw.setdefault("flow", True)
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def load(tmp_path, text, name="seqmod"):
    """Import ``text`` as a module from a file (``@on_pod`` reads its function's source from the file)."""
    path = tmp_path / f"{name}.py"
    path.write_text(text)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    return mod, path


HEAD = "from embeddedci.benchpod import on_pod\nfrom embeddedci.benchpod.pod import check, sleep, ms, us\n\n\n"

# -- helpers of this file, called from the sequences below -------------------------------------------------------


def pulse(bp, pin, width=100 * us):
    bp.gpio(pin).high()
    sleep(width)
    bp.gpio(pin).low()


def settle(bp, src="ext"):
    v = bp.adc_read(src)
    return v * 2


def level(bp, n):
    bp.gpio("STROBE").high()
    if n > 1:
        bp.gpio("RESET").high()
    sleep(100 * us)
    bp.gpio("STROBE").low()


@on_pod
def boot(bp, n=3):
    try:
        for i in range(n):
            pulse(bp, "STROBE")
        v = settle(bp)
        check(v > 3.0, "rail low")
        return settle(bp, "cal1")
    finally:
        pulse(bp, "RESET", width=200 * us)


@on_pod
def plain(bp):
    bp.gpio("STROBE").high()
    sleep(1 * ms)
    bp.gpio("STROBE").low()


@on_pod
def stepped(bp):
    for i in range(3):
        level(bp, i + 1)


@on_pod
def guarded(bp):
    v = settle(bp)
    check(v < 1.0, "too high")


# -- the program the SDK sends -----------------------------------------------------------------------------------

def _file_line(lineno):
    return open(__file__).read().split("\n")[lineno - 1]


def test_one_function_programs_are_unchanged():
    assert plain.source.startswith("@on_pod\ndef plain(bp):")
    assert plain._program.entry_line == 0 and "pulse" not in plain.source
    assert _file_line(plain.line_offset + 1) == "@on_pod"           # the text starts at its decorator


def test_the_helpers_come_before_the_sequence_each_on_its_own_file_line():
    prog = boot._program
    lines = prog.source.split("\n")
    names = [n for n in ("pulse", "settle", "boot") if f"def {n}(" in prog.source]
    assert names == ["pulse", "settle", "boot"]
    assert "def level(" not in prog.source and "def plain(" not in prog.source
    assert prog.filename == __file__
    for idx, text in enumerate(lines[:-1]):          # the text ends with a newline
        if text.strip():
            assert text == _file_line(idx + 1 + prog.line_offset), idx
    # the entry point is the sequence's own first line
    assert _file_line(prog.entry_line).startswith("@on_pod") and prog.where(None) == (__file__, prog.entry_line)


def test_a_helper_called_by_a_helper_is_sent_too(tmp_path):
    mod, _ = load(tmp_path, HEAD + '''
def inner(bp):
    bp.gpio(1).high()


def outer(bp):
    inner(bp)


@on_pod
def top(bp):
    outer(bp)
''')
    assert [n for n in ("inner", "outer", "top") if f"def {n}(" in mod.top.source] == ["inner", "outer", "top"]


def test_an_on_pod_function_can_be_called_from_another(tmp_path):
    mod, _ = load(tmp_path, HEAD + '''
@on_pod
def inner(bp):
    bp.gpio(1).high()


@on_pod
def top(bp):
    inner(bp)
''')
    assert "def inner(" in mod.top.source and "def top(" in mod.top.source


def test_on_pod_source_takes_several_functions_the_last_is_the_sequence():
    src = "def h(bp):\n    bp.gpio(1).high()\n\ndef s(bp, n=2):\n    h(bp)\n"
    fn = on_pod_source(src)
    assert fn.__name__ == "s" and list(fn._program.signature.parameters) == ["bp", "n"]
    assert fn.source == src


# -- the SDK's own refusals -------------------------------------------------------------------------------------

def test_recursion_is_refused_before_anything_is_sent(tmp_path):
    with pytest.raises(SequenceSourceError, match=r"calls itself \(a -> b -> a\)"):
        load(tmp_path, HEAD + '''
def a(bp):
    b(bp)


def b(bp):
    a(bp)


@on_pod
def top(bp):
    a(bp)
''')


def test_a_helper_defined_below_the_sequence_is_refused(tmp_path):
    with pytest.raises(SequenceSourceError, match="defined below top.*define late above top"):
        load(tmp_path, HEAD + '''
@on_pod
def top(bp):
    late(bp)


def late(bp):
    bp.gpio(1).high()
''')


RIG = "from embeddedci.benchpod.pod import sleep, ms, us\n\n\ndef far(bp):\n    bp.gpio(1).high()\n    sleep(1 * ms)\n    bp.gpio(1).low()\n"


def load_with_rig(tmp_path, rig, seq, rig_name="rigpulse"):
    """A sequence module that imports helpers from the module file ``rig_name`` next to it."""
    (tmp_path / f"{rig_name}.py").write_text(rig)
    sys.path.insert(0, str(tmp_path))
    try:
        return load(tmp_path, HEAD + seq, name="seqmod_x")
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(rig_name, None)


def test_a_helper_from_another_file_goes_first_with_a_line_map(tmp_path):
    mod, path = load_with_rig(tmp_path, RIG, "from rigpulse import far\n\n\n@on_pod\ndef top(bp):\n    far(bp)\n    sleep(1 * ms)\n")
    prog = mod.top._program
    assert prog.line_offset == 0 and prog.linemap is not None
    assert [n for n in ("far", "top") if f"def {n}(" in prog.source] == ["far", "top"]
    rig = str(tmp_path / "rigpulse.py")
    far_line = prog.source.split("\n").index("def far(bp):") + 1
    assert prog.where(far_line) == (rig, 4)
    assert prog.where(far_line + 1) == (rig, 5)
    top_line = prog.source.split("\n").index("def top(bp):") + 1
    assert prog.where(top_line) == (str(path), 9) and prog.where(top_line + 1) == (str(path), 10)
    assert prog.where(None) == (str(path), prog.entry_line)


@needs_calls
def test_a_refusal_in_a_helper_from_another_file_points_into_that_file(tmp_path):
    rig = RIG.replace("    sleep(1 * ms)\n", "    bp.unknown_call()\n")
    mod, path = load_with_rig(tmp_path, rig, "from rigpulse import far\n\n\n@on_pod\ndef top(bp):\n    far(bp)\n")
    with pytest.raises(SequenceCompileError) as info:
        mod.top.compile()
    assert info.value.filename == str(tmp_path / "rigpulse.py")
    assert info.value.line == 6
    # the traceback frame is in the helper's file too
    assert any(fr.filename == str(tmp_path / "rigpulse.py") and fr.lineno == 6
               for fr in traceback.extract_tb(info.tb))


@needs_calls
def test_a_scheduling_refusal_names_the_helpers_file_and_line(tmp_path):
    rig = "from embeddedci.benchpod.pod import sleep, us\n\n\ndef two(bp):\n    bp.gpio('STROBE').high()\n    bp.gpio('RESET').high()\n"
    mod, path = load_with_rig(tmp_path, rig, "from rigpulse import two\n\n\n@on_pod(require='hard')\ndef top(bp):\n    two(bp)\n")
    with pytest.raises(SequenceLevelError) as info:
        mod.top.plan(wiring=WIRING)
    err = info.value
    rigfile = str(tmp_path / "rigpulse.py")
    assert err.filename == rigfile and err.line == 5
    assert "(line 2)" not in str(err) and "rigpulse.py:5" in str(err)       # not the text's line 2
    assert any(fr.filename == rigfile and fr.lineno == 5 for fr in traceback.extract_tb(err.__traceback__))


@needs_calls
def test_a_run_result_maps_the_pods_lines_into_the_helpers_file(tmp_path):
    mod, path = load_with_rig(tmp_path, RIG, "from rigpulse import far\n\n\n@on_pod\ndef top(bp):\n    far(bp)\n    sleep(1 * ms)\n")
    pod = SeqPod(features_rev=45, flow=True)
    pod.inject = [{"cat": "bus", "step": 0, "line": 2, "message": "the helper failed"}]
    bp = BenchPod(transport=pod, lease=False, api_key="", api_base="")
    rigfile = str(tmp_path / "rigpulse.py")
    with pytest.raises(SequenceFaultError) as info:
        mod.top(bp)
    r = info.value.result
    assert r.where(2) == (rigfile, 5)
    f = r.faults[0]
    assert r.where(f.line)[0] == rigfile
    assert f"rigpulse.py:5: bus" in str(info.value) and "seqmod_x" not in str(info.value)


def test_a_syntax_word_error_in_a_helper_names_the_helpers_file(tmp_path):
    rig = "def bad(bp):\n    x = 1\n    assert x, f'no {x}'\n"
    with pytest.raises(SequenceCompileError) as info:
        load_with_rig(tmp_path, rig, "from rigpulse import bad\n\n\n@on_pod\ndef top(bp):\n    bad(bp)\n")
    assert info.value.filename == str(tmp_path / "rigpulse.py") and info.value.line == 3


def test_cross_file_helpers_still_follow_the_function_limits(tmp_path):
    rig = "def a(bp):\n    b(bp)\n\n\ndef b(bp):\n    a(bp)\n"
    with pytest.raises(SequenceSourceError, match="calls itself"):
        load_with_rig(tmp_path, rig, "from rigpulse import a\n\n\n@on_pod\ndef top(bp):\n    a(bp)\n")


def test_a_saved_run_keeps_the_line_map(tmp_path):
    from embeddedci.benchpod.sequences import store

    mod, path = load_with_rig(tmp_path, RIG, "from rigpulse import far\n\n\n@on_pod\ndef top(bp):\n    far(bp)\n    sleep(1 * ms)\n")
    pod, bp = make()
    res = mod.top(bp)
    saved = tmp_path / "run.json"
    store.save_result(res, str(saved))
    back = store.load_result(str(saved))
    assert back.linemap and back.where(2)[1] == res.where(2)[1] == 5 and back.where(2)[0].endswith("rigpulse.py")


def test_calls_more_than_three_deep_are_refused(tmp_path):
    with pytest.raises(SequenceSourceError, match="go 4 deep.*at most 3"):
        load(tmp_path, HEAD + '''
def a(bp):
    bp.gpio(1).high()


def b(bp):
    a(bp)


def c(bp):
    b(bp)


def d(bp):
    c(bp)


@on_pod
def top(bp):
    d(bp)
''')


def test_more_than_eight_functions_are_refused(tmp_path):
    text = HEAD + "".join(f"def h{i}(bp):\n    bp.gpio(1).high()\n\n\n" for i in range(8)) + \
        "@on_pod\ndef top(bp):\n" + "".join(f"    h{i}(bp)\n" for i in range(8))
    with pytest.raises(SequenceSourceError, match="at most 8 functions"):
        load(tmp_path, text)


# -- the feature gate --------------------------------------------------------------------------------------------

def test_calls_on_a_pod_without_the_feature_are_refused_before_anything_is_sent():
    pod, bp = make(features_rev=44)
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\\.1\\.0 or later") as info:
        boot(bp)
    assert info.value.feature == "sequence_calls" and "flash-self" in str(info.value)
    assert not [q for q in pod.requests if q.get("op") in ("compile", "run")]


def test_a_program_without_calls_runs_on_an_older_pod():
    pod, bp = make(features_rev=44)
    assert plain(bp).verdict == "passed"


def test_calls_on_a_pod_with_the_feature_are_sent():
    pod, bp = make(features_rev=45)
    boot(bp)
    assert pod.source == boot.source and "def pulse(" in pod.source
    assert [q["line_offset"] for q in pod.requests if q.get("op") == "compile"] == [boot.line_offset]


# -- the engine: the same programs compile, plan and simulate ----------------------------------------------------

@needs_calls
def test_the_program_compiles_and_the_call_is_inlined_in_the_plan():
    c = boot.compile()
    assert [p["name"] for p in c.params] == ["n"]
    plan = boot.plan(wiring=WIRING)
    # each copy of pulse() is its own steps, with the helper's lines
    lines = [s.line for s in plan.steps]
    assert lines.count(pulse_line("high")) == 2 and lines.count(pulse_line("low")) == 2   # the loop's and finally's
    assert lines.count(settle_line()) == 2


def _find(needle, after):
    for i, text in enumerate(open(__file__).read().split("\n"), start=1):
        if i > after and needle in text:
            return i
    raise AssertionError(needle)


def pulse_line(which):
    return _find(f"bp.gpio(pin).{which}()", 0)


def settle_line():
    return _find("v = bp.adc_read(src)", 0)


@needs_calls
def test_a_helper_called_in_a_loop_with_the_loop_variable():
    r = stepped.simulate(wiring=WIRING)
    assert r.status == "done"
    high = _find('bp.gpio("STROBE").high()', _find("def level(", 0) - 1)
    reset = _find('bp.gpio("RESET").high()', high)
    low = _find('bp.gpio("STROBE").low()', reset)
    # n is 0, 1, 2: the branch is taken for the last two
    assert [s.line for s in r.steps] == [high, low, high, reset, low, high, reset, low]


@needs_calls
def test_a_helper_returning_an_adc_read_is_used_in_check_and_return():
    r = boot.simulate(wiring=WIRING, inputs={"ext": 2.0, "cal1": 1.0})
    assert r.status == "done" and r.value == 2.0
    assert r.checks[0].ok and r.checks[0].message == "rail low"
    assert [s.line for s in r.steps].count(settle_line()) == 2


@needs_calls
def test_a_failed_check_after_a_helper_reports_the_sequences_line():
    with pytest.raises(SequenceFaultError) as info:
        guarded.simulate(wiring=WIRING, inputs={"ext": 2.0})
    assert f"{__file__}:{_find('check(v < 1.0', 0)}" in str(info.value) or \
        f":{_find('check(v < 1.0', 0)}:" in str(info.value)


@needs_calls
def test_a_helper_called_twice_keeps_its_own_checks_and_flow(tmp_path):
    mod, _ = load(tmp_path, HEAD + '''
def probe(bp, limit):
    v = bp.adc_read("ext")
    check(v < limit, "over limit")
    return v


@on_pod
def top(bp):
    a = probe(bp, 5.0)
    b = probe(bp, 1.0)
    return a + b
''')
    with pytest.raises(SequenceFaultError) as info:
        mod.top.simulate(wiring=WIRING, inputs={"ext": 2.0})
    r = info.value.result
    assert [c.ok for c in r.checks] == [True, False]
    line = _find_in(mod.__file__ if hasattr(mod, "__file__") else None, "check(v < limit")
    assert [c.line for c in r.checks] == [line, line]


def _find_in(path, needle):
    for i, text in enumerate(open(path).read().split("\n"), start=1):
        if needle in text:
            return i
    raise AssertionError(needle)


@needs_calls
def test_an_error_inside_a_helper_reports_the_helpers_line(tmp_path):
    mod, path = load(tmp_path, HEAD + '''
def bad(bp):
    bp.gpio("A").high()
    sleep(1 * ms)
    bp.unknown_call()


@on_pod
def top(bp):
    bad(bp)
''')
    with pytest.raises(SequenceCompileError) as info:
        mod.top.compile()
    assert info.value.line == _find_in(str(path), "bp.unknown_call()")
    assert info.value.filename == str(path)


@needs_calls
@pytest.mark.parametrize("name, body, match", [
    ("expression", "def top(bp):\n    x = h(bp) + 1\n", "result is used on its own"),
    ("monitor", "def h(bp):\n    monitor(bp.adc_read('ext') > 1, every=1 * ms)\n\ndef top(bp):\n    h(bp)\n",
     "monitor.*in a called function"),
    ("task", "def h(bp):\n    with task('x'):\n        bp.gpio('A').low()\n\ndef top(bp):\n    h(bp)\n",
     "task.*in a called function"),
    ("return in a block", "def h(bp, a):\n    if a > 1:\n        return 1\n    bp.gpio('A').low()\n\n"
     "def top(bp):\n    h(bp, 2)\n", "inside a block of a called function"),
    ("recursion", "def h(bp):\n    h(bp)\n\ndef top(bp):\n    h(bp)\n", "calls itself"),
    ("never called", "def h(bp):\n    bp.gpio('A').low()\n\ndef top(bp):\n    bp.gpio('B').low()\n", "never called"),
    ("defined twice", "def h(bp):\n    bp.gpio('A').low()\n\ndef h(bp):\n    bp.gpio('A').low()\n\n"
     "def top(bp):\n    h(bp)\n", "defined twice"),
    ("too deep", "def a(bp):\n    bp.gpio('A').low()\ndef b(bp):\n    a(bp)\ndef c(bp):\n    b(bp)\ndef d(bp):\n    c(bp)\n"
     "def top(bp):\n    d(bp)\n", "nest too deeply"),
])
def test_the_pods_refusals_name_the_line_and_what_to_do(name, body, match):
    prefix = "def h(bp):\n    bp.gpio('A').high()\n\n" if body.startswith("def top") else ""
    fn = on_pod_source(prefix + body)
    with pytest.raises(SequenceCompileError, match=match) as info:
        fn.compile()
    assert info.value.line > 0 and info.value.fix


def two(bp, first, second):
    return first


@on_pod
def reads_by_keyword(bp):
    v = two(bp, second=bp.adc_read("cal1"), first=bp.adc_read("ext"))
    return v


@needs_calls
def test_arguments_are_evaluated_in_the_order_they_are_written():
    """Like the pod: a read in a keyword argument happens where it is written, not in parameter order."""
    r = reads_by_keyword.simulate(wiring=WIRING, inputs={"ext": 1.0, "cal1": 2.0})
    reads = [s for s in r.steps if s.cmd.endswith("adc_read")]
    assert len(reads) == 2
    assert [s.raw["data"]["value"] for s in reads] == [2.0, 1.0]     # cal1 first, as written; not ext (first=) first
    plan = reads_by_keyword.plan(wiring=WIRING)
    order = [getattr(s, "request", {}).get("source") for s in plan.steps if s.cmd.endswith("adc_read")]
    assert order == ["cal1", "ext"], order
    assert r.value == 1.0                                          # first = the ext read


def inner_read(bp):
    return bp.adc_read("cal1")


def middle(bp):
    bp.gpio("STROBE").high()
    return inner_read(bp)


@on_pod
def nested_return(bp):
    v = middle(bp)
    check(v > 0.5, "cal1 up")
    return v


@needs_calls
def test_a_helper_ending_in_return_of_another_call_is_expanded():
    r = nested_return.simulate(wiring=WIRING, inputs={"cal1": 1.5})
    assert r.status == "done" and r.value == 1.5 and r.checks[0].ok
    assert [s.line for s in r.steps].count(_find('return bp.adc_read("cal1")', 0)) == 1
    assert nested_return.compile().steps >= 2                       # the engine takes the same program


def with_default(bp, a, b=2):
    bp.adc_read("ext")


@on_pod
def typo_keyword(bp):
    with_default(bp, 1, typo=2)


@on_pod
def repeated_argument(bp):
    with_default(bp, 1, a=3)


@on_pod
def too_many(bp):
    with_default(bp, 1, 2, 3)


@needs_calls
@pytest.mark.parametrize("seq, words", [(typo_keyword, "no parameter `typo` in the called function"),
                                        (repeated_argument, "the argument `a` is given twice"),
                                        (too_many, "too many arguments for `with_default`")])
def test_simulate_refuses_the_calls_the_pod_refuses(seq, words):
    with pytest.raises(Exception, match=words):
        seq.simulate(wiring=WIRING, inputs={"ext": 1.0})
