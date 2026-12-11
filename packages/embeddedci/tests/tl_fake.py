"""A fake pod that speaks the planned timeline protocol (``sequence`` ops ``clock``, ``run`` with the
``timeline`` option, ``tl_push``, ``tl_poll``, ``tl_close``, plus ``compile``, ``status``, ``result`` and
``abort``), on a simulated clock: the host's time is :class:`FakeTime`, which the timeline module's
``_clock`` and ``_sleep`` are pointed at, and every command takes a round trip of that time. The pod's
clock runs off the host's by an offset and a drift. Commands run when the simulated time passes them."""

from __future__ import annotations

import json
import random
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from embeddedci.benchpod.errors import firmware_error
from embeddedci.benchpod.sequences import builtins as B

STOPPED = "BP0118"


class FakeTime:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: List[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += max(0.0, s)


class TlPod:
    """``bp = BenchPod(transport=TlPod(t), lease=False, api_key="", api_base="")``."""

    def __init__(self, t: FakeTime, *, offset_s: float = 5000.0, drift_ppm: float = 30.0,
                 rtt: Tuple[float, float] = (0.4e-3, 0.5e-3), jitter: float = 0.0, seed: int = 1,
                 depth: int = 32, batch_max: int = 8, cloud_stall: float = 0.0) -> None:
        self.t = t
        self.offset_s = offset_s
        self.drift = drift_ppm * 1e-6
        self.up, self.down = rtt
        self.jitter = jitter
        self.rng = random.Random(seed)
        self.depth = depth
        self.batch_max = batch_max
        #: A one-time extra delay (s) on the way to the pod for the next push (a stalled link).
        self.stall_next_push = 0.0
        self.requests: List[dict] = []
        self.pin_modes: Dict[int, str] = {3: "output"}
        #: Replies for reads, by built-in name: a dict or a callable(pod_us) -> dict.
        self.read_replies: Dict[str, Any] = {"adc_read": {"source": "ext", "mv": 3300, "uv": 3300000}}
        #: Items (by n) the pod refuses at push time, with this code and name.
        self.refuse: Dict[int, Tuple[str, str]] = {}
        #: Fields merged into every tl_poll reply (``lost``, ...).
        self.poll_extra: Dict[str, Any] = {}
        #: Faults the pod reports when item n runs: {n: {"cat": ..., ...}}.
        self.inject: Dict[int, Dict[str, Any]] = {}
        #: Faults of the guard (a monitor, a task) when item n runs: {n: {"cat": ..., "line": ...,
        #: "stop": reason or None}}. With a reason the pod stops the timeline (a trip: safe_state, finally).
        self.trips: Dict[int, Dict[str, Any]] = {}
        #: Fields merged into the run's result document (monitors, tasks, safe_state ...).
        self.result_extra: Dict[str, Any] = {}
        self.source = ""
        self.run_opts: Dict[str, Any] = {}
        self.run_id = 0
        self.epoch_us = 0
        self.queue: List[Dict[str, Any]] = []
        self.ran: List[Dict[str, Any]] = []
        self.outbox: List[Dict[str, Any]] = []
        self._o = 0
        self.last_n = 0
        self.last_t = -1
        self.state = "idle"        # idle, open, closing, done
        self.status_text = "done"
        self.reason = ""
        self.closing = False
        self.finally_ran = False
        self.last_heard = 0.0
        self.run_faults: List[Dict[str, Any]] = []
        self.max_queue = 0
        #: Push number (1 = the first push) -> how many of its new items the pod takes (``acc`` stops there).
        self.take_only: Dict[int, int] = {}
        self.pushes = 0
        #: Hold the first push until the second one was answered: pipelined pushes reaching the pod out of order.
        self.reorder_first_push = False
        self._second_done = threading.Event()
        self._mu = threading.RLock()

    # -- clocks --
    def pod_us(self, host: Optional[float] = None) -> float:
        h = self.t.now if host is None else host
        return (self.offset_s + h * (1 + self.drift)) * 1e6

    def _delay(self, base: float) -> float:
        return base + (self.rng.expovariate(1 / self.jitter) if self.jitter else 0.0)

    # -- transport surface --
    def status(self) -> Dict[str, Any]:
        return self.command({"cmd": "status"})

    def ping(self) -> Any:
        return "pong"

    def close(self) -> None:
        pass

    def command(self, req: dict) -> Any:
        if req.get("op") == "tl_push" and self.reorder_first_push:
            with self._mu:
                first = not any(q.get("op") == "tl_push" for q in self.requests) and not getattr(self, "_held", False)
                if first:
                    self._held = True
            if first:
                assert self._second_done.wait(5.0), "the second push never came"
            else:
                try:
                    return self._command(req)
                finally:
                    self._second_done.set()
                    self.reorder_first_push = False
        return self._command(req)

    def _command(self, req: dict) -> Any:
        with self._mu:
            return self._command_locked(req)

    def _command_locked(self, req: dict) -> Any:
        self.requests.append(json.loads(json.dumps(req)))
        up = self._delay(self.up)
        if req.get("op") == "tl_push" and self.stall_next_push:
            up += self.stall_next_push
            self.stall_next_push = 0.0
        self.t.now += up
        self._advance()
        try:
            reply = self._handle(req)
        finally:
            self.last_heard = self.t.now
            self.t.now += self._delay(self.down)
        return reply

    def _handle(self, req: dict) -> Any:
        cmd = req["cmd"]
        if cmd == "status":
            return {"version": "4.1.0", "board": "stm32h563", "analog": True, "gateware": 70, "api": 2,
                    "min_client_api": 2, "features_rev": 36, "fpga_image": "loop", "hw": []}
        if cmd == "la_pins":
            if self.state == "open":
                raise firmware_error("a sequence is running", code="BP0105", values={"name": "seq_running"})
            return {"pins": [{"la": n, "function": "gpio", "gpio": self.pin_modes.get(n, "input"), "level": 0}
                             for n in req.get("la") or []]}
        if cmd != "sequence":
            assert self.state != "open", f"the fake pod got {req!r} while a timeline is open"
            return {}
        return getattr(self, "op_" + req["op"])(req)

    # -- the verb --
    def op_compile(self, req: dict) -> Dict[str, Any]:
        import base64

        self.source = base64.b64decode(req["data_b64"]).decode()
        return {"received": req["total"], "compiled": True, "prog_bytes": 64, "steps": self.source.count("bp."),
                "params": [], "prog_hash": "00ff00ff12345678"}

    def op_clock(self, req: dict) -> Dict[str, Any]:
        return {"now_us": int(self.pod_us()), "run_id": self.run_id if self.state != "idle" else 0}

    def op_run(self, req: dict) -> Dict[str, Any]:
        assert req.get("async") is True and "timeline" in req
        assert req.get("prog_hash") == "00ff00ff12345678"
        self.run_opts = dict(req)
        self.run_id += 1
        self.epoch_us = int(self.pod_us())
        self.state = "open"
        self.status_text = "running"
        self.queue, self.ran, self.outbox, self._o = [], [], [], 0
        self.last_n, self.last_t = 0, -1
        self.closing = self.finally_ran = False
        self.run_faults = []
        return {"started": True, "run_id": self.run_id, "status": "running",
                "timeline": {"epoch_us": self.epoch_us, "now_us": self.epoch_us, "depth": self.depth,
                             "batch_max": self.batch_max}}

    def _stop(self, reason: str, status: str = "failed") -> None:
        self.queue.clear()
        self.state = "done"
        self.status_text = status
        self.reason = reason
        self.finally_ran = True

    def _link_check(self) -> None:
        ms = self.run_opts.get("link_timeout_ms") or 0
        if self.state in ("open", "closing") and ms and (self.t.now - self.last_heard) * 1000 > ms:
            self.run_faults.append({"cat": "connection", "message": "no command for the link timeout"})
            self._stop("link", status="failed")

    def _advance(self) -> None:
        self._link_check()
        if self.state not in ("open", "closing"):
            return
        now = self.pod_us()
        while self.queue and self.epoch_us + self.queue[0]["t_ns"] / 1000 <= now:
            it = self.queue.pop(0)
            due_ns = it["t_ns"]
            issued_ns = max(due_ns, it["arrived_ns"])
            late_ns = issued_ns - due_ns
            self.ran.append({**it, "issued_ns": issued_ns})
            bi = B.table().get(it["bi"])
            read = it["bi"] in self.read_replies or (bi is not None and bi.returns != "none")
            out: Dict[str, Any] = {"n": it["n"], "ok": True, "issued_ns": issued_ns, "late_ns": late_ns,
                                   "level": "bounded"}
            if it["n"] in self.inject:
                f = {"n": it["n"], **self.inject[it["n"]]}
                self._o += 1
                self.outbox.append({"kind": "fault", "o": self._o, **f})
                if f.get("cat") == "step_error":
                    out["ok"] = False
                    out["code"] = f.get("code", "")
                if f.get("cat") in (self.run_opts.get("stop_on") or []):
                    self._o += 1
                    self.outbox.append({"kind": "out", "o": self._o, **out})
                    self._stop(f"fault {f.get('cat')}")
                    return
            if it["n"] in self.trips:
                trip = dict(self.trips[it["n"]])
                reason = trip.pop("stop", None)
                self._o += 1
                self.outbox.append({"kind": "fault", "o": self._o, **trip})
                if reason or trip.get("cat") in (self.run_opts.get("stop_on") or []):
                    self._stop(reason or f"fault {trip.get('cat')}")
                    return
            if read:
                r = self.read_replies.get(it["bi"], {})
                out["data"] = r(now) if callable(r) else r
            if read or not out["ok"] or self.run_opts.get("timeline", {}).get("report") == "all":
                self._o += 1
                self.outbox.append({"kind": "out", "o": self._o, **out})
        if self.state == "closing" and not self.queue:
            self.finally_ran = True
            self.state = "done"
            self.status_text = "done"

    def op_tl_push(self, req: dict) -> Dict[str, Any]:
        if req["run_id"] != self.run_id:
            raise firmware_error("no such run", code="BP0106", values={"name": "seq_no_program"})
        if self.state != "open":
            raise firmware_error("the timeline has stopped", code=STOPPED,
                                 values={"name": "seq_timeline_stopped", "reason": self.reason})
        assert len(req["items"]) <= self.batch_max
        assert len(json.dumps(req)) <= 1536
        now_ns = int(self.pod_us() * 1000) - self.epoch_us * 1000
        refused = []
        items = [it for it in req["items"] if it["n"] > self.last_n]    # a push sent again is ignored
        if items and items[0]["n"] != self.last_n + 1:
            raise firmware_error("a gap in the timeline", code="BP0119",
                                 values={"n": items[0]["n"], "expected": self.last_n + 1})   # as the pod: no name
        self.pushes += 1
        if self.pushes in self.take_only:
            items = items[:self.take_only[self.pushes]]
        for it in items:
            assert it["n"] == self.last_n + 1, f"gap: {it['n']} after {self.last_n}"
            assert it["t_ns"] >= self.last_t, "times went backwards"
            assert it["t_ns"] % 4 == 0
            self.last_n, self.last_t = it["n"], it["t_ns"]
            if it["n"] in self.refuse:
                code, name = self.refuse[it["n"]]
                refused.append({"n": it["n"], "code": code, "name": name, "message": f"{it['bi']} refused"})
                continue
            if now_ns > it["t_ns"]:
                self._o += 1
                self.outbox.append({"kind": "fault", "o": self._o, "cat": "timing", "n": it["n"],
                                    "late_arrival": True, "late_us": (now_ns - it["t_ns"]) // 1000})
            self.queue.append({**it, "arrived_ns": now_ns})
        assert len(self.queue) <= self.depth, "the SDK overfilled the queue"
        self.max_queue = max(self.max_queue, len(self.queue))
        return {"acc": self.last_n, "free": self.depth - len(self.queue), "now_us": int(self.pod_us()),
                "refused": refused, "state": "open"}

    def op_tl_poll(self, req: dict) -> Dict[str, Any]:
        ack = req["ack"]
        self.outbox = [e for e in self.outbox if e["o"] > ack]
        out = [{k: v for k, v in e.items() if k != "kind"} for e in self.outbox if e["kind"] == "out"]
        faults = [{k: v for k, v in e.items() if k != "kind"} for e in self.outbox if e["kind"] == "fault"]
        done = self.ran[-1]["n"] if self.ran else 0
        state = {"open": "open", "closing": "open", "done": "stopped" if self.status_text != "done" else "done"}.get(
            self.state, "open")
        return {"now_us": int(self.pod_us()), "done": done, "out": out, "faults": faults, "more": False,
                "state": state, "reason": self.reason, **self.poll_extra}

    def op_tl_close(self, req: dict) -> Dict[str, Any]:
        if req["drain"]:
            self.state = "closing"
            self._advance()
        else:
            self._stop("abort", status="aborted")
        return {"closing": True, "done": self.ran[-1]["n"] if self.ran else 0}

    def op_status(self, req: dict) -> Dict[str, Any]:
        return {"run_id": self.run_id, "running": self.state in ("open", "closing"),
                "done": self.state == "done", "status": self.status_text}

    def op_result(self, req: dict) -> Dict[str, Any]:
        doc = {"ok": self.status_text == "done", "run_id": self.run_id, "status": self.status_text,
               "steps": [{"i": i, "line": 5 + i, "cmd": "gpio", "sec": "finally", "ok": True}
                         for i in range(self.source.count("finally:") and self.source.split("finally:")[1].count("bp."))],
               "faults": self.run_faults, **self.result_extra}
        text = json.dumps(doc)
        return {"total": len(text), "offset": 0, "data": text}

    def op_abort(self, req: dict) -> Dict[str, Any]:
        self._stop("abort", status="aborted")
        return {"aborted": True}

    # -- helpers for tests --
    def pushed(self) -> List[Dict[str, Any]]:
        return [it for q in self.requests if q.get("op") == "tl_push" for it in q["items"]]

    def ops(self) -> List[str]:
        return [q.get("op", q["cmd"]) for q in self.requests]


def install(monkeypatch: Any, t: FakeTime) -> None:
    """Point the timeline module at the simulated time, turn its heartbeat thread off, and let the
    feature check pass (no released firmware has the feature yet)."""
    from embeddedci.benchpod.sequences import timeline as tl

    monkeypatch.setattr(tl, "_clock", t.clock)
    monkeypatch.setattr(tl, "_sleep", t.sleep)
    monkeypatch.setattr(tl, "_HEARTBEAT", False)
    monkeypatch.setattr(tl, "pod_has_timeline", lambda bp, feature=tl.FEATURE: True)


Reply = Callable[[float], Dict[str, Any]]
