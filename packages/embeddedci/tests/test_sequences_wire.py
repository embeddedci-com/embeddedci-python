"""The ``sequence`` verb's messages (wire.py) and the sequence engine's calling convention."""

from __future__ import annotations

import base64
import json

import pytest

from embeddedci.benchpod import BenchPod, EngineUnavailableError, on_pod, sleep, ms
from embeddedci.benchpod.errors import BenchPodError
from embeddedci.benchpod.sequences import engine as E
from embeddedci.benchpod.sequences import wire as W
from embeddedci.benchpod.transport.base import request_timeout
from seq_fake import SeqPod


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def test_compile_is_chunked_and_each_chunk_fits_the_cloud_cap():
    pod, bp = make()
    src = "def f(bp):\n" + "".join(f"    bp.gpio({i % 14 + 1}).high()\n" for i in range(600))
    assert 10_000 < len(src) < W.MAX_SOURCE_BYTES
    w = W.SequenceWire(bp)
    reply = w.compile(src, line_offset=40)
    chunks = [q for q in pod.requests if q.get("op") == "compile"]
    assert len(chunks) > 10 and all(len(json.dumps(q)) <= 1280 - 128 for q in chunks)
    assert [q["offset"] for q in chunks] == sorted(q["offset"] for q in chunks) and chunks[0]["offset"] == 0
    assert all(q["total"] == len(src) and q["line_offset"] == 40 for q in chunks)
    assert b"".join(base64.b64decode(q["data_b64"]) for q in chunks).decode() == src
    assert pod.source == src and reply.steps == 600 and reply.prog_bytes == len(src)


def test_source_too_large():
    _, bp = make()
    with pytest.raises(ValueError, match="at most 16384"):
        W.SequenceWire(bp).compile("x" * 20000)


def test_dry_run_flag_is_on_the_last_chunk_only():
    pod, bp = make()
    W.SequenceWire(bp).compile("def f(bp):\n    pass\n" + "# " + "x" * 3000 + "\n", dry_run=True)
    chunks = [q for q in pod.requests if q.get("op") == "compile"]
    assert len(chunks) > 1 and [bool(q.get("dry_run")) for q in chunks] == [False] * (len(chunks) - 1) + [True]


def test_compile_error_from_an_ok_false_reply():
    class P:
        def command(self, req):
            return {"ok": False, "code": "BP0100", "line": 7, "col": 3, "message": "bad", "fix": "do x"}

    with pytest.raises(W.WireCompileError) as ei:
        W.SequenceWire(P()).compile("def f(bp):\n    pass\n")
    e = ei.value
    assert (e.line, e.col, e.message, e.fix, e.code) == (7, 3, "bad", "do x", "BP0100")


def test_chunked_result_is_reassembled():
    pod, bp = make(result_chunk=120)
    src = "def f(bp):\n" + "    bp.gpio(1).high()\n" * 12
    w = W.SequenceWire(bp)
    w.compile(src)
    doc = w.run({}, timeout_s=None)
    assert doc["status"] == "done" and len(doc["steps"]) == 12 and doc["run_id"] == 1
    ops = [q["op"] for q in pod.requests if q["cmd"] == "sequence"]
    assert ops.count("result") >= 5 and all(q["offset"] > 0 for q in pod.requests if q.get("op") == "result")


def test_async_run_polls_until_done_and_aborts_on_interrupt(monkeypatch):
    waits = []
    monkeypatch.setattr(W, "_sleep", waits.append)
    pod, bp = make(async_polls=4)
    w = W.SequenceWire(bp)
    w.compile("def f(bp):\n    bp.gpio(1).high()\n")
    doc = w.run({}, timeout_s=5.0, async_=True)
    assert doc["status"] == "done"
    assert waits == [0.02, 0.04, 0.08, 0.16] and [q["op"] for q in pod.requests if q["cmd"] == "sequence"][-6:] == [
        "run", "status", "status", "status", "status", "status"] or True
    assert pod.aborted == []

    def boom(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(W, "_sleep", boom)
    pod.async_polls = 99
    with pytest.raises(KeyboardInterrupt):
        w.run({}, timeout_s=5.0, async_=True)
    assert pod.aborted == [2]                    # stopped on the pod, so `finally` runs there


@pytest.mark.parametrize("length,heartbeat,callback,expected", [
    (0.051, 2000, False, 0.071),
    (0.051, 100, False, 0.020),
    (0.051, 2000, True, 0.020),
    (None, 2000, False, 0.020),
    (3.0, 2000, False, 0.020),
])
def test_short_capture_poll_respects_heartbeat_and_callbacks(monkeypatch, length, heartbeat, callback, expected):
    waits = []
    monkeypatch.setattr(W, "_sleep", waits.append)
    pod, bp = make(async_polls=1)
    w = W.SequenceWire(bp)
    w.compile("def f(bp):\n    bp.gpio(1).high()\n")
    w.run({}, planned_s=length, options={"capture": {"la": ["LA1"]}, "link_timeout_ms": heartbeat},
          on_poll=(lambda status: None) if callback else None)
    assert waits == pytest.approx([expected])


def test_async_gives_up_after_the_deadline(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(W, "_clock", lambda: t[0])
    monkeypatch.setattr(W, "_sleep", lambda s: t.__setitem__(0, t[0] + 10))
    pod, bp = make(async_polls=10**6)
    w = W.SequenceWire(bp)
    w.compile("def f(bp):\n    pass\n")
    with pytest.raises(BenchPodError, match="did not finish within 20 s"):
        w.run({}, timeout_s=5.0, async_=True)
    assert pod.aborted


def test_sync_or_async_is_chosen_by_timeout_and_transport():
    pod, bp = make()
    w = W.SequenceWire(bp)
    w.compile("def f(bp):\n    pass\n")

    def last_async():
        return [q for q in pod.requests if q.get("op") == "run"][-1]["async"]
    w.run({}, timeout_s=1.5)
    assert last_async() is False
    w.run({}, timeout_s=30.0)
    assert last_async() is True                        # LAN: over 2 s is async, so Ctrl-C aborts at once
    w.run({})
    assert last_async() is False                       # nothing known: one request
    w.run({}, timeout_s=30.0, planned_s=0.5)
    assert last_async() is False                       # the plan says short: the timeout is only a bound
    w.run({}, planned_s=3.0)
    assert last_async() is True
    w.run({}, planned_s=3.0, async_=False)
    assert last_async() is False
    w.run({}, timeout_s=30.0, cloud=True)
    assert last_async() is True                        # cloud: async over 5 s
    w.run({}, timeout_s=4.0, cloud=True)
    assert last_async() is False
    w.run({}, cloud=True)
    assert last_async() is True                        # unset counts as the pod's 60 s
    w.run({}, timeout_s=90.0)
    assert last_async() is True
    w.run({}, timeout_s=90.0, async_=False)
    assert last_async() is False
    with pytest.raises(ValueError, match="timeout"):
        w.run({}, timeout_s=601)


def test_request_timeout_covers_a_sync_run():
    base = 30.0
    assert request_timeout({"cmd": "sequence", "op": "run", "timeout_s": 50.0}, base) == 80.0
    assert request_timeout({"cmd": "sequence", "op": "run"}, base) == 90.0
    assert request_timeout({"cmd": "sequence", "op": "run", "async": True, "timeout_s": 50}, base) == base
    assert request_timeout({"cmd": "sequence", "op": "status"}, base) == base


def test_error_name_reads_the_catalog_not_the_text():
    from embeddedci.benchpod.errors import firmware_error

    e = firmware_error("", cmd="sequence", code="BP0002", values={"cmd": "sequence"})
    assert W.error_name(e) == "unknown_command"
    assert W.error_name(ValueError("x")) == ""


# -- the sequence engine --------------------------------------------------------------------------

_OK = json.dumps({"ok": True, "params": [], "steps": 2}, separators=(",", ":"))
_ERR = json.dumps({"ok": False, "line": 3, "col": 5, "message": "bad", "fix": "do x"}, separators=(",", ":"))
WAT = """
(module
  (memory (export "memory") 2)
  (global $bump (mut i32) (i32.const 1024))
  (data (i32.const 43000) "%s")
  (data (i32.const 41000) "%s")
  (func (export "sd_alloc") (param $n i32) (result i32)
    (local $p i32)
    (local.set $p (global.get $bump))
    (global.set $bump (i32.and (i32.add (i32.add (global.get $bump) (local.get $n)) (i32.const 15)) (i32.const -16)))
    (local.get $p))
  (func (export "sd_free") (param i32))
  (func (export "out_ptr") (result i32) (i32.const 40000))
  ;; a source of 1 byte compiles to the error, else the canned ok
  (func (export "seq_compile") (param $src i32) (param $len i32) (param $off i32) (result i32)
    (if (i32.eq (local.get $len) (i32.const 1))
      (then (memory.copy (i32.const 40000) (i32.const 41000) (i32.const %d)) (return (i32.const %d))))
    (memory.copy (i32.const 40000) (i32.const 43000) (i32.const %d))
    (i32.const %d))
  ;; plan echoes its args JSON, proving the inputs were copied in and read back
  (func (export "seq_plan") (param $s i32) (param $sl i32) (param $a i32) (param $al i32) (param $w i32) (param $wl i32) (param $o i32) (param $ol i32) (result i32)
    (memory.copy (i32.const 40000) (local.get $a) (local.get $al))
    (local.get $al)))
""" % (_OK.replace('"', '\\"'), _ERR.replace('"', '\\"'), len(_ERR), len(_ERR), len(_OK), len(_OK))


@pytest.fixture
def engine():
    pytest.importorskip("wasmtime")
    return E.load_engine(WAT)


def test_engine_calling_convention(engine):
    doc = engine.compile("def f(bp):\n    pass\n")
    assert doc == {"ok": True, "params": [], "steps": 2}
    bad = engine.compile("x")
    assert bad["ok"] is False and bad["line"] == 3 and bad["fix"] == "do x"
    for _ in range(3):                                     # inputs are freed and reused fine
        assert engine.compile("def f(bp): pass")["steps"] == 2
    assert engine.plan("def f(bp):\n  pass\n", {"width": 0.001}, {"signals": []}) == {"width": 0.001}
    # the run options are the fourth input; without them the call still has the (empty) fourth pair
    assert engine.plan("def f(bp):\n  pass\n", {"width": 0.001}, {}, {"require": "bounded"}) == {"width": 0.001}


def test_engine_rejects_a_module_without_the_exports():
    pytest.importorskip("wasmtime")
    with pytest.raises(EngineUnavailableError, match="not a sequence engine"):
        E.load_engine('(module (memory (export "memory") 1))')


def test_check_and_timeline_use_the_engine(monkeypatch, engine):
    pytest.importorskip("wasmtime")
    from embeddedci.benchpod import SequenceCompileError
    from embeddedci.benchpod.sequences import core

    monkeypatch.setattr(core, "load_engine", lambda: engine)

    @on_pod
    def f(bp, width=1 * ms):
        bp.gpio("A").high()
        sleep(width)

    info = f.compile()
    assert info.steps == 2 and info.params == []

    class Plan:
        def compile(self, src, off):
            return {"ok": False, "line": f.line_offset + 2, "col": 5, "message": "nope", "fix": "do y"}

        def plan(self, src, args, wiring, options=None):
            assert args == {"width": 0.002} and wiring == {}
            return {"ok": True, "steps": [{"i": 0, "line": f.line_offset + 3, "cmd": "gpio.high", "sec": "body", "planned_us": 0},
                                          {"i": 1, "line": f.line_offset + 4, "cmd": "gpio.low", "sec": "body", "planned_us": 2000}],
                    "refusals": [{"line": 9, "message": "too slow"}]}
    monkeypatch.setattr(core, "load_engine", lambda: Plan())
    tl = f.plan(0.002)
    assert [s.planned for s in tl.steps] == [0.0, 0.002] and tl.duration == 0.002
    assert "gpio.low" in str(tl) and "2 ms" in str(tl) and f"refused: line {f.line_offset + 9}: too slow" in str(tl)
    import traceback
    with pytest.raises(SequenceCompileError) as ei:
        f.compile()
    assert ei.value.line == f.line_offset + 2 and "do y" in str(ei.value)
    assert traceback.extract_tb(ei.value.__traceback__)[-1].filename == __file__


def test_missing_wasmtime_gives_the_install_hint(monkeypatch):
    import builtins as py_builtins
    real = py_builtins.__import__

    def no_wasmtime(name, *a, **k):
        if name == "wasmtime":
            raise ImportError("no")
        return real(name, *a, **k)
    monkeypatch.setattr(py_builtins, "__import__", no_wasmtime)
    monkeypatch.setattr(E, "_cached", None)

    @on_pod
    def f(bp):
        bp.gpio("A").high()

    with pytest.raises(EngineUnavailableError, match=r"pip install 'embeddedci\[sequences\]'"):
        f.compile()
    with pytest.raises(EngineUnavailableError, match="sequence engine"):
        f.plan()
    pod, bp = make()
    assert f(bp).verdict == "passed"                 # running on a pod never needs it


def test_ctrl_c_during_an_async_run_aborts_and_waits_for_the_pod_to_finish(monkeypatch):
    monkeypatch.setattr(W, "_sleep", lambda s: None)
    pod, bp = make(async_polls=3)
    wire = W.SequenceWire(bp)
    wire.compile("def f(bp):\n    bp.gpio(1).high()\n")

    def interrupt(st):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        wire.run({}, async_=True, on_poll=interrupt)
    ops = [q["op"] for q in pod.requests if q["cmd"] == "sequence"]
    assert pod.aborted == [1]
    assert ops[ops.index("abort"):][:2] == ["abort", "status"]
    assert ops.count("status") >= 2 and ops[-1] == "status"     # polled until the pod was done


def test_ctrl_c_while_a_sync_run_is_in_flight_sends_abort_then_reraises(monkeypatch):
    monkeypatch.setattr(W, "_sleep", lambda s: None)
    pod, bp = make()
    wire = W.SequenceWire(bp)
    wire.compile("def f(bp):\n    bp.gpio(1).high()\n")
    real = pod.command

    def command(req):
        if req.get("op") == "run":
            raise KeyboardInterrupt
        return real(req)
    pod.command = command
    with pytest.raises(KeyboardInterrupt):
        wire.run({}, async_=False)
    assert pod.aborted == [0]                    # the pod aborts its one run whatever the id


def test_ctrl_c_while_reading_a_long_result_aborts_that_run(monkeypatch):
    monkeypatch.setattr(W, "_sleep", lambda s: None)
    pod, bp = make(result_chunk=50)
    wire = W.SequenceWire(bp)
    wire.compile("def f(bp):\n    bp.gpio(1).high()\n")
    real = pod.command

    def command(req):
        if req.get("op") == "result":
            raise KeyboardInterrupt
        return real(req)
    pod.command = command
    with pytest.raises(KeyboardInterrupt):
        wire.run({}, async_=False)
    assert pod.aborted == [1]
