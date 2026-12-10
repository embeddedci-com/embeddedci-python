"""A fake pod that speaks the ``sequence`` verb (compile, run, status, result, abort), for the SDK's
unit tests. It "compiles" with Python's ``ast`` (straight-line bodies, ``while`` and ``time.sleep``
refused like the real compiler) and "runs" by walking the body: a step per call, ``sleep`` advancing
the planned time."""

from __future__ import annotations

import ast
import base64
import json
from typing import Any, Dict, List, Optional

from embeddedci.benchpod.errors import firmware_error

UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "V": 1.0, "mV": 1e-3}
NO_PROGRAM = "BP0106"
COMPILE_ERROR = "BP0097"
#: The pod answers a result slice of at most this many bytes.
RESULT_CHUNK = 600


def _chain(node: ast.AST) -> str:
    """``bp.gpio("W").high`` -> ``gpio.high``; ``bp.adc_read`` -> ``adc_read``."""
    parts: List[str] = []
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Name):
            if node.id != "bp":
                parts.append(node.id)
            break
        else:
            break
    return ".".join(reversed(parts))


class SeqPod:
    """``bp = BenchPod(transport=SeqPod(), lease=False, api_key="", api_base="")``."""

    def __init__(self, *, late_us: int = 3, result_chunk: int = 0, async_polls: int = 2,
                 features_rev: int = 32, flow: bool = False) -> None:
        self.features_rev = features_rev
        #: Program format 2: ``compile`` accepts if, for, while and with. The fake cannot run them: a test
        #: puts the steps the pod would list in ``canned_steps`` (the result's ``steps``, as the pod writes them).
        self.flow = flow
        self.canned_steps: Optional[List[Dict[str, Any]]] = None
        #: Extra keys for a step by command name (timing level fields), and for the whole result.
        self.step_extra: Dict[str, Dict[str, Any]] = {}
        self.result_extra: Dict[str, Any] = {}
        self.requests: List[dict] = []
        self.timeout = 30.0
        self.late_us = late_us
        self.result_chunk = result_chunk
        self.async_polls = async_polls
        self.compiles = 0
        self.runs = 0
        self.source: Optional[str] = None
        self.line_offset = 0
        self._chunks: Dict[int, bytes] = {}
        self.inject: List[Dict[str, Any]] = []      # faults to put in the next result
        self.checks: List[Dict[str, Any]] = []
        self.status_override: Optional[str] = None
        self.lose_link_on_run = False
        self.replies: Dict[int, Dict[str, Any]] = {}
        self.run_error: Optional[Exception] = None
        self.aborted: List[int] = []
        self._polls: Dict[int, int] = {}
        self.step_data: Dict[str, Any] = {}
        #: The mode la_pins answers for a pin (default output), and what the pod was asked to run with.
        self.pin_modes: Dict[int, str] = {}
        self.wirings: List[Any] = []
        #: Per step index: extra keys for that step (``effect_us``, ``level``).
        self.step_overrides: Dict[int, Dict[str, Any]] = {}
        #: A run with a ``capture`` option answers with this ``capture`` object (None: a default one), and
        #: ``capture_read`` streams ``capture_words`` (LA words) and ``capture_counts`` (ADC counts).
        self.capture_report: Optional[Dict[str, Any]] = None
        self.capture_words: List[int] = []
        self.capture_counts: List[int] = []
        self.capture_requests: List[Dict[str, Any]] = []
        self.capture_read_error: Optional[Exception] = None
        #: A pod with ``prog_hash``: compile answers a hash of the program, run refuses another one with BP0106.
        self.prog_hashes = False
        #: Link loss after the pod took the run: the sync reply (or the nth async status poll) raises a lost
        #: connection once; ``drop_status`` more status calls raise too (the pod is not back yet).
        self.lose_link_after_run = False
        self.lose_link_at_poll = 0
        self.drop_status = 0
        self.drop_status_after_loss = 0
        self.lose_result_reads = 0
        self.prog_hash = ""

    # -- transport surface --
    def status(self) -> Dict[str, Any]:
        return self.command({"cmd": "status"})

    def ping(self) -> Any:
        return "pong"

    def close(self) -> None:
        pass

    def drop_connection(self) -> None:
        """What TcpTransport offers: close the kept socket, so the pod sees the link go."""
        self.requests.append({"cmd": "<drop>"})

    def command(self, req: dict) -> Any:
        self.requests.append(dict(req))
        if req["cmd"] == "status":
            return {"version": "4.1.0", "board": "stm32h563", "analog": True, "nrst_pin": True, "gateware": 70,
                    "sensors_digital": True, "api": 2, "min_client_api": 2, "features_rev": self.features_rev,
                    "fpga_image": "loop", "hw": []}
        if req["cmd"] == "la_pins":
            return {"pins": [{"la": n, "function": "gpio", "gpio": self.pin_modes.get(n, "output"), "level": 0}
                             for n in req.get("la") or []]}
        if req["cmd"] != "sequence":
            return {}
        return getattr(self, "op_" + req["op"])(req)

    # -- the verb --
    def op_compile(self, req: dict) -> Dict[str, Any]:
        assert len(json.dumps(req)) <= 1152, "a compile chunk must fit the 1280 B cloud cap"
        self._chunks[req["offset"]] = base64.b64decode(req["data_b64"])
        got = sum(len(c) for c in self._chunks.values())
        if got < req["total"]:
            return {"received": got}
        data = b"".join(self._chunks[k] for k in sorted(self._chunks))
        self._chunks = {}
        text = data.decode()
        self.line_offset = req.get("line_offset", 0)
        tree = ast.parse(text)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
        for node in ast.walk(fn):
            bad = None
            if isinstance(node, (ast.While, ast.For, ast.If, ast.Import, ast.ImportFrom, ast.Lambda, ast.ClassDef)) \
                    and not (self.flow and isinstance(node, (ast.While, ast.For, ast.If))):
                bad = ("not supported in sequences yet", "if, for and while come in a later release")
            if isinstance(node, ast.Call) and _chain(node) == "time.sleep":
                bad = ("time.sleep runs on the PC; use sleep(1 * ms) here", "use sleep(...) from embeddedci.benchpod")
            if bad:
                raise firmware_error("", cmd="sequence", code=COMPILE_ERROR, values={
                    "line": node.lineno + self.line_offset, "col": node.col_offset + 1,
                    "message": bad[0], "fix": bad[1]})
        self.source = text
        self.compiles += 1
        params = [{"name": a.arg, "type": "number", "default": None} for a in fn.args.args[1:]]
        reply = {"ok": True, "prog_bytes": len(data), "params": params, "steps": len(fn.body)}
        if self.prog_hashes:
            self.prog_hash = "%016x" % (abs(hash(text)) & 0xFFFFFFFFFFFFFFFF)
            reply["prog_hash"] = self.prog_hash
        return reply

    def other_client_compiles(self, text: str = "def other(bp):\n    pass\n") -> None:
        """Another client loads its own program: the hash this connection holds no longer matches."""
        self.source = text
        self.prog_hash = "%016x" % (abs(hash(text)) & 0xFFFFFFFFFFFFFFFF)

    def _walk(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        if self.canned_steps is not None:
            return [dict(s) for s in self.canned_steps]
        fn = next(n for n in ast.parse(self.source or "").body if isinstance(n, ast.FunctionDef))
        env = dict(UNITS)
        for a, d in zip(reversed(fn.args.args), reversed(fn.args.defaults)):
            env[a.arg] = eval(compile(ast.Expression(d), "<d>", "eval"), {}, dict(UNITS))
        env.update(args)
        steps: List[Dict[str, Any]] = []
        t = 0.0
        for node in self._flatten(fn.body):
            for stmt, sec in node:
                call = stmt.value if isinstance(stmt, (ast.Expr, ast.Assign)) else None
                if not isinstance(call, ast.Call):
                    continue
                name = _chain(call)
                if name == "sleep":
                    v = eval(compile(ast.Expression(call.args[0]), "<a>", "eval"), {}, env)
                    t += v if isinstance(v, (int, float)) else 0.0
                    continue
                if name == "at":
                    t = eval(compile(ast.Expression(call.args[0]), "<a>", "eval"), {}, env)
                    continue
                if name in ("check", "fail"):
                    continue
                steps.append({"i": len(steps), "line": stmt.lineno + self.line_offset, "cmd": name, "sec": sec,
                              "ok": True, "unsplit": True,
                              **({"planned_us": round(t * 1e6), "issued_us": round(t * 1e6) + self.late_us,
                                  "end_us": round(t * 1e6) + self.late_us + 40, "late_us": self.late_us}
                                 if sec != "setup" else {})})
                if name in self.step_data:
                    steps[-1]["data"] = self.step_data[name]
                if name in self.step_extra:
                    steps[-1].update(self.step_extra[name])
                if len(steps) - 1 in self.step_overrides:
                    steps[-1].update(self.step_overrides[len(steps) - 1])
        return steps

    def _flatten(self, body: List[ast.stmt]) -> List[List[Any]]:
        out: List[Any] = []
        setup, main, fin = [], [], []
        for st in body:
            if isinstance(st, ast.With):
                setup += [(s, "setup") for s in st.body]
            elif isinstance(st, ast.Try):
                main += [(s, "body") for s in st.body]
                fin += [(s, "finally") for s in st.finalbody]
            else:
                main.append((st, "body"))
        out.append(setup + main + fin)
        return out

    def _result(self, run_id: int, args: Dict[str, Any]) -> Dict[str, Any]:
        steps = self._walk(args)
        faults = list(self.inject)
        status = self.status_override or ("failed" if faults else "done")
        doc = {"ok": True, "run_id": run_id, "status": status, "t0_clock": "tim5", "value": 3.71,
               "steps": steps, "faults": faults, "checks": list(self.checks), **self.result_extra}
        return doc

    def op_run(self, req: dict) -> Dict[str, Any]:
        if self.run_error is not None:
            raise self.run_error
        if self.source is None or (self.prog_hashes and req.get("prog_hash") not in (None, self.prog_hash)):
            raise firmware_error("", cmd="sequence", code=NO_PROGRAM, values={"name": "seq_no_program"})
        if self.lose_link_on_run:
            from embeddedci.benchpod.errors import ConnectionClosedError

            raise ConnectionClosedError("closed")
        self.runs += 1
        self.wirings.append(req.get("wiring"))
        run_id = self.runs
        self.replies[run_id] = self._result(run_id, req.get("args") or {})
        if "capture" in req:
            self.capture_requests.append(req["capture"])
            if self.capture_report is not None:
                self.replies[run_id]["capture"] = dict(self.capture_report)
                err = self.capture_report.get("error")
                if err:
                    self.replies[run_id]["faults"].append({"cat": "capture", "message": err.get("message", "")})
        if req.get("async"):
            self._polls[run_id] = 0
            return {"started": True, "run_id": run_id, "status": "running"}
        if self.lose_link_after_run:
            from embeddedci.benchpod.errors import ConnectionClosedError

            self.lose_link_after_run = False
            self.drop_status = self.drop_status_after_loss
            raise ConnectionClosedError("closed after the run")
        return self._reply(run_id, 0)

    def _reply(self, run_id: int, offset: int) -> Dict[str, Any]:
        """A slice of the result text, like the pod: a sync run answers with the first one."""
        doc = self.replies[run_id]
        raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        # Byte offsets and a byte cut, like the pod; a cut inside a character reaches the SDK with the
        # broken bytes escaped (protocol.parse_reply decodes with surrogateescape then).
        piece = raw[offset:offset + (self.result_chunk or RESULT_CHUNK)].decode("utf-8", "surrogateescape")
        return {"run_id": run_id, "status": doc["status"], "total": len(raw), "offset": offset, "data": piece}

    def op_result(self, req: dict) -> Dict[str, Any]:
        if self.lose_result_reads > 0:
            from embeddedci.benchpod.errors import ConnectionClosedError

            self.lose_result_reads -= 1
            raise ConnectionClosedError("closed")
        return self._reply(req["run_id"], req["offset"])

    def op_status(self, req: dict) -> Dict[str, Any]:
        from embeddedci.benchpod.errors import ConnectionClosedError

        if self.drop_status > 0:
            self.drop_status -= 1
            raise ConnectionClosedError("not back yet")
        rid = req.get("run_id") or self.runs          # the pod's status names its newest run
        if not rid:
            return {"program": self.source is not None, "running": False, "done": False}
        n = self._polls[rid] = self._polls.get(rid, 0) + 1
        if self.lose_link_at_poll and n == self.lose_link_at_poll:
            self.lose_link_at_poll = 0
            raise ConnectionClosedError("closed while polling")
        done = n > self.async_polls
        return {"program": True, "running": not done, "done": done, "run_id": rid, "step": n,
                "status": "done" if done else "running", "elapsed_us": n * 1000}

    def op_abort(self, req: dict) -> Dict[str, Any]:
        self.aborted.append(req["run_id"])
        return {}

    # -- capture_read ------------------------------------------------------------------------
    def stream_chunks(self, req: dict):
        assert req["cmd"] == "capture_read" and req["offset"] == 0
        if self.capture_read_error is not None:
            raise self.capture_read_error
        rep = self.capture_report or {}
        counts = list(self.capture_counts)
        first = {"status": "ok", "bits": 16, "adc_sample_rate_hz": rep.get("adc_rate_hz") or 0,
                 "la_sample_rate_hz": rep.get("la_rate_hz") or 0, "data": counts[:100], "more": True}
        yield first
        for i in range(100, len(counts), 100):
            yield {"status": "chunk", "data": counts[i:i + 100], "more": True}
        edges, prev = [], None
        for i, w in enumerate(self.capture_words):
            if w != prev:
                edges.append([i, w])
                prev = w
        for i in range(0, max(len(edges), 1), 50):
            yield {"status": "chunk", "la": True, "la_edges": edges[i:i + 50],
                   "la_upto": len(self.capture_words), "more": True}
        yield {"status": "chunk", "data": [], "more": False}
