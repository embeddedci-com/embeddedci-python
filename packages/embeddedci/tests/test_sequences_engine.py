"""The sequence engine on the real compiler: the WASM file the SDK bundles (built from the pod's own
compiler), the table it is built with, and the timeline's text going through both."""

from __future__ import annotations

import hashlib
import json
import traceback
from pathlib import Path

import pytest

pytest.importorskip("wasmtime")

from embeddedci.benchpod import SequenceCompileError, Wiring, ms, on_pod, on_pod_source, sleep, us  # noqa: E402
from embeddedci.benchpod.sequences import builtins as B  # noqa: E402
from embeddedci.benchpod.sequences import engine as E  # noqa: E402
from embeddedci.benchpod.sequences.wire import wiring_map  # noqa: E402
from test_sequences_builtins import REQUESTS  # noqa: E402

FOLDER = Path(E.__file__).parent


@pytest.fixture(scope="module")
def engine():
    return E.load_engine(E.bundled_wasm())


def test_the_bundled_file_is_the_one_the_sync_script_recorded():
    path = E.bundled_wasm()
    assert path is not None and path.name == "sequence_engine.wasm"
    meta = json.loads((FOLDER / "sequence_engine.wasm.json").read_text())
    data = path.read_bytes()
    assert meta["sha256"] == hashlib.sha256(data).hexdigest() and meta["bytes"] == len(data)
    assert len(meta["firmware_commit"]) == 40 and int(meta["firmware_commit"], 16) >= 0


def test_the_engine_compiles_and_reports_the_pods_errors(engine):
    doc = engine.compile("def f(bp, hold=5 * ms):\n    bp.gpio(1).high()\n    sleep(hold)\n")
    assert doc["ok"] is True and doc["steps"] >= 2 and doc["params"] == [{"name": "hold", "required": False}]
    bad = engine.compile("def f(bp):\n    x = 1 +\n", line_offset=40)
    assert bad["ok"] is False and bad["line"] == 42 and bad["message"] and bad["fix"]
    assert bad["code"] == "seq_compile_error"


@on_pod
def boot(bp, hold=5 * ms):
    with setup():                                         # noqa: F821  (the sequence language)
        bp.power_on("3v3")
    try:
        bp.gpio("BOOT0").high()
        sleep(hold)
        v = bp.adc_read("ext")
        check(v > 3.0, "rail low")                      # noqa: F821
        return v
    finally:
        bp.power_off("3v3")


WIRING = Wiring.coerce({"version": 2, "supply": "3v3", "signals": [
    {"name": "BOOT0", "la": 7, "direction": "output"}]})


def test_check_and_timeline_use_the_real_engine():
    info = boot.compile()
    assert info.params == [{"name": "hold", "required": False}] and info.steps >= 5
    tl = boot.plan(wiring=WIRING)
    assert [s.cmd for s in tl.steps] == ["power_on", "gpio.high", "adc_read", "power_off"]
    assert [s.section for s in tl.steps] == ["prepare", "body", "body", "finally"]
    assert [s.planned for s in tl.steps][1:3] == [0.0, 0.005] and tl.duration == pytest.approx(0.005)
    assert tl.steps[1].line == boot.line_offset + 6 and tl.steps[0].line == boot.line_offset + 4
    assert tl.steps[1].request == {"cmd": "gpio", "la": 7, "mode": "output", "level": 1}
    assert tl.steps[0].request["supply"] == "3v3"
    assert "adc_read" in str(tl) and "5 ms" in str(tl)
    assert boot.plan(hold=2 * ms, wiring=WIRING).duration == pytest.approx(0.002)


def test_an_unknown_name_is_a_compile_error_at_its_line():
    with pytest.raises(SequenceCompileError) as ei:
        boot.plan()                                 # no wiring: BOOT0 is not a pin
    assert "BOOT0" in str(ei.value)
    assert ei.value.line == boot.line_offset + 6      # the gpio("BOOT0") line, in the user's file
    last = traceback.extract_tb(ei.value.__traceback__)[-1]
    assert last.filename == __file__


def test_a_syntax_error_in_a_function_points_at_the_users_file():
    src = "def f(bp):\n    bp.gpio(1).high()\n    import os\n"
    f = on_pod_source(src, filename="mytest.py", line_offset=10)
    with pytest.raises(SequenceCompileError) as ei:
        f.compile()
    assert ei.value.filename == "mytest.py" and ei.value.line == 13 and ei.value.code
    with pytest.raises(SequenceCompileError) as again:
        f.plan()                                     # the planner counts from the source: shifted the same
    assert again.value.line == 13


def test_the_wiring_map_names_roles_signals_and_the_supply():
    w = Wiring.coerce({"version": 2, "uart_rx": 3, "supply": "5v", "signals": [
        {"name": "WAKE", "la": 5, "direction": "output"}]})
    assert wiring_map(w) == {"uart_rx": "LA3", "WAKE": "LA5", "supply": "5v", "uart_baud": "115200"}
    assert wiring_map(w.to_dict()) == wiring_map(w) and wiring_map(None) == {}


def test_every_table_entry_the_engine_plans_is_in_the_bundled_table(engine):
    """The WASM file and builtins.json come from one build: every call the engine plans has an entry."""
    names = {b.name for b in B.table().builtins}
    # trigger_out runs only in the timed body (the pod refuses it in setup)
    src = "def f(bp):\n    with setup():\n" + "".join(f"        {text}\n" for req, text in REQUESTS
                                                        if not req.get("trigger"))
    plan = engine.plan(src, {}, {})
    assert plan["ok"] is True, plan
    assert {s["builtin"] for s in plan["steps"]} <= names


@pytest.mark.parametrize("req,text", REQUESTS)
def test_the_timelines_text_round_trips_through_the_real_compiler(engine, req, text):
    """request -> table -> language text -> the pod's compiler -> the request it would send."""
    want = B.match(req)
    body = f"    with setup():\n        {text}\n" if want.builtin.cls == "S" else f"    {text}\n"
    plan = engine.plan(f"def f(bp):\n{body}", {}, {})
    assert plan["ok"] is True, (text, plan)
    if req.get("trigger"):
        # the plan shows the command the pod sends (a one-step la_step, or a gpio level): the trigger
        # entry is the step's `builtin`, and the step is marked a trigger
        step = plan["steps"][0]
        assert step["builtin"] == want.builtin.name and step["trigger"] is True and step["level"] in ("bounded", "hard")
        assert step["request"]["la"] == req["la"]
        return
    sent = B.match(plan["steps"][0]["request"])      # bytes come back as base64url text: compare as values
    assert sent is not None and sent.builtin.name == want.builtin.name
    for name, value in want.args.items():
        assert sent.args[name] == pytest.approx(value), (text, want.args, sent.args)


def _engine_takes_calls() -> bool:
    """The bundled engine is built from a firmware with ``sequence_calls`` (rev 45)."""
    probe = "def h(bp):\n    bp.gpio(1).high()\n\ndef s(bp):\n    h(bp)\n"
    try:
        return bool(E.load_engine().compile(probe).get("ok"))
    except Exception:
        return False


def _engine_takes_print() -> bool:
    """The bundled engine is built from a firmware with ``sequence_print`` (rev 46)."""
    try:
        return bool(E.load_engine().compile('def s(bp):\n    print("x")\n').get("ok"))
    except Exception:
        return False


def test_the_examples_in_the_guide_compile_and_plan_on_the_real_compiler():
    """Every @on_pod function in docs/sequences*.md is accepted by the pod's compiler."""
    import ast
    import re

    docs = Path(__file__).parent.parent / "docs"
    text = "\n".join(f.read_text() for f in sorted(docs.glob("sequences*.md")))
    wiring = Wiring.coerce({"version": 2, "supply": "3v3", "uart_rx": 7, "uart_tx": 8, "signals": [
        {"name": n, "la": i, "direction": "output"} for i, n in enumerate(("WAKE", "BOOT0", "NRST", "READY", "CHG_EN", "ESTOP"), 1)]})
    seen = 0
    for block in re.findall(r"```python\n(.*?)```", text, re.S):
        tree = ast.parse(block)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and any("on_pod" in ast.unparse(d) for d in node.decorator_list) \
                    and not (isinstance(node.body[0], ast.Expr) and ast.unparse(node.body[0]) == "..."):
                src = "\n".join(block.splitlines()[node.lineno - 1:node.end_lineno])
                if f"alongside={node.name}" in block:
                    continue        # a timeline guard: its body is the timeline, so it is not a program alone
                helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef) and not n.decorator_list
                           and n.end_lineno < node.lineno]
                texts = {h.name: "\n".join(block.splitlines()[h.lineno - 1:h.end_lineno]) for h in helpers}
                used, grew = [], True
                while grew:         # only the ones the sequence calls, and the ones they call
                    grew = False
                    for h in helpers:
                        if h.name not in used and re.search(rf"\b{h.name}\(bp\b", src + "".join(texts[u] for u in used)):
                            used.append(h.name)
                            grew = True
                helpers = [h for h in helpers if h.name in used]
                if helpers:         # "Calling functions": the functions it calls come first, in one source
                    if not _engine_takes_calls():
                        continue
                    src = "\n\n".join("\n".join(block.splitlines()[h.lineno - 1:h.end_lineno]) for h in helpers) \
                        + "\n\n" + src
                if "print(" in src and not _engine_takes_print():
                    continue
                fn = on_pod_source(src, filename="guide.md")
                fn.compile()
                assert fn.plan(wiring=wiring).steps
                seen += 1
    assert seen >= 3
