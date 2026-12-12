"""Host emulation of an ``@on_pod`` program: ``fn.simulate(...)`` runs the function without a pod.

The program is first compiled and planned by the pod's own compiler (the WASM engine of ``fn.compile()`` and
``fn.plan()``), so it is refused exactly where the pod would refuse it, and every step keeps the pod's static
index, request, timing level and planned offset. The pod's own executor, compiled into the same engine file, runs the program when it can (``exec_sim.py``); this
module is the fallback for an engine file without it and for programs the executor refuses on the simulated pod. The run itself is then a Python model of the pod's executor
(``stm32h563/src/seq_run.c``): it walks the function's syntax tree on a virtual clock, answers the reads and
waits from the inputs the test scripts, and writes the result JSON the pod would write, which the SDK parses into
its normal :class:`~embeddedci.benchpod.SequenceResult` (marked ``simulated``).

What the model keeps from the pod: the sections (``setup``, the body, ``safe_state``, ``finally``), control flow
with the pod's expression rules (numbers are doubles, ``and``/``or``/comparisons give 1 or 0, every read of a
condition runs as a step before the decision), the timeline rules (``sleep``/``at``, chained steps and the moves
after a decision or a wait as the plan has them, 20 us after a decision, 60 us or 2.06 ms after a wait), waits on
edges, UART bytes, CAN frames and polled conditions, deadlines, monitors (paused during an edge wait, as on the
pod), ``max_duration`` timers, the run's timeout, the fault categories and messages, the occurrence list of a
flow program (the first 128, then each step's last) and the checks, and tasks (``with task(...)``): each task is
a second cursor on its own times, the body and the tasks run in time order (ties: the body, then the tasks in source
order), a waiting cursor lets the others run, the body's end waits for ``join=True`` tasks and cancels the others, and
a fault in any cursor stops all of them.

What it does not model: how long a command takes (every step takes no time, so two cursors never wait for each
other: no ``waited_for``), lateness and the bounded/hard machinery (no ``late``, ``effect`` or ``timing`` in the
result), refusals by a command's handler, the capture (a ``bp.capture(...)`` step is skipped: no samples,
the run goes on; fault sets are refused), ``trigger_out`` and ``mark_steps`` pins, the link and aborts.
"""

from __future__ import annotations

import ast
import base64
import bisect
import math
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..errors import BenchPodError
from ..pod import UNITS
from .calls import inline_calls

#: The executor's figures the model uses (seq_run.h, seq_split.h).
DECIDE_S = 20e-6            # SEQ_DECIDE_NS: a decision to the next step's work
REACT_S = 60e-6             # SEQ_WAIT_REACT_NS: an edge, UART or CAN wait to the next step
SLOW_WAIT_S = 2e-3          # SEQ_WAIT_SLOW_NS: an edge wait with a timeout over 100 ms polls between other work
SLOW_WAIT_OVER_S = 0.1      # SEQ_WAIT_SPIN_MAX_US
OCC_MAX = 128               # SEQ_OCC_MAX: occurrences a flow program's result lists in full
DEFAULT_TIMEOUT_S = 60.0
POLL_EVERY_ADC_S = 100e-6   # bp.wait_for(condition): the default every with an ADC read in it
POLL_EVERY_S = 10e-6        # ... and without one

#: The executor's own fault messages (seq_result.c fault_text).
_MSG = {
    "check_eval": "a check could not be evaluated",
    "branch_eval": "a condition could not be evaluated",
    "set_eval": "an assignment's value could not be evaluated (a name not assigned on this path, or a failed read)",
    "arg_eval": "an argument could not be evaluated (a name not assigned on this path, or a failed read)",
    "deadline": "the deadline ran out",
    "wait_poll": "bp.wait_for: the condition was not met within its timeout",
    "uart_timeout": "bp.uart.wait_for: the bytes did not come within the timeout",
    "can_timeout": "bp.can.wait_for: the frame did not come within the timeout",
    "monitor": "a monitor's condition was not met",
    "max_duration": "an output was held past its max_duration",
    "timeout": "the run exceeded its timeout",
}


class SequenceSimulationError(BenchPodError):
    """``fn.simulate(...)`` could not run the program: an input it reads or waits on is not in ``inputs``, an input
    is malformed, or the program uses something the simulation does not model. Also raised by
    :meth:`SequenceResult.assert_timing` on a simulated result, which has no timing to check."""


# ---- inputs ------------------------------------------------------------------------------------------------------

def _num(v: Any, what: str) -> float:
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    raise SequenceSimulationError(f"inputs: {what} must be a number, got {v!r}")


def _time(v: Any, what: str) -> float:
    t = _num(v, what)
    if t < 0 or not math.isfinite(t):
        raise SequenceSimulationError(f"inputs: {what} must be a time in seconds from t0 (0 or more), got {v!r}")
    return t


def _bytes(v: Any, what: str) -> bytes:
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)
    if isinstance(v, str):
        return v.encode("utf-8")
    if isinstance(v, (list, tuple)) and all(isinstance(x, int) and 0 <= x <= 255 for x in v):
        return bytes(v)
    raise SequenceSimulationError(f"inputs: {what} must be bytes, got {v!r}")


class Inputs:
    """The signals a simulated program reads and waits on (``fn.simulate(inputs=...)``).

    Keys are pins (a wiring name, an LA channel number or ``"LA5"``), ADC sources (``"ext"``, ``"cal1"``),
    ``"uart"`` and ``"can"``. A pin or source is a number (it never changes) or a list of ``(time, value)``
    points: each value holds from its time (seconds from t0) until the next point, and the input is 0 before the
    first point. ``"uart"`` is a list of ``(time, bytes)``: the bytes the pod receives at that time. ``"can"`` is a
    list of ``(time, id, data)`` or ``(time, id, data, ext)``: a frame received at that time."""

    def __init__(self, inputs: Optional[Mapping[Any, Any]], wiring: Mapping[str, str]) -> None:
        self._wiring = dict(wiring)
        self._series: Dict[Any, Tuple[List[float], List[float]]] = {}
        self.uart: Optional[List[Tuple[float, bytes]]] = None
        self.can: Optional[List[Tuple[float, int, bytes, bool]]] = None
        if inputs is not None and not isinstance(inputs, Mapping):
            raise SequenceSimulationError(f"inputs is a dict of pin, source, 'uart' or 'can' to its values, got "
                                          f"{type(inputs).__name__}")
        for k, v in (inputs or {}).items():
            if k == "uart":
                self.uart = sorted(((_time(p[0], "a uart time"), _bytes(p[1], "uart data")) for p in self._pairs(k, v, 2)),
                                   key=lambda p: p[0])
            elif k == "can":
                frames = []
                for p in self._pairs(k, v, 3):
                    ext = bool(p[3]) if len(p) > 3 else False
                    if isinstance(p[1], bool) or not isinstance(p[1], int) or p[1] < 0:
                        raise SequenceSimulationError(f"inputs['can']: a frame's id must be a whole number, got {p[1]!r}")
                    frames.append((_time(p[0], "a can time"), int(p[1]), _bytes(p[2], "can data"), ext))
                self.can = sorted(frames, key=lambda f: f[0])
            else:
                key = self.key(k)
                if isinstance(v, (list, tuple)):
                    pts = sorted(((_time(p[0], f"a time of {k!r}"), _num(p[1], f"a value of {k!r}"))
                                  for p in self._pairs(k, v, 2)), key=lambda p: p[0])
                    self._series[key] = ([p[0] for p in pts], [p[1] for p in pts])
                else:
                    self._series[key] = ([0.0], [_num(v, f"inputs[{k!r}]")])
        times = {t for ts, _ in self._series.values() for t in ts}
        times |= {p[0] for p in self.uart or []} | {f[0] for f in self.can or []}
        self._changes = sorted(times)

    @staticmethod
    def _pairs(k: Any, v: Any, n: int) -> List[Sequence[Any]]:
        if not isinstance(v, (list, tuple)) or not all(isinstance(p, (list, tuple)) and len(p) >= n for p in v):
            what = {"uart": "(time, bytes)", "can": "(time, id, data[, ext])"}.get(k, "(time, value)")
            raise SequenceSimulationError(f"inputs[{k!r}] must be a list of {what} points, got {v!r}")
        return list(v)

    def key(self, name: Any) -> Any:
        """A pin as ``("la", n)``; anything else (an ADC source) as ``("sig", name)``."""
        if isinstance(name, bool):
            raise SequenceSimulationError(f"inputs: {name!r} is not a pin or a source")
        if isinstance(name, int):
            return ("la", name)
        s = str(name)
        for cand in (s, str(self._wiring.get(s, ""))):
            if cand[:2].upper() == "LA" and cand[2:].isdigit():
                return ("la", int(cand[2:]))
            if cand.isdigit():
                return ("la", int(cand))
        return ("sig", s)

    def has(self, key: Any) -> bool:
        return key in self._series

    def value(self, key: Any, t: float) -> float:
        ts, vs = self._series[key]
        k = bisect.bisect_right(ts, t + 1e-12) - 1
        return vs[k] if k >= 0 else 0.0

    def edge(self, key: Any, kind: str, t_from: float, t_to: float) -> Optional[float]:
        """The first ``kind`` edge (``rising``, ``falling``, ``edge``) at ``t_from`` or later, up to ``t_to``."""
        ts, vs = self._series[key]
        k = bisect.bisect_left(ts, t_from - 1e-12)
        while k < len(ts) and ts[k] <= t_to + 1e-12:
            before = bool(vs[k - 1]) if k > 0 else False
            now = bool(vs[k])
            if (kind == "rising" and now and not before) or (kind == "falling" and before and not now) or \
                    (kind == "edge" and now != before):
                return ts[k]
            k += 1
        return None

    def next_change(self, t: float) -> float:
        """The first time after ``t`` at which any input changes (``inf`` when none does)."""
        k = bisect.bisect_right(self._changes, t + 1e-12)
        return self._changes[k] if k < len(self._changes) else math.inf


# ---- the program ---------------------------------------------------------------------------------------------------

def _chain(node: ast.AST) -> Optional[Tuple[str, List[ast.Call]]]:
    """A call on the pod: ``bp.gpio("W").high()`` gives ``("gpio.high", [gpio call, high call])``; None when the
    call is not rooted at the pod's name (set by the caller in ``_Program``)."""
    parts: List[str] = []
    calls: List[ast.Call] = []
    cur: ast.AST = node
    while True:
        if isinstance(cur, ast.Call):
            calls.append(cur)
            cur = cur.func
        elif isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        elif isinstance(cur, ast.Name):
            return (cur.id + ":" + ".".join(reversed(parts)), list(reversed(calls))) if parts else None
        else:
            return None


def _leftmost(node: ast.AST) -> ast.AST:
    while True:
        if isinstance(node, ast.Compare):
            node = node.left
        elif isinstance(node, ast.BinOp):
            node = node.left
        elif isinstance(node, ast.BoolOp):
            node = node.values[0]
        elif isinstance(node, (ast.Call,)):
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        else:
            return node


def _kw(call: ast.Call, name: str) -> Optional[ast.AST]:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is_with(stmt: ast.stmt, name: str) -> Optional[ast.Call]:
    if isinstance(stmt, ast.With) and len(stmt.items) == 1:
        e = stmt.items[0].context_expr
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == name:
            return e
    return None


def _is_call(stmt: ast.stmt, name: str) -> Optional[ast.Call]:
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name) \
            and stmt.value.func.id == name:
        return stmt.value
    return None


class _Program:
    """The function's syntax tree split into sections, every pod call matched to its step in the plan."""

    def __init__(self, source: str, plan: Mapping[str, Any]) -> None:
        tree = ast.parse(source)
        fn = next((n for n in reversed(tree.body) if isinstance(n, ast.FunctionDef)), None)
        if fn is None:
            raise SequenceSimulationError("the source has no function definition")
        if sum(isinstance(n, ast.FunctionDef) for n in tree.body) > 1:
            fn = inline_calls(tree)             # the sequence calls other functions: walk them where they are called
        self.fn = fn
        self.pod = fn.args.args[0].arg if fn.args.args else "bp"
        self.setup: List[ast.stmt] = []
        self.safe: List[ast.stmt] = []
        self.body: List[ast.stmt] = []
        self.final: List[ast.stmt] = []
        for st in fn.body:
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                continue                                    # a docstring
            if _is_with(st, "setup"):
                self.setup += st.body                       # type: ignore[attr-defined]
            elif _is_with(st, "safe_state"):
                self.safe += st.body                        # type: ignore[attr-defined]
            elif isinstance(st, ast.Try) and not st.handlers and not st.orelse:
                self.body += st.body
                self.final += st.finalbody
            else:
                self.body.append(st)
        # The pod's calls by line, in the order they run, matched to the plan's call steps on that line.
        steps = [s for s in plan.get("steps") or [] if isinstance(s, dict)]
        by_line: Dict[int, List[Dict[str, Any]]] = {}
        for s in sorted(steps, key=lambda s: int(s.get("i", 0))):
            by_line.setdefault(int(s.get("line") or 0), []).append(s)
        calls: Dict[int, List[ast.Call]] = {}
        for st in fn.body:
            self._collect(st, calls)
        self.step_of: Dict[int, Dict[str, Any]] = {}
        for line, nodes in calls.items():
            planned = by_line.get(line, [])
            if len(planned) != len(nodes):
                raise SequenceSimulationError(
                    f"line {line}: the plan has {len(planned)} pod step(s) and the source {len(nodes)}; the simulation "
                    f"cannot match them (please report this with the function's source)")
            for node, ps in zip(nodes, planned):
                self.step_of[id(node)] = ps
        self.flow = [f for f in plan.get("flow") or [] if isinstance(f, dict)]
        self.monitors = [m for m in plan.get("monitors") or [] if isinstance(m, dict)]

    def pod_call(self, node: ast.AST) -> Optional[Tuple[str, List[ast.Call]]]:
        if not isinstance(node, ast.Call):
            return None
        ch = _chain(node)
        if ch is None:
            return None
        root, name = ch[0].split(":", 1)
        return (name, ch[1]) if root == self.pod else None

    def polled(self, node: ast.Call) -> bool:
        """``bp.wait_for(condition, ...)``: the pod's compiler takes a first argument that starts with the pod's
        name or ``not`` as a condition, anything else as a pin."""
        if not node.args:
            return False
        a = node.args[0]
        if isinstance(a, ast.UnaryOp) and isinstance(a.op, ast.Not):
            return True
        left = _leftmost(a)
        return isinstance(left, ast.Name) and left.id == self.pod

    def _collect(self, node: ast.AST, out: Dict[int, List[ast.Call]]) -> None:
        """Post-order: a call's arguments before the call (the order the pod runs them)."""
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) \
                and node.value.func.id == "monitor":
            return                                           # a monitor's reads are not steps
        if isinstance(node, ast.With) and _is_with(node, "monitor"):
            for st in node.body:
                self._collect(st, out)
            return
        pc = self.pod_call(node)
        if pc is not None and pc[0] == "capture" and isinstance(node, ast.Call):
            return                                           # a capture step is not a pod command in the plan
        if pc is not None:
            for c in pc[1]:
                for a in list(c.args) + [k.value for k in c.keywords]:
                    self._collect(a, out)
            if not (pc[0] == "wait_for" and self.polled(node)):     # type: ignore[arg-type]
                out.setdefault(node.lineno, []).append(node)        # type: ignore[arg-type]
            return
        for child in ast.iter_child_nodes(node):
            self._collect(child, out)

    def flow_at(self, line: int, kind: str, nth: int = 0, **match: Any) -> Optional[Dict[str, Any]]:
        """The flow entry of a statement; ``nth`` says which copy of a called function it is in (each copy has its
        own entries, in call order)."""
        found = [f for f in self.flow if int(f.get("line") or 0) == line and f.get("kind") == kind
                 and all(bool(f.get(k)) == v for k, v in match.items())]
        if not found:
            return None
        return found[nth] if nth < len(found) else found[-1]


# ---- the run ---------------------------------------------------------------------------------------------------

class _Stop(Exception):
    """The current section stops: ``why`` is ``"return"``, ``"fault"`` or ``"trip"``."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Expired(Exception):
    """A deadline ran out: unwinds to its ``with deadline`` block."""

    def __init__(self, slot: int, now: float) -> None:
        super().__init__(slot)
        self.slot = slot
        self.now = now


class _EvalError(Exception):
    pass


class _Cancel(Exception):
    """A task's thread is told to end (another cursor faulted, or the run is over): unwinds it silently."""


#: The fields of the simulation that belong to one cursor (the body or a task); swapped when the run changes cursor,
#: like the pod's ``cur_xchg``.
_CURSOR_FIELDS = ("t", "at_base", "last", "jumped", "decided", "now", "loops", "deadlines")


class _Cursor:
    """The body (index 0) or a task (1 to 3, source order). ``next_t`` is the time of the cursor's next step (a lower
    bound until it has computed it); ``status`` is ``ready``, ``joining`` (the body waiting for its joined tasks),
    ``done``, ``cancelled`` or ``failed``."""

    def __init__(self, idx: int, name: Optional[str] = None, line: int = 0, join: bool = False,
                 stmts: Optional[List[ast.stmt]] = None, start: float = 0.0) -> None:
        self.idx = idx
        self.name = name
        self.line = line
        self.join = join
        self.stmts = stmts or []
        self.start = start
        self.end: Optional[float] = None
        self.status = "ready"
        self.next_t = start
        self.thread: Optional[threading.Thread] = None
        self.saved: Dict[str, Any] = {}


@dataclass
class _Last:
    """The body's last call: its static index, planned time and (a wait) the time of its edge."""

    i: int
    planned: float
    edge: Optional[float] = None
    react: float = REACT_S


@dataclass
class _Monitor:
    m: int
    line: int
    name: Optional[str]
    every: float
    on_fail: str
    confirm: int
    cond: ast.AST
    reads: List[Tuple[ast.Call, str, Any]]      # (node, "gpio" or "adc", input key)
    start: Optional[float] = None
    end: float = math.inf
    due: float = 0.0
    on: bool = False
    samples: int = 0
    violations: int = 0
    run: int = 0
    tripped: bool = False
    first_violation: Optional[float] = None
    first_value: List[float] = field(default_factory=list)
    vmin: List[float] = field(default_factory=list)
    vmax: List[float] = field(default_factory=list)
    last: Optional[float] = None
    max_gap: float = 0.0
    gaps: int = 0


@dataclass
class _Timer:
    """A ``max_duration`` output."""

    kind: str
    ident: str
    output: str
    reset: Dict[str, Any]
    active: bool = False
    set_at: Optional[float] = None
    step: int = 0
    line: int = 0
    limit: float = 0.0
    expiry: float = math.inf
    reset_at: Optional[float] = None
    expired: bool = False
    at_end: bool = False
    ever: bool = False


def _output_of(req: Mapping[str, Any]) -> Optional[Tuple[Tuple[str, str], bool]]:
    """The output a request writes for ``max_duration`` and whether it puts it back at its default (the pins as
    the offline plan assumes them: released before the run)."""
    cmd = req.get("cmd")
    if cmd == "gpio" and "la" in req and "mode" in req:
        return ("gpio", str(req["la"])), req["mode"] in ("off", "input")
    if cmd == "dac_out" and "path" in req and "v" in req:
        try:
            return ("dac", str(req["path"])), float(req["v"]) == 0.0
        except (TypeError, ValueError):
            return ("dac", str(req["path"])), False
    if cmd == "target_power" and "supply" in req and "enabled" in req:
        return ("rail", str(req["supply"])), req["enabled"] is False
    if cmd == "current_out" and "ua" in req:
        try:
            return ("current", ""), float(req["ua"]) == 0.0
        except (TypeError, ValueError):
            return ("current", ""), False
    return None


MAX_PRINTS = 64            # lines a run keeps (the pod's limit); the rest are counted in ``prints_dropped``
MAX_PRINT_TEXT = 120       # characters of a line


def _print_text(v: Any) -> str:
    """A value as the pod prints it: whole numbers without a fraction, other numbers to 12 places without trailing
    zeros, text as it is, bytes as ``b'\\x01'`` and lists as ``[1, 2.5]``."""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        if float(v) == int(v) if math.isfinite(v) else False:
            return str(int(v)) if abs(v) < 1e15 else f"{v:.0f}"
        return f"{v:.12f}".rstrip("0").rstrip(".")
    if isinstance(v, (bytes, bytearray)):
        return "b'" + "".join(f"\\x{b:02x}" for b in v) + "'"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_print_text(x) for x in v) + "]"
    return str(v)


def _jnum(v: float) -> Any:
    """A number as the pod prints it: whole numbers without a fraction."""
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return int(v)
    return v


def _us(t: float) -> Any:
    return _jnum(round(t * 1e6, 3))


class Simulation:
    """One simulated run of a planned program. :meth:`run` returns the pod-format result document."""

    def __init__(self, source: str, plan: Mapping[str, Any], args: Mapping[str, Any], *, wiring: Mapping[str, str],
                 inputs: Optional[Mapping[Any, Any]] = None, replies: Optional[Mapping[str, Any]] = None,
                 options: Optional[Mapping[str, Any]] = None, timeout: Optional[float] = None,
                 line_offset: int = 0) -> None:
        self.plan = plan
        self.prog = _Program(source, plan)
        self.inputs = Inputs(inputs, wiring)
        self.wiring = dict(wiring)
        self.replies = {str(k): v for k, v in (replies or {}).items()}
        self._reply_n: Dict[str, int] = {}
        self.options = dict(options or {})
        self.timeout = float(timeout) if timeout else DEFAULT_TIMEOUT_S
        self.offset = line_offset
        self.flowprog = bool(self.prog.flow)
        self.env: Dict[str, Any] = {}
        self._bind(args)
        steps = sorted((s for s in plan.get("steps") or [] if isinstance(s, dict)), key=lambda s: int(s["i"]))
        self.plan_steps = {int(s["i"]): s for s in steps}
        # the call before each call of its section, in program order (the plan's linear path)
        self.plan_prev: Dict[int, Optional[int]] = {}
        prev: Dict[Tuple[str, int], Optional[int]] = {}
        for s in steps:
            sec = (str(s.get("section") or "body"), int(s.get("task") or 0))     # a task is a lane of its own
            self.plan_prev[int(s["i"])] = prev.get(sec)
            prev[sec] = int(s["i"])
        # run state
        self.sec = "setup"
        self.t = 0.0                       # the cursor: seconds since the section's start (the body: t0)
        self.at_base = 0.0
        self.last: Optional[_Last] = None
        self.jumped = False
        self.decided: Optional[float] = None
        self.now = 0.0                     # the executor's time (the last step's), for deadline checks
        self.loops: List[int] = []         # the iteration numbers of the loops around the cursor
        self.deadlines: List[Tuple[int, float]] = []        # (slot, expiry)
        self.base = 0.0                    # the section's start on the body's timeline (safe_state: the trip)
        self.driven: Dict[int, int] = {}   # LA pins the program drives: their level
        # result state
        self.cur: Dict[int, Dict[str, Any]] = {}
        self.occ: List[Dict[str, Any]] = []
        self.counts: Dict[int, List[int]] = {}       # i -> [occurrences, faults]
        self.dropped = 0
        self.checks: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
        self.prints: List[Dict[str, Any]] = []
        self.prints_dropped = 0
        self.fault: Optional[Dict[str, Any]] = None
        self.extra_faults: List[Dict[str, Any]] = []
        self.mon_fault = False
        self.value: Any = None
        self.ret_node: Optional[ast.AST] = None
        self.trip: Optional[Tuple[str, float, Optional[int]]] = None   # (reason, time, monitor)
        self.safe_first: Optional[float] = None
        self.safe_ran = False
        self.body_end = 0.0
        self.start_on: Optional[Dict[str, Any]] = None
        self.t0_input = 0.0                # inputs' time of t0 (start_on: the edge)
        self.monitors: List[_Monitor] = []
        self.timers: Dict[Tuple[str, str], _Timer] = {}
        # tasks: the body is cursor 0, each ``with task`` adds one; only one cursor runs at a time (a baton)
        self.cursors: List[_Cursor] = [_Cursor(0)]
        self.active = 0
        self.plan_tasks = {int(t.get("line") or 0): t for t in plan.get("tasks") or [] if isinstance(t, dict)}
        self._cv = threading.Condition()
        self.halt = False
        self.halt_why = "fault"
        self.halt_time = 0.0
        self.error: Optional[BaseException] = None
        self._setup_monitors()
        self._setup_timers()

    # -- arguments and names ---------------------------------------------------------------------------------------

    def _bind(self, args: Mapping[str, Any]) -> None:
        fn = self.prog.fn
        names = [a.arg for a in fn.args.args][1:]
        defaults = list(fn.args.defaults)
        first_default = len(fn.args.args) - len(defaults)
        for k, name in enumerate(names, start=1):
            if name in args:
                self.env[name] = self._from_json(args[name])
            elif k >= first_default:
                self.env[name] = self._const(defaults[k - first_default])
            else:
                raise SequenceSimulationError(f"{fn.name}(): missing the argument {name!r}")

    def _from_json(self, v: Any) -> Any:
        if isinstance(v, dict) and set(v) == {"b64"}:
            return base64.b64decode(v["b64"])
        if isinstance(v, list):
            return [self._from_json(x) for x in v]
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        if isinstance(v, int):
            return float(v)
        return v

    def _const(self, node: ast.AST) -> Any:
        try:
            return self._eval(node, {})
        except _EvalError as exc:
            raise SequenceSimulationError(f"line {node.lineno}: a default the simulation cannot evaluate ({exc})")

    # -- monitors and timers -------------------------------------------------------------------------------------

    def _setup_monitors(self) -> None:
        stmts: Dict[int, ast.Call] = {}
        for st in self.prog.body:
            c = _is_call(st, "monitor") or _is_with(st, "monitor")
            if c is not None:
                stmts[st.lineno] = c
        for pm in self.prog.monitors:
            line = int(pm.get("line") or 0)
            call = stmts.get(line)
            if call is None or not call.args:
                raise SequenceSimulationError(f"line {line}: the simulation cannot find this monitor's condition")
            cond = call.args[0]
            if isinstance(cond, ast.Lambda):
                cond = cond.body
            reads: List[Tuple[ast.Call, str, Any]] = []
            for node in ast.walk(cond):
                pc = self.prog.pod_call(node)
                if pc is None:
                    continue
                if pc[0] == "gpio.read":
                    reads.append((node, "gpio", self._pin_key(self._arg(pc[1][0], 0, "pin"))))   # type: ignore[arg-type]
                elif pc[0] == "adc_read":
                    reads.append((node, "adc", self._src_key(self._arg(pc[1][0], 0, "source"))))  # type: ignore[arg-type]
            name = pm.get("name")
            self.monitors.append(_Monitor(
                m=int(pm.get("m") or 0), line=line, name=name if isinstance(name, str) else None,
                every=float(pm.get("every_us") or 100) * 1e-6, on_fail=str(pm.get("on_fail") or "fault"),
                confirm=int(pm.get("confirm") or 1), cond=cond, reads=sorted(reads, key=lambda r: (r[0].lineno, r[0].col_offset))))

    def _setup_timers(self) -> None:
        for entry in self.plan.get("max_duration") or []:
            reset = entry.get("reset") if isinstance(entry, dict) else None
            if not isinstance(reset, dict):
                continue
            out = _output_of(reset)
            if out is None:
                continue
            (kind, ident), _ = out
            name = {"gpio": f"LA{ident}", "dac": f"dac:{ident}", "rail": f"rail:{ident}"}.get(kind, "current_out")
            self.timers[(kind, ident)] = _Timer(kind=kind, ident=ident, output=name, reset=reset)

    # -- the steps' times ------------------------------------------------------------------------------------------

    def _when(self, i: int) -> Tuple[float, Dict[str, bool]]:
        """When a body call runs, on the timeline from t0, and the plan's flags that held for it."""
        ps = self.plan_steps.get(i, {})
        P = float(ps.get("planned_us") or 0) * 1e-6
        prev = self.plan_prev.get(i)
        flags: Dict[str, bool] = {}
        if self.sec != "body":
            # safe_state and finally: straight from their own start
            if self.last is not None and prev == self.last.i and not self.jumped:
                Pp = float(self.plan_steps[prev].get("planned_us") or 0) * 1e-6
                return max(self.t, self.last.planned + P - Pp), flags
            return max(self.t, P if self.last is None else self.t), flags
        if self.last is None and prev is None and not self.jumped:
            for k in ("chained", "after_edge", "after_decision"):
                if ps.get(k):
                    flags[k] = True
            return max(self.t, P), flags
        if self.last is not None and prev == self.last.i and not self.jumped:
            Pp = float(self.plan_steps[prev].get("planned_us") or 0) * 1e-6
            base = self.last.edge if self.last.edge is not None else self.last.planned
            for k in ("chained", "after_edge", "after_decision"):
                if ps.get(k):
                    flags[k] = True
            return max(self.t, base + P - Pp), flags
        t = self.t
        if self.last is not None and self.last.edge is not None:          # right after a wait
            r = self.last.edge + self.last.react
            if r > t:
                t, flags["after_edge"] = r, True
        if self.decided is not None and self.decided + DECIDE_S > t:
            t, flags["after_decision"] = self.decided + DECIDE_S, True
        return t, flags

    def _decide(self, jump: bool) -> None:
        """A decision (an if, a loop's test, a deadline's expiry); ``jump`` when it leaves the plan's linear path."""
        dec = max(self.t, self.last.planned if self.last is not None else 0.0, self.now)
        self.decided = dec
        self.now = dec
        if jump:
            self.jumped = True

    # -- occurrences ---------------------------------------------------------------------------------------------

    def _enter(self, i: int, entry: Dict[str, Any]) -> None:
        prev = self.cur.get(i)
        if prev is not None:
            if len(self.occ) < OCC_MAX:
                self.occ.append(prev)
            else:
                self.dropped += 1
        c = self.counts.setdefault(i, [0, 0])
        c[0] += 1
        if entry.get("ok") is False:
            c[1] += 1
        self.cur[i] = entry

    def _bulk(self, i: int, n: int, entry_of: Any) -> None:
        """``n`` more occurrences of step ``i`` (a polled read that kept its value); ``entry_of(k)`` builds the k-th."""
        room = max(0, OCC_MAX - len(self.occ))
        for k in range(min(n, room + 1)):
            self._enter(i, entry_of(k))
        rest = n - min(n, room + 1)
        if rest > 0:                         # past the list: counted, the last one kept
            self.dropped += rest
            self.counts[i][0] += rest
            self.cur[i] = entry_of(n - 1)

    def _entry(self, i: int, planned: Optional[float], flags: Mapping[str, bool], **more: Any) -> Dict[str, Any]:
        ps = self.plan_steps.get(i, {})
        e: Dict[str, Any] = {"i": i, "line": int(ps.get("line") or 0) + self.offset}
        if self.flowprog and self.sec == "body" and planned is not None:
            anchor = planned - float(ps.get("planned_us") or 0) * 1e-6
            if abs(anchor) > 5e-7:
                e["anchor_us"] = _us(anchor)
        if int(ps.get("loops") or 0):
            e["iter"] = list(self.loops[-int(ps["loops"]):]) if self.loops else [0] * int(ps["loops"])
        e["cmd"] = str(ps.get("cmd") or "")
        e["sec"] = self.sec
        if self.active:
            e["task"] = self.active
        if self.sec != "setup" and planned is not None:
            e["planned_us"] = _us(planned + self.base)
        e["ok"] = True
        e.update(more)
        if self.sec != "setup":
            level = str(ps.get("level") or "best_effort") if self.sec in ("body", "safe_state") else "best_effort"
            e["level"] = level
            if ps.get("resource") and self.sec in ("body", "safe_state"):
                e["resource"] = ps["resource"]
            for k in ("trigger",):
                if ps.get(k):
                    e[k] = True
            for k, v in flags.items():
                if v:
                    e[k] = True
            if ps.get("conflict_with") is not None and self.sec == "body":
                e["conflict_with"] = ps["conflict_with"]
            if level == "best_effort":
                e["unsplit"] = True
        return e

    # -- faults and trips ------------------------------------------------------------------------------------------

    def _fault(self, cat: str, message: str, step: Optional[int], line: int, **more: Any) -> None:
        if self.fault is not None:
            return
        f: Dict[str, Any] = {"cat": cat, "line": line + self.offset if line else 0, "code": "", "message": message}
        if step is not None:
            f["step"] = step
        f.update(more)
        self.fault = f

    def _stop_fault(self, cat: str, message: str, step: Optional[int], line: int, **more: Any) -> None:
        """A fault that stops the section (the body: then safe_state on an emergency or with any_fault, and finally)."""
        self._fault(cat, message, step, line, **more)
        if self.sec == "body":
            raise _Stop("fault")

    def _trip(self, reason: str, at: float, monitor: Optional[int] = None) -> None:
        if self.sec != "body" or self.trip is not None:
            return
        self.trip = (reason, at, monitor)

    # -- background: monitors, timers, the run's timeout ---------------------------------------------------------

    def _background(self, until: float, *, paused: bool = False, inclusive: bool = False) -> None:
        """Run what the pod does between the steps up to ``until`` (seconds from t0): monitor samples due before it,
        ``max_duration`` expiries at or before it, the run's timeout. A trip stops the body (``_Stop``)."""
        if self.sec != "body":
            return
        while True:
            nxt, what = math.inf, None
            for tm in self.timers.values():
                if tm.active and tm.expiry < nxt:
                    nxt, what = tm.expiry, tm
            if self.timeout < nxt:
                nxt, what = self.timeout, "timeout"
            mon_t = math.inf
            if not paused:
                for m in self.monitors:
                    if m.on and m.due <= m.end and m.due < mon_t:
                        mon_t = m.due
            if mon_t < nxt and (mon_t < until or (inclusive and mon_t <= until)):
                self._sample_until(min(until, nxt), inclusive)
                continue
            if nxt <= until and what is not None:
                if what == "timeout":
                    self.now = self.timeout
                    self._fault("timeout", _MSG["timeout"], None, 0)
                    self._trip("timeout", self.timeout)
                    raise _Stop("trip")
                tm = what                                      # type: ignore[assignment]
                tm.active = False
                tm.expired = True
                tm.reset_at = tm.expiry
                self.now = tm.expiry
                self._fault("max_duration", _MSG["max_duration"], tm.step, tm.line - self.offset)
                self._trip("max_duration", tm.expiry)
                raise _Stop("trip")
            return

    def _read_input(self, kind: str, key: Any, t: float, node: Optional[ast.AST] = None) -> float:
        if kind == "gpio" and key[0] == "la" and key[1] in self.driven:
            return float(self.driven[key[1]])
        if not self.inputs.has(key):
            where = f"line {node.lineno}: " if node is not None and hasattr(node, "lineno") else ""
            name = f"LA{key[1]}" if key[0] == "la" else key[1]
            what = "the pin" if kind == "gpio" else "the source"
            raise SequenceSimulationError(
                f"{where}the program reads {what} {name} but inputs has no entry for it: add inputs={{{name!r}: ...}} "
                f"(a number, or a list of (time, value) points)")
        v = self.inputs.value(key, t + self.t0_input)
        return (1.0 if v else 0.0) if kind == "gpio" else v

    def _sample_until(self, limit: float, inclusive: bool) -> None:
        """Take the monitors' samples due before ``limit`` (in time order), in bulk where the inputs keep still."""
        while True:
            m = min((m for m in self.monitors if m.on and m.due <= m.end), key=lambda m: m.due, default=None)
            if m is None or not (m.due < limit or (inclusive and m.due <= limit)):
                return
            t = m.due
            vals = [self._read_input(kind, key, t, node) for node, kind, key in m.reads]
            try:
                ok = self._truthy(self._eval(m.cond, {id(node): v for (node, _, _), v in zip(m.reads, vals)}))
            except _EvalError:
                ok = False
            # how many samples in a row see the same inputs: up to the next change, the limit or the scope's end
            stop = min(self.inputs.next_change(t + self.t0_input) - self.t0_input, limit, m.end + 1e-12)
            if inclusive:
                stop = min(stop, limit + 1e-12)
            n = 1
            if ok or m.tripped:
                n = max(1, int(math.ceil((stop - t) / m.every - 1e-9)))
            self._samples(m, t, n, ok, vals)
            if not ok and not m.tripped and m.run >= m.confirm:
                self._mon_trip(m, t, vals)

    def _samples(self, m: _Monitor, t: float, n: int, ok: bool, vals: List[float]) -> None:
        if m.samples == 0:
            m.vmin, m.vmax = list(vals), list(vals)
        else:
            m.vmin = [min(a, b) for a, b in zip(m.vmin, vals)]
            m.vmax = [max(a, b) for a, b in zip(m.vmax, vals)]
        if m.last is not None:
            gap = t - m.last
            if gap > m.max_gap:
                m.max_gap = gap
            if gap > 2 * m.every + 1e-12:
                m.gaps += 1
        if n > 1 and m.every > m.max_gap:
            m.max_gap = m.every
        m.samples += n
        m.last = t + (n - 1) * m.every
        if ok:
            m.run = 0
        else:
            m.violations += n
            m.run += n
        # on its grid: the next sample after the last one taken
        k = math.floor((m.last - m.start) / m.every + 1e-9) + 1 if m.start is not None else 1
        m.due = (m.start or 0.0) + k * m.every

    def _mon_trip(self, m: _Monitor, t: float, vals: List[float]) -> None:
        m.tripped = True
        m.first_violation = t
        m.first_value = list(vals)
        if m.on_fail == "fault":
            self.mon_fault = True
            self.extra_faults.append({"cat": "monitor", "step": None, "line": m.line + self.offset, "code": "",
                                      "monitor": m.m, "message": self._mon_text(m)})
            return
        self.now = t
        self._fault("monitor", _MSG["monitor"], None, m.line, monitor=m.m)
        if m.on_fail == "safe_state":
            self._trip("monitor", t, m.m)
        raise _Stop("trip")

    def _mon_text(self, m: _Monitor) -> str:
        label = f'"{m.name}" ' if m.name else ""
        return f"monitor {label}(line {m.line + self.offset}): its condition was not met"

    def _pause_monitors(self, start: float, end: float) -> None:
        """An edge wait from ``start`` to ``end``: the pod takes no monitor sample meanwhile (it polls the FPGA's
        latch); a sample due then is taken when the wait ends."""
        for m in self.monitors:
            if m.on and start <= m.due < end:
                m.due = end

    # -- expressions ---------------------------------------------------------------------------------------------

    @staticmethod
    def _truthy(v: Any) -> bool:
        if isinstance(v, float):
            return v != 0.0
        if v is None:
            return False
        return len(v) != 0 if isinstance(v, (str, bytes, list)) else bool(v)

    def _eval(self, node: ast.AST, reads: Mapping[int, Any]) -> Any:
        """The pod's expression rules: numbers are doubles, comparisons and ``and``/``or``/``not`` give 1 or 0."""
        if id(node) in reads:
            return reads[id(node)]
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, bool):
                return 1.0 if v else 0.0
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, (str, bytes)) or v is None:
                return v
            raise _EvalError(f"a {type(v).__name__} constant")
        if isinstance(node, ast.Name):
            if node.id in self.env:
                return self.env[node.id]
            if node.id in UNITS:
                return float(UNITS[node.id])
            if node.id in ("True", "False"):
                return 1.0 if node.id == "True" else 0.0
            raise _EvalError(f"a name used before it was assigned on this path: {node.id}")
        if isinstance(node, (ast.List, ast.Tuple)):
            return [self._eval(e, reads) for e in node.elts]
        if isinstance(node, ast.UnaryOp):
            a = self._eval(node.operand, reads)
            if isinstance(node.op, ast.Not):
                return 0.0 if self._truthy(a) else 1.0
            if not isinstance(a, float):
                raise _EvalError("a number is needed here")
            if isinstance(node.op, ast.USub):
                return -a
            if isinstance(node.op, ast.UAdd):
                return a
            if isinstance(node.op, ast.Invert):
                return float(~self._whole(a))
        if isinstance(node, ast.BoolOp):
            vals = [self._truthy(self._eval(v, reads)) for v in node.values]   # every operand (an if's top `and` chain is split above)
            return 1.0 if (all(vals) if isinstance(node.op, ast.And) else any(vals)) else 0.0
        if isinstance(node, ast.Compare):
            left = self._eval(node.left, reads)
            for op, right_node in zip(node.ops, node.comparators):
                right = self._eval(right_node, reads)
                if isinstance(op, (ast.Eq, ast.NotEq)):
                    # the pod: numbers by value, text and bytes by content; a list (or a mixed pair) is never equal
                    if isinstance(left, float) and isinstance(right, float):
                        eq = left == right
                    elif type(left) is type(right) and isinstance(left, (str, bytes)):
                        eq = left == right
                    else:
                        eq = False
                    ok = eq if isinstance(op, ast.Eq) else not eq
                else:
                    if not isinstance(left, float) or not isinstance(right, float):
                        raise _EvalError("a number is needed here")
                    ok = {ast.Lt: left < right, ast.LtE: left <= right, ast.Gt: left > right,
                          ast.GtE: left >= right}.get(type(op))                        # type: ignore[call-overload]
                    if ok is None:
                        raise _EvalError("an operator sequences do not have")
                if not ok:
                    return 0.0
                left = right
            return 1.0
        if isinstance(node, ast.BinOp):
            x, y = self._eval(node.left, reads), self._eval(node.right, reads)
            if not isinstance(x, float) or not isinstance(y, float):
                raise _EvalError("a number is needed here")
            op = node.op
            if isinstance(op, ast.Add):
                r = x + y
            elif isinstance(op, ast.Sub):
                r = x - y
            elif isinstance(op, ast.Mult):
                r = x * y
            elif isinstance(op, ast.Div):
                if y == 0.0:
                    raise _EvalError("division by zero")
                r = x / y
            elif isinstance(op, ast.FloorDiv):
                if y == 0.0:
                    raise _EvalError("division by zero")
                r = float(math.floor(x / y))
            elif isinstance(op, ast.Mod):
                if y == 0.0:
                    raise _EvalError("modulo by zero")
                r = x - y * math.floor(x / y)
            elif isinstance(op, ast.Pow):
                try:
                    r = float(x ** y)
                except (OverflowError, ZeroDivisionError):
                    raise _EvalError("the result is not a finite number") from None
                if isinstance(r, complex):
                    raise _EvalError("the power has no real value")
            else:
                a, b = self._whole(x), self._whole(y)
                if isinstance(op, ast.BitAnd):
                    r = float(a & b)
                elif isinstance(op, ast.BitOr):
                    r = float(a | b)
                elif isinstance(op, ast.BitXor):
                    r = float(a ^ b)
                elif isinstance(op, ast.LShift) and 0 <= b <= 63:
                    r = float(a << b)
                elif isinstance(op, ast.RShift) and b >= 0:
                    r = float(a >> min(b, 63))
                else:
                    raise _EvalError("bit operators need whole numbers (shifts 0..63)")
            if not math.isfinite(r):
                raise _EvalError("the result is not a finite number")
            return r
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("abs", "min", "max", "round"):
            vals = [self._eval(a, reads) for a in node.args]
            if not vals or not all(isinstance(v, float) for v in vals):
                raise _EvalError("a number is needed here")
            f = node.func.id
            if f == "abs":
                return abs(vals[0])
            if f == "round":
                if len(vals) == 1:
                    return float(round(vals[0]))
                # the pod's way (seq_eval.c): digits -15..15, scaled and rounded half to even, then scaled back;
                # Python's round(x, n) can differ in the last digit
                digits = vals[1]
                if not -15.0 <= digits <= 15.0:
                    raise _EvalError("round: digits must be -15..15")
                scale = 10.0 ** int(abs(digits))
                if digits >= 0:
                    return float(round(vals[0] * scale)) / scale
                return float(round(vals[0] / scale)) * scale
            return float(min(vals) if f == "min" else max(vals))
        if isinstance(node, ast.IfExp):
            return self._eval(node.body if self._truthy(self._eval(node.test, reads)) else node.orelse, reads)
        raise _EvalError(f"{type(node).__name__} is not part of the sequence language")

    @staticmethod
    def _whole(v: Any) -> int:
        if not isinstance(v, float) or not v.is_integer():
            raise _EvalError("bit operators need whole numbers")
        return int(v)

    def _arg(self, call: ast.Call, pos: int, name: str, default: Any = None) -> Any:
        node = call.args[pos] if len(call.args) > pos else _kw(call, name)
        if node is None:
            return default
        return self._eval(node, {})

    def _pin_key(self, pin: Any) -> Any:
        if isinstance(pin, float) and pin.is_integer():
            pin = int(pin)
        return self.inputs.key(pin)

    def _src_key(self, src: Any) -> Any:
        key = ("sig", str(src))
        if not self.inputs.has(key) and str(src) in self.wiring:
            alt = ("sig", str(self.wiring[str(src)]))
            if self.inputs.has(alt):
                return alt
        return key

    # -- statements ----------------------------------------------------------------------------------------------

    def _block(self, stmts: Iterable[ast.stmt]) -> None:
        for st in stmts:
            self._stmt(st)

    def _stmt(self, st: ast.stmt) -> None:
        if isinstance(st, ast.Pass):
            return
        if isinstance(st, ast.Expr):
            v = st.value
            if isinstance(v, ast.Constant):
                return
            if isinstance(v, ast.Call) and isinstance(v.func, ast.Name):
                f = v.func.id
                if f == "sleep":
                    self.t += float(self._arg_now(v, 0, "seconds", st))
                    return
                if f == "at":
                    self.t = self.at_base + float(self._arg_now(v, 0, "seconds", st))
                    return
                if f == "check":
                    self._check(v)
                    return
                if f == "fail":
                    msg = self._arg(v, 0, "message", "")
                    self._fault("fail", str(msg or ""), None, st.lineno)
                    raise _Stop("fault")
                if f == "monitor":
                    self._monitor_start(st.lineno)
                    return
                if f in ("print", "log"):
                    self._print(v, st)
                    return
                raise SequenceSimulationError(f"line {st.lineno}: {f}() is not something the simulation can run "
                                              f"(calling another function is not modeled)")
            pc = self.prog.pod_call(v)
            if pc is not None and pc[0] == "capture":
                return                                      # a capture step: no samples are modeled, the run goes on
            if pc is not None:
                self._pod_call(v, pc)                      # type: ignore[arg-type]
                return
            self._expr_steps(v)
            return
        if isinstance(st, ast.Assign):
            if len(st.targets) != 1 or not isinstance(st.targets[0], ast.Name):
                raise SequenceSimulationError(f"line {st.lineno}: only `name = expression` is part of the language")
            self.env[st.targets[0].id] = self._value_of(st.value, "set_eval", st.lineno)
            return
        if isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Name):
            node = ast.BinOp(left=ast.Name(id=st.target.id, ctx=ast.Load()), op=st.op, right=st.value)
            ast.copy_location(node, st)
            self.env[st.target.id] = self._value_of(node, "set_eval", st.lineno, reads_of=st.value)
            return
        if isinstance(st, ast.If):
            # `a and b and c` at the top of the condition: the pod branches on each part in
            # order and stops at the first that is false, so the reads of the parts after it do not run
            t = st.test
            chain = isinstance(t, ast.BoolOp) and isinstance(t.op, ast.And) and len(t.values) <= 8
            take = True
            for part in (t.values if chain else [t]):
                c = self._value_of(part, "branch_eval", st.lineno, decision=True)
                take = self._truthy(c)
                self._decide(jump=not take)
                if not take:
                    break
            if take:
                self._block(st.body)
                if st.orelse:
                    self.jumped = True                     # the jump over the else arm
            else:
                self._block(st.orelse)
            return
        if isinstance(st, ast.For):
            self._for(st)
            return
        if isinstance(st, ast.While):
            self._while(st)
            return
        if isinstance(st, ast.Break):
            raise _Break()
        if isinstance(st, ast.Continue):
            raise _Continue()
        if isinstance(st, ast.Return):
            if self.active:                                 # `return` in a task ends the task only
                raise _Stop("return")
            if st.value is not None:
                v = self._value_of(st.value, "set_eval", st.lineno)
                self.value = v if isinstance(v, float) else None
            else:
                self.value = None
            raise _Stop("return")
        if isinstance(st, ast.With):
            dl = _is_with(st, "deadline")
            if dl is not None:
                self._deadline(st, dl)
                return
            tk = _is_with(st, "task")
            if tk is not None:
                self._task_start(st)
                return
            if _is_with(st, "fault_set") is not None:
                raise SequenceSimulationError(f"line {st.lineno}: with fault_set() is not something the simulation "
                                              f"can run (fault sets are not modeled: simulate the program without them)")
            mon = _is_with(st, "monitor")
            if mon is not None:
                self._monitor_start(st.lineno)
                try:
                    self._block(st.body)
                finally:
                    for m in self.monitors:
                        if m.line == st.lineno and m.on:
                            m.end = min(m.end, self.t)
                return
        raise SequenceSimulationError(f"line {st.lineno}: {type(st).__name__} is not something the simulation can run")

    def _arg_now(self, call: ast.Call, pos: int, name: str, st: ast.stmt) -> Any:
        try:
            return self._arg(call, pos, name)
        except _EvalError as exc:
            raise SequenceSimulationError(f"line {st.lineno}: {exc}") from None

    def _reads_in(self, node: ast.AST) -> List[ast.Call]:
        out: Dict[int, List[ast.Call]] = {}
        self.prog._collect(node, out)
        return [n for line in sorted(out) for n in out[line]]

    def _expr_steps(self, node: ast.AST) -> Dict[int, Any]:
        """Run every pod call in an expression as its own step (in the order the pod runs them); their values."""
        vals: Dict[int, Any] = {}
        for call in self._reads_in(node):
            pc = self.prog.pod_call(call)
            vals[id(call)] = self._pod_call(call, pc)               # type: ignore[arg-type]
        return vals

    def _value_of(self, node: ast.AST, err: str, line: int, *, decision: bool = False,
                  reads_of: Optional[ast.AST] = None) -> Any:
        vals = self._expr_steps(reads_of if reads_of is not None else node)
        if decision:
            self._deadline_check()
        try:
            return self._eval(node, vals)
        except _EvalError:
            self._fault("fail", _MSG[err], None, line)
            raise _Stop("fault") from None

    def _print(self, call: ast.Call, st: ast.stmt) -> None:
        """``print(...)`` / ``log(...)``: a line of the result with its time. The values are taken now (a read in them
        runs first, as on the pod); 64 lines are kept, the rest counted."""
        parts = [_print_text(self._value_of(a, "set_eval", st.lineno)) for a in call.args]
        if len(self.prints) >= MAX_PRINTS:
            self.prints_dropped += 1
            return
        line = {"line": st.lineno + self.offset, "sec": "task" if self.active else self.sec}
        if self.active:
            line["task"] = self.active
        line.update({"t_us": _us(self.t), "text": " ".join(parts)[:MAX_PRINT_TEXT]})
        self.prints.append(line)

    def _check(self, call: ast.Call) -> None:
        msg = self._arg(call, 1, "message", "") if (len(call.args) > 1 or _kw(call, "message")) else ""
        key = (call.lineno, call.col_offset, getattr(call, "_nth", 0))
        if not call.args:
            raise SequenceSimulationError(f"line {call.lineno}: check() needs a condition")
        vals = self._expr_steps(call.args[0])
        try:
            ok = self._truthy(self._eval(call.args[0], vals))
        except _EvalError:
            self.checks[key] = {"line": call.lineno + self.offset, "ok": False, "message": str(msg or "")}
            self._fault("check", _MSG["check_eval"], None, call.lineno)
            raise _Stop("fault") from None
        self.checks[key] = {"line": call.lineno + self.offset, "ok": ok, "message": str(msg or "")}
        if not ok:
            # the failed check is the one fault (an `expect`, made from the check list): no second one here
            raise _Stop("fault")

    # -- flow ----------------------------------------------------------------------------------------------------

    def _range(self, st: ast.For) -> range:
        it = st.iter
        if not (isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range"):
            raise SequenceSimulationError(f"line {st.lineno}: a for loop goes over range(...)")
        try:
            vals = [self._eval(a, {}) for a in it.args]
        except _EvalError as exc:
            raise SequenceSimulationError(f"line {st.lineno}: {exc}") from None
        if not vals or len(vals) > 3 or any(v != v or abs(v) == float("inf") or not float(v).is_integer() for v in vals) \
                or (len(vals) == 3 and vals[2] == 0):
            raise SequenceSimulationError(
                f"line {st.lineno}: range() needs whole numbers known before the run, and a step other than 0")
        return range(*[int(v) for v in vals])

    def _for(self, st: ast.For) -> None:
        if not isinstance(st.target, ast.Name):
            raise SequenceSimulationError(f"line {st.lineno}: a for loop needs one name")
        rng = self._range(st)
        if len(rng) == 0:
            self._decide(jump=True)
            return
        self.loops.append(0)
        try:
            for k, v in enumerate(rng):
                self.loops[-1] = k
                self.env[st.target.id] = float(v)
                try:
                    self._block(st.body)
                except _Continue:
                    self.jumped = True
                except _Break:
                    self.jumped = True
                    break
                self._deadline_check()
                self._decide(jump=k + 1 < len(rng))      # the loop's end: back (a jump) or on
        finally:
            self.loops.pop()

    def _while(self, st: ast.While) -> None:
        if not self.deadlines:
            raise SequenceSimulationError(f"line {st.lineno}: while runs only inside `with deadline(...)`")
        self.loops.append(0)
        k = 0
        try:
            while True:
                self.loops[-1] = k
                c = self._value_of(st.test, "branch_eval", st.lineno, decision=True)
                if not self._truthy(c):
                    self._decide(jump=True)
                    break
                self._decide(jump=False)
                try:
                    self._block(st.body)
                except _Continue:
                    pass
                except _Break:
                    self.jumped = True
                    break
                self._deadline_check()
                self._decide(jump=True)                   # the loop's end: back to its test
                k += 1
        finally:
            self.loops.pop()

    def _deadline_check(self) -> None:
        """At a decision or a step: a deadline that ran out ends its block (the outermost one that ran out)."""
        for slot, exp in self.deadlines:
            if self.now >= exp - 1e-12:
                raise _Expired(slot, self.now)

    def _deadline(self, st: ast.With, call: ast.Call) -> None:
        f = self.prog.flow_at(st.lineno, "deadline", getattr(st, "_nth", 0), wait_for=False)
        if f is None:
            raise SequenceSimulationError(f"line {st.lineno}: the plan has no deadline here")
        i = int(f["i"])
        T = float(f.get("timeout_us") or 0) * 1e-6
        fault = bool(f.get("fault"))
        start = self.t
        slot = len(self.deadlines)
        self.deadlines.append((slot, start + T))
        expired = False
        try:
            self._block(st.body)
        except _Expired as exc:
            if exc.slot != slot:
                raise
            expired = True
            self.t = max(self.t, exc.now)
            self._decide(jump=True)
        finally:
            self.deadlines = [d for d in self.deadlines if d[0] != slot]
        end = self.t if not expired else self.now
        entry = self._flow_entry(i, "deadline", ok=not (expired and fault), waited=end - start, expired=expired)
        self._enter(i, entry)
        if expired and fault:
            self._stop_fault("deadline", _MSG["deadline"], i, st.lineno)

    def _flow_entry(self, i: int, cmd: str, *, ok: bool, waited: float, expired: bool,
                    measured: Optional[float] = None) -> Dict[str, Any]:
        line = next((int(f.get("line") or 0) for f in self.prog.flow if int(f["i"]) == i), 0)
        e: Dict[str, Any] = {"i": i, "line": line + self.offset}
        if self.loops:
            e["iter"] = list(self.loops)
        if self.active:
            e["task"] = self.active
        e.update({"cmd": cmd, "sec": "body", "ok": ok, "waited_us": _us(max(0.0, waited)), "expired": expired})
        if measured is not None:
            e["measured_us"] = _us(measured)
        return e

    # -- the pod's calls ------------------------------------------------------------------------------------------

    def _pod_call(self, node: ast.Call, pc: Tuple[str, List[ast.Call]]) -> Any:
        name, calls = pc
        if name == "wait_for" and self.prog.polled(node):
            return self._poll_wait(node)
        ps = self.prog.step_of.get(id(node))
        if ps is None:
            raise SequenceSimulationError(f"line {node.lineno}: the plan has no step for {name}")
        i = int(ps["i"])
        if self.sec == "body":
            self._deadline_check()
        if self.sec == "setup":
            planned, flags = None, {}
        else:
            planned, flags = self._when(i)
            if self.sec == "body":
                self._yield(planned)
                self._background(planned)
                self.now = max(self.now, planned)
                self._deadline_check()
        if name in ("wait_for", "uart.wait_for", "can.wait_for"):
            return self._wait(node, name, calls, i, planned, flags)
        value: Any = None
        more: Dict[str, Any] = {}
        builtin = str(ps.get("builtin") or name)
        t = planned or 0.0
        if builtin == "gpio.read":
            key = self._pin_key(self._arg(calls[0], 0, "pin"))
            value = self._read_input("gpio", key, t, node)
            more["data"] = {"value": _jnum(value)}
        elif builtin == "adc_read":
            key = self._src_key(self._arg(calls[0], 0, "source"))
            value = self._read_input("adc", key, t, node)
            more["data"] = {"value": _jnum(value)}
        else:
            ret = self._returns(builtin)
            if ret == "reply":
                value = 1.0
                more["data"] = self._reply(builtin)
            # dynamic arguments: evaluated now (a failure is the pod's arg_eval fault)
            for c in calls:
                for a in list(c.args) + [k.value for k in c.keywords]:
                    try:
                        self._eval(a, {})
                    except _EvalError:
                        self._enter(i, {**self._entry(i, planned, flags), "ok": False})
                        self._stop_fault("fail", _MSG["arg_eval"], i, node.lineno)
            self._outputs(builtin, ps, t)
        self._enter(i, self._entry(i, planned, flags, **more))
        if self.sec == "safe_state" and self.safe_first is None:
            self.safe_first = t + self.base
        if self.sec != "setup":
            self.last = _Last(i, t)
            self.t = t
            self.jumped = False
            self.decided = None
        return value

    def _returns(self, builtin: str) -> str:
        from .builtins import table

        b = table().get(builtin)
        return b.returns if b is not None else "none"

    def _reply(self, builtin: str) -> Any:
        r = self.replies.get(builtin, {})
        if isinstance(r, list):
            n = self._reply_n.get(builtin, 0)
            self._reply_n[builtin] = n + 1
            return r[min(n, len(r) - 1)] if r else {}
        return r

    def _outputs(self, builtin: str, ps: Mapping[str, Any], t: float) -> None:
        """What a body write changes that the model follows: the pins it drives (reads of them answer with the
        level) and the ``max_duration`` timers."""
        req = ps.get("request") if isinstance(ps.get("request"), dict) else {}
        if req.get("cmd") == "gpio" and isinstance(req.get("la"), int) and not req.get("trigger"):
            mode, lvl = req.get("mode"), req.get("level")
            la = int(req["la"])
            if mode == "output" and isinstance(lvl, int):
                self.driven[la] = 1 if lvl else 0
            elif mode == "open_drain" and isinstance(lvl, int) and not lvl:
                self.driven[la] = 0
            elif mode in ("off", "input") or (mode == "open_drain"):
                self.driven.pop(la, None)
        if self.sec != "body":
            return
        out = _output_of(req)
        if out is None or out[0] not in self.timers:
            return
        tm = self.timers[out[0]]
        md = ps.get("max_duration_us")
        if md:
            tm.active, tm.ever, tm.set_at, tm.step = True, True, t, int(ps["i"])
            tm.line = int(ps.get("line") or 0) + self.offset
            tm.limit = float(md) * 1e-6
            tm.expiry = t + tm.limit
        elif out[1] and tm.active:
            tm.active = False
            tm.reset_at = t

    # -- waits -----------------------------------------------------------------------------------------------------

    def _wait(self, node: ast.Call, name: str, calls: List[ast.Call], i: int, W: Optional[float],
              flags: Mapping[str, bool]) -> None:
        ps = self.plan_steps[i]
        w = ps.get("wait") if isinstance(ps.get("wait"), dict) else {}
        T = float(w.get("timeout_us") or 0) * 1e-6
        W = W or 0.0
        call = calls[-1]
        edge_t: Optional[float] = None
        extra: Dict[str, Any] = {}
        react = REACT_S
        if name == "wait_for":
            first = call.args[0] if call.args else None
            if isinstance(first, ast.Call) and isinstance(first.func, ast.Name) and first.func.id in ("rising", "falling", "edge"):
                kind = first.func.id
                pin = self._arg(first, 0, "pin")
            else:
                pin = self._arg(call, 0, "pin")
                kind = str(self._arg(call, 1, "edge", "rising") or "rising")
            key = self._pin_key(pin)
            if not self.inputs.has(key):
                raise SequenceSimulationError(
                    f"line {node.lineno}: the program waits for an edge on {pin!r} but inputs has no entry for it: add "
                    f"inputs={{{pin!r}: [(time, level), ...]}} (a number for a pin that never changes)")
            if T > SLOW_WAIT_OVER_S:
                react += SLOW_WAIT_S
            e = self.inputs.edge(key, kind, W + self.t0_input, W + T + self.t0_input)
            edge_t = None if e is None else e - self.t0_input
            extra = {"la": int(w.get("la") or key[1]), "edge": kind}
            end = edge_t if edge_t is not None else W + T
            # the pod takes no monitor sample during an edge wait; the timers and the timeout run on
            bg = [(W, False, False), (end, True, True)]
            msg = f"bp.wait_for: no {'rising or falling' if kind == 'edge' else kind} edge on LA{extra['la']} within " \
                  f"{int(round(T * 1e6))} us"
            cmd = "wait_for"
        elif name == "uart.wait_for":
            pattern = self._arg(call, 0, "pattern")
            pattern = pattern if isinstance(pattern, bytes) else str(pattern).encode("utf-8")
            if self.inputs.uart is None:
                raise SequenceSimulationError(
                    f"line {node.lineno}: the program waits for UART bytes but inputs has no 'uart' entry: add "
                    f"inputs={{'uart': [(time, b'...'), ...]}} (an empty list when nothing comes)")
            buf = b""
            for t_in, data in self.inputs.uart:
                t = t_in - self.t0_input
                if t < W - 1e-12:
                    continue                                 # before the wait: the FIFO was emptied
                if t > W + T + 1e-12:
                    break
                buf += data
                if pattern in buf:
                    edge_t = t
                    break
            extra = {"la": int(w["la"]) if isinstance(w.get("la"), int) and 0 < w["la"] <= 14 else None, "edge": "uart"}
            if extra["la"] is None:
                del extra["la"]
            bg = [(edge_t if edge_t is not None else W + T, False, True)]
            msg, cmd = _MSG["uart_timeout"], "uart.wait_for"
        else:
            fid = int(self._arg(call, 0, "id"))
            data = self._arg(call, 2, "data", b"") or b""
            ext = self._truthy(self._arg(call, 3, "ext", 0.0) or 0.0)
            if self.inputs.can is None:
                raise SequenceSimulationError(
                    f"line {node.lineno}: the program waits for a CAN frame but inputs has no 'can' entry: add "
                    f"inputs={{'can': [(time, id, data), ...]}} (an empty list when nothing comes)")
            for t_in, cid, cdata, cext in self.inputs.can:
                t = t_in - self.t0_input
                if t < W - 1e-12:
                    continue                                 # received before the wait: dropped
                if t > W + T + 1e-12:
                    break
                if cid == fid and cext == ext and cdata.startswith(bytes(data)):
                    edge_t = t
                    break
            extra = {"edge": "can"}
            bg = [(edge_t if edge_t is not None else W + T, False, True)]
            msg, cmd = _MSG["can_timeout"], "can.wait_for"
        line = int(ps.get("line") or 0) + self.offset
        entry: Dict[str, Any] = {"i": i, "line": line}
        if self.flowprog:
            anchor = W - float(ps.get("planned_us") or 0) * 1e-6
            if abs(anchor) > 5e-7:
                entry["anchor_us"] = _us(anchor)
        if int(ps.get("loops") or 0):
            entry["iter"] = list(self.loops[-int(ps["loops"]):])
        entry.update({"cmd": cmd, "sec": "body", "planned_us": _us(W)})
        if self.active:
            entry["task"] = self.active
        entry.update(extra)
        entry["timeout_us"] = int(round(T * 1e6))
        for k, v in flags.items():
            if v:
                entry[k] = True
        end = edge_t if edge_t is not None else W + T
        try:
            for until, paused, inclusive in bg:
                if paused:
                    self._pause_monitors(W, until)
                self._background(until, paused=paused, inclusive=inclusive)
        except _Stop:
            # a trip (max_duration, the run's timeout) during the wait ends it unmet
            entry.update({"issued_us": _us(W), "end_us": _us(self.now), "ok": False})
            self._enter(i, entry)
            raise
        entry.update({"issued_us": _us(W), "end_us": _us(end), "ok": edge_t is not None})
        if edge_t is not None:
            entry.update({"measured_us": _us(edge_t), "waited_us": _us(edge_t - W)})
        self._enter(i, entry)
        self.now = max(self.now, end)
        self._yield(end)                            # parked until its edge (or its timeout): the others run meanwhile
        if edge_t is None:
            self._stop_fault("wait_timeout", msg, i, int(ps.get("line") or 0))
        self.last = _Last(i, W, edge_t, react)
        self.at_base = edge_t                       # at() after a wait counts from its edge
        self.t = edge_t
        self.jumped = False
        self.decided = None

    def _poll_wait(self, node: ast.Call) -> float:
        """``bp.wait_for(condition, timeout=, every=)``: the condition read every ``every`` until it holds."""
        f = self.prog.flow_at(node.lineno, "deadline", getattr(node, "_nth", 0), wait_for=True)
        if f is None:
            raise SequenceSimulationError(f"line {node.lineno}: the plan has no polled wait here")
        i = int(f["i"])
        T = float(f.get("timeout_us") or 0) * 1e-6
        cond = node.args[0]
        reads = self._reads_in(cond)
        every_node = _kw(node, "every")
        if every_node is not None:
            every = float(self._eval(every_node, {}))
        else:
            adc = any((self.prog.pod_call(r) or ("",))[0] == "adc_read" for r in reads)
            every = POLL_EVERY_ADC_S if adc else POLL_EVERY_S
        start = self.t
        deadline = start + T
        met_at: Optional[float] = None
        while True:
            vals = self._expr_steps(cond)
            t_read = self.last.planned if self.last is not None else self.t
            try:
                ok = self._truthy(self._eval(cond, vals))
            except _EvalError:
                self._fault("fail", _MSG["branch_eval"], None, node.lineno)
                raise _Stop("fault") from None
            self.now = max(self.now, t_read)
            if ok:
                met_at = t_read
                self._decide(jump=True)                    # met: out of the wait's loop
                break
            if self.now >= deadline - 1e-12:
                break
            # not met: the next read after `every`, at least 20 us after this decision (the pod's decision rule)
            self._decide(jump=False)
            step = max(every, DECIDE_S)
            nxt = t_read + step
            # the inputs keep still until the next change: the reads until then are all false, in bulk
            change = self.inputs.next_change(t_read + self.t0_input) - self.t0_input
            bg = min([m.due for m in self.monitors if m.on and m.due <= m.end] + [math.inf])
            limit = min(change, deadline, bg) if self.sec == "body" else min(change, deadline)
            limit = min(limit, self._others_next())
            n_skip = int(math.floor((limit - nxt) / step - 1e-9)) if limit > nxt and limit < math.inf else 0
            if n_skip > 0 and reads:
                t_last = nxt + (n_skip - 1) * step
                for r in reads:
                    ps = self.prog.step_of[id(r)]
                    ri = int(ps["i"])
                    template = self.cur.get(ri, {})

                    def make(k: int, ri: int = ri, template: Dict[str, Any] = template) -> Dict[str, Any]:
                        e = dict(template)
                        tk = nxt + k * step
                        e["planned_us"] = _us(tk + self.base)
                        if self.flowprog:
                            anchor = tk - float(self.plan_steps[ri].get("planned_us") or 0) * 1e-6
                            if abs(anchor) > 5e-7:
                                e["anchor_us"] = _us(anchor)
                            else:
                                e.pop("anchor_us", None)
                        return e
                    self._bulk(ri, n_skip, make)
                self.last = _Last(self.last.i if self.last else -1, t_last)
                self.now = t_last
                nxt = t_last + step
            self.t = nxt
            self.jumped = True
            self.decided = None
        expired = met_at is None
        end = met_at if met_at is not None else self.now
        entry = self._flow_entry(i, "wait_for", ok=not expired, waited=end - start, expired=expired, measured=met_at)
        self._enter(i, entry)
        if expired:
            self._stop_fault("wait_timeout", _MSG["wait_poll"], i, node.lineno)
        self.t = end
        return 1.0

    # -- tasks -----------------------------------------------------------------------------------------------------
    #
    # Each cursor runs the same tree-walking code on its own thread, but only one at a time: the baton (``active``)
    # passes at every step to the cursor whose next step is due first (ties: the body, then the tasks in source
    # order), as the pod's executor picks the item due first. The cursor's own fields are swapped on a switch.

    def _task_start(self, st: ast.With) -> None:
        pt = self.plan_tasks.get(st.lineno)
        call = st.items[0].context_expr
        name_node = _kw(call, "name") if isinstance(call, ast.Call) else None          # type: ignore[arg-type]
        join_node = _kw(call, "join") if isinstance(call, ast.Call) else None          # type: ignore[arg-type]
        name = pt.get("name") if pt is not None else (name_node.value if isinstance(name_node, ast.Constant) else None)
        join = bool(pt.get("join")) if pt is not None else (isinstance(join_node, ast.Constant) and bool(join_node.value))
        c = _Cursor(len(self.cursors), name if isinstance(name, str) else None, st.lineno + self.offset, join,
                    st.body, start=self.t)
        c.saved = {"t": self.t, "at_base": self.t, "last": None, "jumped": False, "decided": None, "now": self.t,
                   "loops": [], "deadlines": []}
        self.cursors.append(c)
        c.thread = threading.Thread(target=self._task_main, args=(c,), daemon=True)
        c.thread.start()

    def _pick(self) -> _Cursor:
        """The cursor due first among those that can run: a joining body counts as due last."""
        best: Optional[Tuple[Tuple[float, int], _Cursor]] = None
        for c in self.cursors:
            if c.status == "ready":
                key = (c.next_t, c.idx)
            elif c.status == "joining":
                key = (math.inf, c.idx)
            else:
                continue
            if best is None or key < best[0]:
                best = (key, c)
        assert best is not None
        return best[1]

    def _others_next(self) -> float:
        """The earliest time another cursor's next step may run (``inf`` without tasks)."""
        return min((c.next_t for c in self.cursors if c.idx != self.active and c.status == "ready"), default=math.inf)

    def _yield(self, t: float) -> None:
        """The running cursor's next step is due at ``t``: let a cursor that is due first run before it."""
        if len(self.cursors) == 1 or self.sec != "body":
            return
        me = self.cursors[self.active]
        me.next_t = t
        target = self._pick()
        if target is not me:
            self._switch(me, target)

    def _switch(self, me: _Cursor, target: _Cursor) -> None:
        me.saved = {f: getattr(self, f) for f in _CURSOR_FIELDS}
        with self._cv:
            self.active = target.idx
            self._cv.notify_all()
            while self.active != me.idx and not self.halt:
                self._cv.wait()
        self._resume(me)

    def _resume(self, me: _Cursor) -> None:
        for f, v in me.saved.items():
            setattr(self, f, v)
        if self.halt:
            if self.error is not None and me.idx == 0:
                raise self.error
            if me.idx == 0:
                self.active = 0
                self.now = max(self.now, self.halt_time)
                raise _Stop(self.halt_why)
            raise _Cancel()

    def _hand_over(self) -> None:
        """A task ended: the baton goes to the cursor due next."""
        with self._cv:
            self.active = self._pick().idx
            self._cv.notify_all()

    def _halt_all(self, why: str, failed: Optional[_Cursor] = None) -> None:
        """A fault (or a trip) in a cursor stops every cursor; the one that faulted is ``failed``, the others are cancelled
        at the time of the fault."""
        at = self.now
        for c in self.cursors:
            if c is failed:
                c.status = "failed"
            elif c.status in ("ready", "joining"):
                c.status = "cancelled"
            else:
                continue
            c.end = at if c.end is None else c.end
        with self._cv:
            self.halt, self.halt_why, self.halt_time = True, why, at
            self._cv.notify_all()

    def _task_main(self, c: _Cursor) -> None:
        with self._cv:
            while self.active != c.idx and not self.halt:
                self._cv.wait()
        try:
            self._resume(c)
            try:
                self._block(c.stmts)
            except _Stop as exc:
                if exc.why != "return":
                    raise
            self._yield(max(self.t, self.now))      # the task ends there (its last sleep counts): the body may end first
            why = None
        except _Cancel:
            return
        except _Stop as exc:
            why = exc.why
        except (_Break, _Continue):
            self.error = SequenceSimulationError("break or continue outside a loop")
            why = "error"
        except _Expired:
            self.error = SequenceSimulationError("a deadline expired outside its block (please report this)")
            why = "error"
        except BaseException as exc:            # an input the program needs and inputs lacks, ...
            self.error = exc
            why = "error"
        if why in (None, "return"):
            c.status, c.end = "done", max(self.t, self.now)
            self._hand_over()
        elif why == "error":
            self._halt_all("fault", failed=c)
        else:
            self._halt_all(why, failed=c if why == "fault" else None)

    def _end_body(self) -> None:
        """The body ended without a fault: tasks due before its end run, tasks without ``join=True`` are cancelled
        there, and the end waits for the ones with it."""
        if len(self.cursors) == 1:
            return
        me = self.cursors[0]
        end = max(self.t, self.now)
        self._yield(end)
        for c in self.cursors[1:]:
            if c.status == "ready" and not c.join:
                c.status, c.end = "cancelled", end
        me.status = "joining"
        try:
            self._yield(math.inf)
        finally:
            me.status = "ready"
        done = [c.end for c in self.cursors[1:] if c.end is not None and c.status == "done"]
        self.t = max([end] + done)
        self.now = max(self.now, self.t)

    def _shutdown(self) -> None:
        """Release the tasks' threads (cancelled ones wait for the baton) and wait for them."""
        with self._cv:
            self.halt = True
            self._cv.notify_all()
        for c in self.cursors[1:]:
            if c.thread is not None:
                c.thread.join(timeout=5.0)

    # -- monitors --------------------------------------------------------------------------------------------------

    def _monitor_start(self, line: int) -> None:
        for m in self.monitors:
            if m.line == line and not m.on and m.start is None:
                m.on = True
                m.start = m.due = self.t

    # -- sections --------------------------------------------------------------------------------------------------

    def _section(self, sec: str, stmts: List[ast.stmt], base: float) -> Optional[str]:
        self.sec, self.base = sec, base
        self.t, self.at_base, self.now = 0.0, 0.0, 0.0
        self.last, self.jumped, self.decided = None, False, None
        self.loops, self.deadlines = [], []
        try:
            try:
                self._block(stmts)
                if sec == "body":
                    self._end_body()
            except _Stop as exc:
                if sec == "body" and exc.why == "return":
                    self._end_body()
                else:
                    raise
        except _Stop as exc:
            if sec == "body" and exc.why in ("fault", "trip") and len(self.cursors) > 1 and not self.halt:
                self._halt_all(exc.why)
            return exc.why
        except (_Break, _Continue):
            raise SequenceSimulationError("break or continue outside a loop")
        except _Expired:
            raise SequenceSimulationError("a deadline expired outside its block (please report this)")
        return None

    def run(self) -> Dict[str, Any]:
        try:
            return self._run()
        finally:
            self._shutdown()

    def _run(self) -> Dict[str, Any]:
        stop = self._section("setup", self.prog.setup, 0.0)
        body_ran = False
        if stop != "fault":
            stop = self._start_on()
            if stop is None:
                body_ran = True
                stop = self._section("body", self.prog.body, 0.0)
                if stop is None or stop == "return":
                    # the body holds to its end (a last sleep), the monitors and timers run until then
                    try:
                        self._background(self.t)
                    except _Stop as exc:
                        stop = exc.why
                self.body_end = self.now if stop in ("fault", "trip") else max(self.t, self.now)
        for m in self.monitors:
            if m.on:
                m.on = False
                m.end = min(m.end, self.body_end)
        safe = body_ran and self.prog.safe and (self.trip is not None or (
            self.options.get("safe_state_on") == "any_fault" and self.fault is not None))
        if safe and self.trip is None and self.fault is not None:
            self.trip = ("fault", self.body_end, None)
        fin_base = self.body_end
        if safe:
            self.safe_ran = True
            self._section("safe_state", self.prog.safe, self.trip[1])         # type: ignore[index]
            fin_base = self.trip[1] + self.t                                    # type: ignore[index]
        self._section("finally", self.prog.final, fin_base)
        run_end = fin_base + self.t
        for tm in self.timers.values():
            if tm.active:
                tm.active, tm.at_end, tm.reset_at = False, True, run_end
        return self._result()

    def _start_on(self) -> Optional[str]:
        so = self.options.get("start_on")
        if not isinstance(so, dict):
            return None
        kind = str(so.get("edge") or "rising")
        timeout = float(self.options.get("start_timeout_ms") or 10000) / 1000.0
        key = self._pin_key(so.get("la"))
        name = so.get("la")
        if not self.inputs.has(key):
            raise SequenceSimulationError(f"start_on waits for an edge on {name!r} but inputs has no entry for it")
        e = self.inputs.edge(key, kind, 0.0, timeout)
        la = key[1] if key[0] == "la" else 0
        self.start_on = {"la": la, "edge": kind, "timeout_us": int(round(timeout * 1e6)), "seen": e is not None}
        if e is None:
            self.sec = "body"
            self._fault("start_timeout", f"start_on: no {'rising or falling' if kind == 'edge' else kind} edge on "
                                         f"LA{la} within {int(round(timeout * 1e6))} us", None, 0)
            return "fault"
        self.start_on["waited_us"] = _us(e)
        self.t0_input = e
        return None

    # -- the result ----------------------------------------------------------------------------------------------

    def _result(self) -> Dict[str, Any]:
        steps: List[Dict[str, Any]]
        if self.flowprog:
            steps = list(self.occ) + [self.cur[i] for i in sorted(self.cur)]
        else:
            steps = []
            for i in sorted(self.plan_steps):
                if i in self.cur:
                    steps.append(self.cur[i])
                    continue
                ps = self.plan_steps[i]
                sec = str(ps.get("section") or "body")
                e: Dict[str, Any] = {"i": i, "line": int(ps.get("line") or 0) + self.offset,
                                     "cmd": "wait_for" if ps.get("builtin") == "wait_for" else str(ps.get("cmd") or ""),
                                     "sec": sec}
                if sec != "setup":
                    e["planned_us"] = ps.get("planned_us", 0)
                if ps.get("task"):
                    e["task"] = int(ps["task"])
                e.update({"ok": False, "ran": False})
                steps.append(e)
        failed = self.fault is not None
        doc: Dict[str, Any] = {"ok": not (failed or self.mon_fault), "run_id": 0,
                               "status": "failed" if failed or self.mon_fault else "done", "simulated": True}
        if self.start_on is not None:
            doc["t0_source"] = "start_on"
            doc["start_on"] = self.start_on
        else:
            doc["t0_source"] = "timer"
        doc["value"] = _jnum(self.value) if isinstance(self.value, float) else None
        doc["steps"] = steps
        if self.dropped:
            doc["steps_truncated"] = {"dropped": self.dropped, "per_step": [
                {"i": i, "count": c[0], "faults": c[1]} for i, c in sorted(self.counts.items()) if c[0] >= 2]}
        faults: List[Dict[str, Any]] = []
        if self.fault is not None:
            faults.append(self.fault)
        faults += self.extra_faults
        for m in self.monitors:
            if m.gaps:
                faults.append({"cat": "timing", "line": m.line + self.offset, "code": "", "monitor_gap": True,
                               "message": f"monitor {m.m}: {m.gaps} gaps between samples over 2 x every (the longest "
                                          f"{_jnum(round(m.max_gap * 1e6, 1))} us)"})
        doc["faults"] = faults
        doc["checks"] = [self.checks[k] for k in sorted(self.checks)]
        if self.prints or self.prints_dropped:
            doc["prints"] = self.prints
            doc["prints_dropped"] = self.prints_dropped
        if len(self.cursors) > 1:
            doc["tasks"] = [self._task_json(c) for c in self.cursors[1:]]
        if self.monitors:
            doc["monitors"] = [self._mon_json(m) for m in self.monitors]
        if self.prog.safe:
            if not self.safe_ran or self.trip is None:
                doc["safe_state"] = None
            else:
                reason, at, mon = self.trip
                ss: Dict[str, Any] = {"reason": reason}
                if mon is not None:
                    ss["monitor"] = mon
                ss["trigger_us"] = _us(at)
                ss["first_effect_us"] = _us(self.safe_first) if self.safe_first is not None else None
                if self.safe_first is not None:
                    ss["reaction_us"] = _us(self.safe_first - at)
                ss.update({"ok": True, "failed_steps": 0, "ignored": 0})
                doc["safe_state"] = ss
        if self.timers:
            doc["max_duration"] = [self._md_json(tm) for tm in self.timers.values() if tm.ever]
        return doc

    def _task_json(self, c: _Cursor) -> Dict[str, Any]:
        end = {"done": "done", "failed": "failed"}.get(c.status, "cancelled")
        return {"task": c.idx, "name": c.name, "line": c.line, "start_us": _us(c.start),
                "end_us": _us(c.end if c.end is not None else self.body_end), "end": end}

    def _mon_json(self, m: _Monitor) -> Dict[str, Any]:
        d: Dict[str, Any] = {"m": m.m, "name": m.name, "line": m.line + self.offset, "every_us": _us(m.every),
                             "on_fail": m.on_fail, "confirm": m.confirm,
                             "start_us": _us(m.start) if m.start is not None else None,
                             "end_us": _us(m.end) if m.start is not None and m.end < math.inf else None,
                             "samples": m.samples, "violations": m.violations,
                             "first_violation_us": _us(m.first_violation) if m.first_violation is not None else None}
        if m.first_violation is not None:
            d["first_value"] = [_jnum(v) for v in m.first_value]
        if m.samples:
            d["min"] = [_jnum(v) for v in m.vmin]
            d["max"] = [_jnum(v) for v in m.vmax]
        d.update({"max_gap_us": _us(m.max_gap), "slipped": 0, "max_slip_us": 0, "tripped": m.tripped})
        return d

    def _md_json(self, tm: _Timer) -> Dict[str, Any]:
        return {"i": tm.step, "line": tm.line, "output": tm.output, "limit_us": int(round(tm.limit * 1e6)),
                "set_us": _us(tm.set_at) if tm.set_at is not None else None,
                "reset_us": _us(tm.reset_at) if tm.reset_at is not None else None,
                "expired": tm.expired, "at_run_end": tm.at_end, "reset_ok": True}

