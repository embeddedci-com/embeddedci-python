"""``@on_pod``: a Python function that runs on the pod.

The function's source is sent to the pod, compiled there and run on the pod's own clock. Calling
it runs it (there is no ``.run()``)::

    from embeddedci.benchpod import on_pod
    from embeddedci.benchpod.pod import ms

    @on_pod
    def pulse(bp, width=1 * ms):
        bp.gpio("WAKE").pulse(width)

    def test_pulse(benchpod):
        r = pulse(benchpod)          # compile on the pod, run, apply the fault policy
        r.assert_timing(tol=100e-6)

The body is a strict subset of Python (see the user guide, "Timed sequences"). A compile error
points at your file and line in the pytest report.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import inspect
import json
import re
import textwrap
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union, overload

from ..errors import BenchPodError, FirmwareError, PodBusyError, DeviceBusyError, PodLeaseLostError, TransportError
from . import faults as _faults
from .calls import CallsError, collect as _collect_calls, functions_of, sequence_of
from .engine import load_engine
from .faults import Resolver
from .messages import file_lines, keyword_hint, level_fix, polish, schedule_message
from .names import SequenceWordError, translate
from .measure import CaptureSpec, SequenceCapture, clock_uncertainty, measure_steps, parse_capture
from .result import Plan, SequenceFault, SequenceResult
from .wire import (AUTO, LEVEL_NOT_MET, NO_PROGRAM, RESOURCE_SHARED, SCHEDULE_CONFLICT, WAIT_UNAVAILABLE, SequenceWire, WireCompileError, default_wiring,
                   wiring_used as wire_used, error_name, gate_refusal, program_failure, run_options, timing_failure, wiring_map)

__all__ = ["on_pod", "on_pod_source", "OnPodFunction", "SequenceCompileError", "SequenceScheduleError",
           "SequenceLevelError", "SequenceResourceError", "SequenceSourceError", "CompiledSequence"]


class SequenceCompileError(BenchPodError):
    """The pod (or the sequence engine) could not compile the function. ``filename``, ``line`` and
    ``col`` point into your source (1-based); ``fix`` says what to do instead. The traceback ends at
    that line of your file, so pytest shows it."""

    def __init__(self, message: str, *, filename: str = "<sequence>", line: int = 0, col: int = 0,
                 fix: str = "", code: str = "") -> None:
        text = f"{filename}:{line}:{col}: {message}" if line else f"{filename}: {message}"
        if fix:
            text += f"\n  fix: {fix}"
        super().__init__(text)
        self.message = message
        self.filename = filename
        self.line = line
        self.col = col
        self.fix = fix
        self.code = code


class SequenceScheduleError(SequenceCompileError):
    """Two steps need the same resource at the same time (``BP0110``): two bounded writes closer than
    they take on the FPGA link, a step train that starts while another runs, or a write that would
    hold interrupts off for over 60 us. Nothing ran. A program error at the later step's line, like a
    compile error; ``step`` and ``other`` number the two steps (``-1`` is the ``trigger_out``
    option's pulse), ``resource`` is what they share. ``allow_overlap=True`` runs them anyway."""

    def __init__(self, message: str, *, step: int = -1, other: int = -1, resource: str = "", **kw: Any) -> None:
        super().__init__(message, **kw)
        self.step = step
        self.other = other
        self.resource = resource


class SequenceLevelError(SequenceCompileError):
    """A step would run at a lower timing level than the run requires (``BP0111``): ``require="bounded"``
    and the step's command runs best effort. Nothing ran. A program error at the step's line;
    ``level`` is what the step would run at, ``required`` what the run asked for."""

    def __init__(self, message: str, *, step: int = -1, level: str = "", required: str = "", **kw: Any) -> None:
        super().__init__(message, **kw)
        self.step = step
        self.level = level
        self.required = required


class SequenceResourceError(SequenceCompileError):
    """Two cursors use one resource while both run (``BP0114``, pod firmware 4.1.0 or later): a task and
    the body's later steps, or two tasks, write the same LA pin, or share a bus, a rail, the DAC path. Nothing
    ran. A program error at the later step's line. ``task`` and ``other_task`` name the two cursors (a task's
    ``name=``, or ``"body"``), ``step`` and ``other`` number the steps, ``other_line`` is the other step's line
    and ``resource`` is what they share (``"LA5"``, ``"spi"``, ``"dac_path"``, ...). Move both steps into one
    cursor, or end the task before the other one uses it."""

    def __init__(self, message: str, *, step: int = -1, other: int = -1, resource: str = "", task: str = "",
                 other_task: str = "", other_line: int = 0, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.step = step
        self.other = other
        self.resource = resource
        self.task = task
        self.other_task = other_task
        self.other_line = other_line


class SequenceSourceError(BenchPodError, ValueError):
    """The function's source text is not available (defined at a prompt, in ``exec``, or built at
    run time). Pass the text with :func:`on_pod_source` instead."""


@dataclass
class CompiledSequence:
    """What :meth:`OnPodFunction.check` found: the function's parameters and its step count."""

    params: List[Dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    prog_bytes: int = 0


# -- raising at the user's line ----------------------------------------------------------------

def raise_at(exc: BaseException, filename: str, line: int) -> None:
    """Raise ``exc`` with a traceback frame at ``filename:line``, so pytest and Python show that line
    of the user's file. (A synthetic frame: code that is only a ``raise`` on that line.)"""
    __tracebackhide__ = True
    exc.__suppress_context__ = True       # like `from None`: the report is about the user's line
    code = compile("\n" * max(0, line - 1) + "raise __seq_exc__", filename or "<sequence>", "exec")
    exec(code, {"__seq_exc__": exc})


# -- the source ------------------------------------------------------------------------------

def _line_starts(text: str) -> List[int]:
    starts = [0]
    for i, ch in enumerate(text):
        if ch == "\n":
            starts.append(i + 1)
    return starts


def extract_step_faults(source: str) -> Tuple[str, Dict[int, Dict[str, Any]]]:
    """Step-level fault policy: ``faults={...}`` keywords on calls in the body. The pod's compiler
    does not know them, so they are blanked out of the text sent (same length, so lines and
    columns stay), and returned as ``{line in source: mapping}``. A source that Python cannot parse
    comes back unchanged (the pod reports the syntax error)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, {}
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                skip.update(id(n) for n in ast.walk(d))
    starts = _line_starts(source)
    lines = source.split("\n")

    def off(lineno: int, col: int) -> int:
        return starts[lineno - 1] + len(lines[lineno - 1].encode("utf-8")[:col].decode("utf-8", "ignore"))

    chars = list(source)
    found: Dict[int, Dict[str, Any]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in skip:
            continue
        for kw in node.keywords:
            if kw.arg != "faults":
                continue
            try:
                value = ast.literal_eval(kw.value)
                if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
                    raise ValueError
            except ValueError:
                raise SequenceCompileError(
                    "faults= on a step must be a literal dict", line=kw.value.lineno,
                    col=kw.value.col_offset + 1, fix='write it like faults={"bus": "ignore"}') from None
            end = off(kw.value.end_lineno, kw.value.end_col_offset)  # type: ignore[arg-type]
            start = _kw_start(source, off(kw.value.lineno, kw.value.col_offset))
            found.setdefault(node.lineno, {}).update(value)
            _blank(chars, source, start, end)
    return "".join(chars), found


_TOL_UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9}


def _tol_value(node: ast.AST) -> float:
    """A tolerance expression: numbers, the time units (``50 * us``) and ``+ - * /``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id in _TOL_UNITS:
        return _TOL_UNITS[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _tol_value(node.operand)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
        a, b = _tol_value(node.left), _tol_value(node.right)
        return {ast.Add: a + b, ast.Sub: a - b, ast.Mult: a * b, ast.Div: a / b if b else float("inf")}[type(node.op)]
    raise ValueError("not a constant time")


def extract_sleep_tols(source: str) -> Tuple[str, Dict[int, float]]:
    """``sleep(1 * ms, tol=50 * us)``: the tolerance of the step after the sleep. The pod's compiler
    does not take ``tol=`` yet, so it is blanked out of the text sent (same length, lines and columns
    stay) and returned as ``{line of the sleep: seconds}``. A source Python cannot parse comes back
    unchanged (the pod reports the syntax error)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, {}
    starts = _line_starts(source)
    lines = source.split("\n")

    def off(lineno: int, col: int) -> int:
        return starts[lineno - 1] + len(lines[lineno - 1].encode("utf-8")[:col].decode("utf-8", "ignore"))

    chars = list(source)
    found: Dict[int, float] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sleep"):
            continue
        for kw in node.keywords:
            if kw.arg != "tol":
                continue
            try:
                tol = _tol_value(kw.value)
                if not 0 <= tol < 1e6:
                    raise ValueError
            except ValueError:
                raise SequenceCompileError(
                    "tol= on sleep() must be a constant time", line=kw.value.lineno, col=kw.value.col_offset + 1,
                    fix="write it like sleep(1 * ms, tol=50 * us)") from None
            end = off(kw.value.end_lineno, kw.value.end_col_offset)  # type: ignore[arg-type]
            start = _kw_start(source, off(kw.value.lineno, kw.value.col_offset))
            found[node.lineno] = tol
            _blank(chars, source, start, end)
    return "".join(chars), found


def _kw_start(source: str, value_start: int) -> int:
    """Where ``faults=`` begins, given where its value does."""
    i = value_start - 1
    while i >= 0 and source[i].isspace():
        i -= 1
    if i >= 0 and source[i] == "=":
        i -= 1
        while i >= 0 and source[i].isspace():
            i -= 1
        j = i
        while j >= 0 and (source[j].isalnum() or source[j] == "_"):
            j -= 1
        return j + 1
    return value_start


def _blank(chars: List[str], source: str, start: int, end: int) -> None:
    """Blank ``source[start:end]`` and one neighbouring comma (so ``f(a, faults={}, b=1)`` stays valid)."""
    for k in range(start, end):
        if chars[k] != "\n":
            chars[k] = " "
    j = end
    while j < len(source) and source[j].isspace():
        j += 1
    if j < len(source) and source[j] == ",":
        chars[j] = " "
        return
    j = start - 1
    while j >= 0 and source[j].isspace():
        j -= 1
    if j >= 0 and source[j] == ",":
        chars[j] = " "


@dataclass
class Program:
    """A function ready to send: the text, where it came from and its step-level policy."""

    name: str
    source: str
    filename: str
    line_offset: int
    step_faults: Dict[int, Dict[str, Any]]
    signature: inspect.Signature
    #: Generated line -> (file, line) of the recorded call (timeline mode), or of the line of the text when a helper
    #: comes from another file (then ``line_offset`` is 0).
    linemap: Optional[Dict[int, Tuple[str, int]]] = None
    #: ``sleep(..., tol=)``: ``{line of the sleep: seconds}``; the tolerance of the next step.
    step_tols: Dict[int, float] = field(default_factory=dict)
    #: The sequence's own first line in its file when the source also holds functions it calls (they come
    #: before it); 0 when the source is the sequence alone.
    entry_line: int = 0
    #: ``linemap`` maps the lines of a text laid out from several files: the pod's messages that name a line
    #: ("Step 0 (line 2)") then name the text's line, and are rewritten to the file and line.
    relabel_text: bool = False

    def relabel(self, text: str) -> str:
        """``text`` with each ``line N`` of the program text as ``file:line`` (only when the text was laid out
        from several files)."""
        if not self.relabel_text or not text:
            return text
        import os as _os

        def one(m: "re.Match[str]") -> str:
            f, n = self.where(int(m.group(1)))
            try:
                rel = _os.path.relpath(f)
                f = rel if not rel.startswith("..") else f
            except ValueError:
                pass
            return f"{f}:{n}"

        return re.sub(r"\bline (\d+)\b", one, text)

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.line_offset}\n{self.source}".encode("utf-8")).hexdigest()

    def where(self, line: Optional[int]) -> Tuple[str, int]:
        """The user's ``(file, line)`` for a line the pod reported."""
        if line is None or line <= 0:
            return self.filename, max(1, self.entry_line or self.line_offset + 1)
        if self.linemap is not None:
            return self.linemap.get(line, (self.filename, 1))
        return self.filename, line

    def bind(self, args: Tuple[Any, ...], kwargs: Mapping[str, Any]) -> Dict[str, Any]:
        """The call's arguments (after the pod) as the JSON ``run`` takes."""
        try:
            bound = self.signature.bind(None, *args, **kwargs)
        except TypeError as exc:
            raise TypeError(f"{self.name}(benchpod, ...): {exc}") from None
        return {k: _jsonable(v, k) for k, v in list(bound.arguments.items())[1:]}


def _jsonable(v: Any, name: str) -> Any:
    if isinstance(v, (bool, int, float, str)) or v is None:
        return v
    if isinstance(v, (bytes, bytearray)):
        return {"b64": base64.b64encode(bytes(v)).decode("ascii")}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x, name) for x in v]
    raise TypeError(f"argument {name!r}: a sequence argument is a number, string, bytes or a list of "
                    f"those, got {type(v).__name__}")


def _signature_of_source(source: str) -> inspect.Signature:
    tree = ast.parse(source)
    fn = sequence_of(tree)
    if fn is None:
        raise SequenceSourceError("the source has no function definition")
    a = fn.args
    params: List[inspect.Parameter] = []
    names = [x.arg for x in a.args]
    defaults = [None] * (len(names) - len(a.defaults)) + list(a.defaults)
    for n, d in zip(names, defaults):
        params.append(inspect.Parameter(n, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                        default=inspect.Parameter.empty if d is None else ...))
    return inspect.Signature(params)


class OnPodFunction:
    """A function decorated with :func:`on_pod`. Call it with the pod first:
    ``fn(benchpod, *args, **kwargs)`` returns a :class:`~embeddedci.benchpod.SequenceResult`."""

    def __init__(self, program: Program, *, faults: Optional[Mapping[str, Any]] = None,
                 timeout: Optional[float] = None, async_: Optional[bool] = None,
                 require: Union[str, float, None] = None, trigger_out: Any = None, mark_steps: Any = None,
                 allow_overlap: Optional[bool] = None, capture: Any = None, start_on: Any = None,
                 start_timeout: Optional[float] = None, safe_state_on: Optional[str] = None,
                 link_timeout: Any = AUTO, wrapped: Optional[Callable[..., Any]] = None) -> None:
        self._program = program
        #: The run's capture (``capture=``): a :class:`~embeddedci.benchpod.sequences.measure.CaptureSpec`
        #: or None.
        self.capture = parse_capture(capture)
        #: The timing options sent with every run (``require``, ``trigger_out``, ``mark_steps``,
        #: ``allow_overlap``, ``start_on``, ``start_timeout_ms``), as the pod takes them; empty when none is set.
        self.options = run_options(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                                   allow_overlap=allow_overlap, start_on=start_on, start_timeout=start_timeout,
                                   safe_state_on=safe_state_on, link_timeout=link_timeout)
        self.faults = dict(faults or {})
        _faults.parse_faults(self.faults)               # a bad policy fails at import, not mid-test
        if timeout is not None and not 0 < timeout <= 600:
            raise ValueError(f"timeout must be 0..600 s, got {timeout!r}")
        self.timeout = timeout
        self.async_ = async_
        self.__name__ = program.name
        self.__qualname__ = getattr(wrapped, "__qualname__", program.name)
        self.__doc__ = getattr(wrapped, "__doc__", None)
        self.__module__ = getattr(wrapped, "__module__", __name__)
        self.__wrapped__ = wrapped

    # -- reading ------------------------------------------------------------------------

    @property
    def source(self) -> str:
        """The text sent to the pod."""
        return self._program.source

    @property
    def filename(self) -> str:
        return self._program.filename

    @property
    def line_offset(self) -> int:
        """Lines before the source's first line in its file (the pod adds it to every line it reports)."""
        return self._program.line_offset

    # -- calling ------------------------------------------------------------------------

    def __call__(self, bp: Any, *args: Any, **kwargs: Any) -> SequenceResult:
        __tracebackhide__ = True
        try:
            arguments = self._program.bind(args, kwargs)
        except SequenceCompileError as exc:
            raise_at(exc, self._program.filename, exc.line)
        return execute(bp, self._program, arguments, faults=self.faults, timeout=self.timeout,
                       async_=self.async_, options=self.options, capture=self.capture)

    # -- offline ------------------------------------------------------------------------

    def _refuse_pod(self, method: str, args: Tuple[Any, ...]) -> None:
        """``fn.simulate(bp)`` is the call's habit (``fn(bp)``): say what to write instead of a bare TypeError."""
        from .. import BenchPod

        if args and isinstance(args[0], BenchPod):
            raise TypeError(f"{method}() does not take the pod: call {self.__name__}.{method}(args...), "
                            f"with the function's own arguments only (the ones after the pod)")

    def compile(self, *args: Any) -> CompiledSequence:
        """Compile with the sequence engine, without a pod: raises :class:`SequenceCompileError` at
        the bad line, returns the parameters and step count. A program with tasks is also planned with its default
        arguments, so two cursors sharing a pin raise :class:`SequenceResourceError` (BP0114) as on the pod (pins named in the wiring profile need ``timeline(wiring=...)``). Needs ``pip install
        'embeddedci[sequences]'``."""
        __tracebackhide__ = True
        self._refuse_pod("compile", args)
        doc = load_engine().compile(self._program.source, self._program.line_offset)
        _raise_if_error(doc, self._program)
        if re.search(r"\bwith\s+task\(", self._program.source):
            self._check_resources()
        return CompiledSequence(params=[p for p in doc.get("params") or [] if isinstance(p, dict)],
                            steps=int(doc.get("steps") or 0), prog_bytes=int(doc.get("prog_bytes") or 0))

    def _check_resources(self) -> None:
        """Two cursors sharing a pin, bus or rail (BP0114) is found by the planner, so ``compile()`` plans the
        program with its default arguments (a required parameter or a name only the wiring knows skips this)."""
        __tracebackhide__ = True
        try:
            arguments = self._program.bind((), {})
            doc = load_engine().plan(self._program.source, arguments, {}, {})
        except Exception:
            return
        if doc.get("ok") is False and doc.get("code") == RESOURCE_SHARED:
            _raise_if_error(_shift_refusal(doc, self._program.line_offset), self._program)

    def plan(self, *args: Any, wiring: Any = None, **kwargs: Any) -> Plan:
        """The planned steps and times for these arguments, without a pod (the arguments are those
        after ``benchpod``). ``wiring`` is a :class:`~embeddedci.benchpod.Wiring` (or dict) that
        names are resolved against. The function's timing options (``require``, ``trigger_out``,
        ``mark_steps``, ``allow_overlap``) apply: the plan shows each step's timing level, resource
        and effect time, and raises :class:`SequenceScheduleError` or :class:`SequenceLevelError` for
        a program the pod would refuse at prepare. Needs ``pip install 'embeddedci[sequences]'``.
        Print it for a table."""
        __tracebackhide__ = True
        self._refuse_pod("plan", args)
        arguments = self._program.bind(args, kwargs)
        w: Dict[str, Any] = {}
        if wiring is not None:
            w = wiring_map(wiring)
        doc = load_engine().plan(self._program.source, arguments, w, _plannable_options(self.options, w))
        # The planner numbers lines from the start of the source; the user's file starts further down.
        shift = self._program.line_offset
        if doc.get("ok") is False and doc.get("line"):
            doc = _shift_refusal(doc, shift)
        _raise_if_error(doc, self._program)
        doc = {**doc, "steps": [{**st, "line": int(st.get("line") or 0) + shift} if st.get("line") else st
                                for st in doc.get("steps") or [] if isinstance(st, dict)],
               "flow": [{**fl, "line": int(fl.get("line") or 0) + shift} if fl.get("line") else fl
                        for fl in doc.get("flow") or [] if isinstance(fl, dict)],
               "tasks": [{**tk, "line": int(tk.get("line") or 0) + shift} if tk.get("line") else tk
                         for tk in doc.get("tasks") or [] if isinstance(tk, dict)],
               "monitors": [{**mo, "line": int(mo.get("line") or 0) + shift} if mo.get("line") else mo
                            for mo in doc.get("monitors") or [] if isinstance(mo, dict)],
               "refusals": [{**rf, "line": int(rf.get("line") or 0) + shift} if rf.get("line") else rf
                            for rf in doc.get("refusals") or [] if isinstance(rf, dict)]}
        return Plan.from_json(doc)

    def simulate(self, *args: Any, inputs: Optional[Mapping[Any, Any]] = None,
                 replies: Optional[Mapping[str, Any]] = None, wiring: Any = None,
                 **kwargs: Any) -> SequenceResult:
        """Run the function without a pod, on a virtual clock, and return its
        :class:`~embeddedci.benchpod.SequenceResult` (``result.simulated`` is True). The arguments are those
        after ``benchpod``; ``wiring`` resolves names as in :meth:`plan`.

        ``inputs`` scripts what the program reads and waits on: ``{"READY": [(0, 0), (2 * ms, 1)], "ext": 1.2,
        "uart": [(1 * ms, b"OK\\r\\n")], "can": [(5 * ms, 0x18FF50E5, b"\\x01")]}``. A pin or ADC source is a
        number or a list of ``(time, value)`` points (seconds from t0, the value holds until the next point, 0
        before the first); ``"uart"`` lists ``(time, bytes)``; ``"can"`` lists ``(time, id, data)`` or
        ``(time, id, data, ext)``. A read of a pin the program drives answers with the level it drives.
        ``replies`` gives the data of calls that return a reply (``{"i2c.read": {"data": [1, 2]}}``, or a list
        used in order); without one the data is ``{}``.

        The program is compiled and planned as on the pod (the same errors as :meth:`plan`), then run by the
        pod's own sequence executor, compiled to WebAssembly into the engine file, on a virtual clock
        (``result.simulator == "executor"``). The steps have the executor's timing, with typical command
        costs: they are the simulation's, not a measurement, and :meth:`SequenceResult.assert_timing` refuses
        the result. A program the executor refuses on the simulated pod, or an engine file
        without it, runs on the SDK's model instead (``result.simulator == "model"``: no lateness, no
        ``timing``, no capture). The function's fault policy applies as in a real call (a failing fault
        raises, with ``err.result``); retries do not run. Raises
        :class:`SequenceSimulationError` for an input the program needs and ``inputs`` lacks. Needs ``pip
        install 'embeddedci[sequences]'``."""
        __tracebackhide__ = True
        self._refuse_pod("simulate", args)
        from . import exec_sim
        from .simulate import Simulation, SequenceSimulationError

        arguments = self._program.bind(args, kwargs)
        w: Dict[str, Any] = wiring_map(wiring) if wiring is not None else {}
        opts = _plannable_options(self.options, w)
        engine = load_engine()
        doc = engine.plan(self._program.source, arguments, w, opts)
        shift = self._program.line_offset
        if doc.get("ok") is False and doc.get("line"):
            doc = _shift_refusal(doc, shift)
        _raise_if_error(doc, self._program)
        # the pod's own executor on a virtual clock (the engine's seq_simulate); the SDK's model of it for an
        # engine without one, or for a program the simulated pod cannot prepare. Fault sets are refused by name
        # either way (the simulated pod has no CAN fault rules to run them against).
        exec_sim.refuse_fault_sets(self._program.source, shift)
        run_doc = exec_sim.run(engine, self._program.source, arguments, wiring=w, inputs=inputs, replies=replies,
                               options=self.options, timeout=self.timeout, line_offset=shift)
        simulator = "executor"
        if run_doc is None:
            simulator = "model"
            sim = Simulation(self._program.source, doc, arguments, wiring=w, inputs=inputs, replies=replies,
                             options=self.options, timeout=self.timeout, line_offset=shift)
            try:
                run_doc = sim.run()
            except SequenceSimulationError as exc:
                # the simulator counts lines in the program text: say the user's file line
                if self._program.linemap is not None:
                    text = re.sub(r"\bline (\d+)\b", lambda m: "%s:%d" % self._program.where(int(m.group(1))), str(exc), count=1)
                else:
                    text = re.sub(r"\bline (\d+)\b", lambda m: f"line {int(m.group(1)) + shift}", str(exc), count=1)
                raise SequenceSimulationError(text) from None
        result = SequenceResult.from_json(run_doc, source=self._program.source)
        result.simulated = True
        result.simulator = simulator
        result.name, result.args, result.wiring_names = self._program.name, dict(arguments), dict(w)
        result.options = dict(self.options)
        result.filename, result.line_offset = self._program.filename, shift
        result.linemap = self._program.linemap
        result.attempt = 1
        resolver = Resolver(None, function=self.faults, step=self._program.step_faults)
        result._resolver = resolver
        outcome = _faults.apply(result, resolver)
        for f in result.faults:
            f.attempt = 1
        err = _faults.finish(result, outcome, stacklevel=3)
        if err is not None:
            first = next((f for f in err.faults if f.line), None)
            filename, line = self._program.where(first.line if first else None)
            raise_at(err, filename, line)
        return result

    def __repr__(self) -> str:
        return f"<on_pod {self._program.name} ({self._program.filename}:{self._program.entry_line or self._program.line_offset + 1})>"


def _plannable_options(options: Mapping[str, Any], wiring: Mapping[str, str]) -> Dict[str, Any]:
    """The run options for the offline plan. A ``trigger_out``, ``mark_steps`` or ``start_on`` pin name the
    wiring does not have (no wiring was given, or it lacks the name) stands in as a free LA channel: the
    pin only carries the marker or the edge, so it changes no planned time, and the pod resolves the name
    when the function runs."""
    out = dict(options)
    used = {int(str(v)[2:]) for v in wiring.values() if str(v)[:2].upper() == "LA" and str(v)[2:].isdigit()}

    def stand_in(v: Any) -> Any:
        if not isinstance(v, str) or v in wiring:
            return v
        t = v[2:] if v[:2].upper() == "LA" else v
        if t.isdigit():
            return v
        free = [n for n in range(14, 0, -1) if n not in used]
        if not free:
            return v
        used.add(free[0])
        return free[0]

    for key in ("trigger_out", "mark_steps"):
        if key in out:
            out[key] = stand_in(out[key])
    so = out.get("start_on")
    if isinstance(so, Mapping):
        out["start_on"] = {**so, "la": stand_in(so.get("la"))}
    return out


def _shift_refusal(doc: Mapping[str, Any], shift: int) -> Dict[str, Any]:
    """A refusal of the offline planner, which numbers lines from the start of the source, with the lines the pod
    would give (the file's): ``line``, ``other_line`` and the lines its message names."""
    out = {**doc, "line": int(doc.get("line") or 0) + shift}
    if out.get("other_line"):
        out["other_line"] = int(out["other_line"]) + shift
    if shift and isinstance(out.get("message"), str):
        out["message"] = file_lines(out["message"], lambda n: n + shift)
    return out


def _raise_if_error(doc: Mapping[str, Any], program: Program) -> None:
    __tracebackhide__ = True
    if doc.get("ok") is False:
        name = str(doc.get("code", "") or "")
        line = int(doc.get("line") or 0)
        if name in (SCHEDULE_CONFLICT, LEVEL_NOT_MET):
            values = {k: v for k, v in doc.items() if k not in ("ok", "code", "message")}   # the pod's fix stays
            values.setdefault("detail", str(doc.get("message") or ""))
            # The plan carries level and required (firmware ac3ef03a on); older engines did not:
            # only require="bounded" refused a step in a plan, and it is a best-effort step it refused.
            values.setdefault("level", "best_effort")
            values.setdefault("required", "bounded")
            failure = timing_failure(name, values, line=line)
        else:
            failure = WireCompileError(str(doc.get("message") or doc.get("error") or "compile error"),
                                       code="BP0114" if name == RESOURCE_SHARED else name, line=line,
                                       col=int(doc.get("col") or 0),
                                       fix=str(doc.get("fix") or ""), name=name,
                                       values={k: v for k, v in doc.items() if k not in ("ok", "code", "message", "fix")})
        raise_at(compile_error(failure, program), *program.where(line))


def compile_error(exc: WireCompileError, program: Program) -> SequenceCompileError:
    filename, line = program.where(exc.line)
    message = program.relabel(exc.message)
    exc.fix = program.relabel(exc.fix)
    kw: Dict[str, Any] = dict(filename=filename, line=line if exc.line else 0, col=exc.col,
                              fix=polish(keyword_hint(message, exc.fix)), code=exc.code)
    v = exc.values
    if exc.name == SCHEDULE_CONFLICT:
        message, kw["fix"] = schedule_message(v, line_of=lambda n: program.where(n)[1])
        return SequenceScheduleError(message, step=_int(v.get("step")), other=_int(v.get("other")),
                                     resource=str(v.get("resource") or ""), **kw)
    if exc.name == RESOURCE_SHARED:
        other_line = v.get("other_line")
        who = lambda t: "the body" if t in ("", "body") else f"task {t}"        # noqa: E731
        other_line_no = v.get("other_line")
        message = (f"{who(str(v.get('task') or ''))} and {who(str(v.get('other_task') or ''))} both use "
                   f"{v.get('resource')}"
                   + (f" (lines {line} and {program.where(other_line_no)[1] if program.relabel_text else other_line_no})"
                      if other_line_no else "")
                   + ": only one of them may while both run")
        return SequenceResourceError(
            message, step=_int(v.get("step")), other=_int(v.get("other")), resource=str(v.get("resource") or ""),
            task=str(v.get("task") or ""), other_task=str(v.get("other_task") or ""),
            other_line=other_line if isinstance(other_line, int) and not isinstance(other_line, bool) else 0, **kw)
    if exc.name == LEVEL_NOT_MET:
        kw["fix"] = polish(str(v.get("fix") or "")) or level_fix(str(v.get("required") or ""))
        return SequenceLevelError(polish(message), step=_int(v.get("step")), level=str(v.get("level") or ""),
                                  required=str(v.get("required") or ""), **kw)
    return SequenceCompileError(polish(message), **kw)


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else -1


@overload
def on_pod(fn: Callable[..., Any]) -> OnPodFunction: ...
@overload
def on_pod(*, faults: Optional[Mapping[str, Any]] = None, timeout: Optional[float] = None,
           require: Union[str, float, None] = None, trigger_out: Any = None,
           mark_steps: Any = None, allow_overlap: Optional[bool] = None, capture: Any = None,
           start_on: Any = None, start_timeout: Optional[float] = None, safe_state_on: Optional[str] = None,
           link_timeout: Any = AUTO, max_misses: Optional[int] = None) -> Callable[[Callable[..., Any]], OnPodFunction]: ...


def on_pod(fn: Optional[Callable[..., Any]] = None, *, faults: Optional[Mapping[str, Any]] = None,
           timeout: Optional[float] = None, require: Union[str, float, None] = None,
           trigger_out: Any = None, mark_steps: Any = None, allow_overlap: Optional[bool] = None,
           capture: Any = None, start_on: Any = None, start_timeout: Optional[float] = None,
           safe_state_on: Optional[str] = None, link_timeout: Any = AUTO, max_misses: Optional[int] = None,
           **private: Any) -> Any:
    """Make a function run on the pod. The first parameter is the pod (``bp``); calling the
    function runs it and returns a :class:`~embeddedci.benchpod.SequenceResult`.

    Options (all optional)::

        @on_pod(faults={"bus": "warn"}, timeout=10 * s, max_misses=2)

    * ``faults``: the function-level fault policy (``{"bench": "retry(2)", "expect": "fail"}``; see
      the module :mod:`~embeddedci.benchpod.sequences.faults`)
    * ``timeout``: the longest body time in seconds (default 60, at most 600)
    * ``max_misses``: up to this many ``timing`` faults (a bounded step that started late) are warnings and the
      next one fails the test; the same as ``faults={"timing": timing(max_misses=N)}``
    * ``require``: ``"bounded"`` refuses the run (``BP0111``, :class:`SequenceLevelError`, at the
      step's line) when a body step would run best effort; ``"hard"`` when one would run below
      hard (pod firmware 4.1.0 or later). See "Timing levels" and "Hard timing" in the user guide
    * ``trigger_out``: a pin that gets a 1 us pulse at t0, for a scope or logic analyzer
    * ``mark_steps``: a pin that toggles with every timed body step
    * ``allow_overlap``: ``True`` runs steps that collide on one resource (``BP0110``,
      :class:`SequenceScheduleError`) and marks them in the result instead of refusing the run
    * ``capture``: ``True`` (record the pins the program drives) or ``{"la": [...], "adc": "ext", "pre": 100 * us,
      "post": 1 * ms}``: the pod records its own pins during the run; the result has the traces
      (``r.capture``) and each step's ``measured`` time. Needs firmware with ``sequence_capture``.
      Set ``"uart": True`` to decode the wired RX line and ``"power": "5v"`` or
      ``"power": "external"`` to include best-effort supply readings. See "Measured runs".
    * ``start_on``: ``rising("TRIG")`` (or ``falling(pin)``, ``edge(pin)``; a bare pin means rising): the
      run is prepared and armed, then t0 is that edge on the pin (a wiring name or LA channel). The first
      step comes at least 60 us after it (2.06 ms when ``start_timeout`` is over 100 ms). Needs firmware with
      ``sequence_wait``. See "Waiting for an edge" in the user guide
    * ``start_timeout``: how long ``start_on`` waits, seconds (default 10, at most 600). No edge in time is a
      ``start_timeout`` fault (owner bench, fails by default) and nothing ran
    * ``safe_state_on``: ``"emergency"`` (default) runs the function's ``with safe_state():`` block when a
      monitor trips, the link is lost, the run is aborted or times out, a ``max_duration`` runs out or there
      are more timing misses than ``max_misses``; ``"any_fault"`` also on every other fault that stops the
      body (a failed ``check``, ``fail()``, a step error, a wait timeout). Needs firmware with ``sequence_safety``
    * ``link_timeout``: seconds without a command from this connection after which the pod trips (``safe_state``,
      then ``finally``) and records a ``connection`` fault. The SDK's status polls are the commands, so it applies
      to async runs. A positive explicit timeout selects polling even for short runs. The default is 2 s on the LAN and USB and 10 s over the cloud; ``None`` or 0 turns it off.
      A closed connection trips the run at once, whatever this says. Needs firmware with ``sequence_safety``

    Inside the function ``bp.wait_for(rising("ACK"), timeout=10 * ms)`` waits for an edge on the pod, and the
    steps after it keep their offsets from that edge. ``bp.uart.wait_for(b"OK", timeout=...)``,
    ``bp.can.wait_for(id, timeout=...)`` and ``bp.wait_for(condition, timeout=..., every=...)`` wait the same way
    for serial traffic and a condition. The pod also decides: ``if`` / ``elif`` / ``else``, ``for i in
    range(...)``, ``while`` inside ``with deadline(T, fault=True):`` (``from embeddedci.benchpod.pod import
    deadline``), ``break``, ``continue`` and variables (pod firmware 4.1.0 or later; "Control flow" in
    the user guide).

    Examples (more in the user guide, "Timed sequences")::

        @on_pod
        def pin_pulse(bp):                      # 1 ms pulse on WAKE, timed on the pod
            bp.gpio("WAKE").high()
            sleep(1 * ms)
            bp.gpio("WAKE").low()

        @on_pod
        def bootloader(bp):                     # reset the DUT into its bootloader
            with setup():
                bp.can.start(500000)
            try:
                bp.power_off()
                sleep(50 * ms)
                bp.gpio("BOOT0").high()
                bp.power_on()
                sleep(5 * ms)
                bp.gpio("NRST").pulse(2 * ms)
                sleep(2 * ms)
                bp.can.write(0x123, b"\\x7f")
            finally:
                bp.gpio("BOOT0").release()

        @on_pod
        def wait_ready(bp, vbat_min=3.0):        # read the supply 5 ms after power-on
            bp.power_on(supply="3v3")
            sleep(5 * ms)
            v = bp.adc_read("VBAT")
            check(v > vbat_min, "VBAT too low")
            return v

    The decorator reads the function's source with :mod:`inspect`, so the function must live in a
    file (a test module, a script). For text built at run time use :func:`on_pod_source`.
    """

    async_, faults = _private_options(private, faults, max_misses)
    parse_capture(capture)                 # a bad option fails where it is written

    def wrap(f: Callable[..., Any]) -> OnPodFunction:
        try:
            lines, first = inspect.getsourcelines(f)
        except (OSError, TypeError) as exc:
            raise SequenceSourceError(
                f"the source of {getattr(f, '__name__', f)!r} is not available ({exc}); @on_pod reads the "
                "function from its file. For text built at run time use on_pod_source(text).") from None
        text = textwrap.dedent("".join(lines))
        filename = inspect.getsourcefile(f) or inspect.getfile(f)
        try:
            text, line_offset, helpers, linemap = _collect_calls(f, text, first, filename)
        except CallsError as exc:
            raise SequenceSourceError(f"{f.__name__}: {exc}") from None
        return _build(f.__name__, text, filename, line_offset, inspect.signature(f), faults, timeout, async_, f,
                      dict(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                           allow_overlap=allow_overlap, capture=capture, start_on=start_on,
                           start_timeout=start_timeout, safe_state_on=safe_state_on, link_timeout=link_timeout),
                      entry_line=first if helpers else 0, linemap=linemap)

    return wrap(fn) if fn is not None else wrap


def _private_options(private: Dict[str, Any], faults: Optional[Mapping[str, Any]],
                     max_misses: Optional[int]) -> Tuple[Optional[bool], Optional[Mapping[str, Any]]]:
    """``async_`` is not public (the SDK starts and polls a run that is planned to be long) but still accepted;
    ``max_misses=N`` is the timing action ``timing(max_misses=N)``."""
    async_ = private.pop("async_", None)
    if private:
        raise TypeError(f"on_pod() got an unexpected keyword argument {next(iter(private))!r}")
    if max_misses is not None:
        if faults and "timing" in faults:
            raise ValueError("max_misses= and faults={'timing': ...} both set the timing action: use one")
        faults = {**(faults or {}), "timing": _faults.timing(max_misses=max_misses)}
    return async_, faults


def on_pod_source(source: str, *, filename: str = "<sequence>", line_offset: int = 0,
                  faults: Optional[Mapping[str, Any]] = None, timeout: Optional[float] = None,
                  require: Union[str, float, None] = None, trigger_out: Any = None,
                  mark_steps: Any = None, allow_overlap: Optional[bool] = None,
                  capture: Any = None, start_on: Any = None,
                  start_timeout: Optional[float] = None, safe_state_on: Optional[str] = None,
                  link_timeout: Any = AUTO, max_misses: Optional[int] = None, **private: Any) -> OnPodFunction:
    """The same as :func:`on_pod` for source text: a string, or a file the web app or CLI saved.
    ``filename`` and ``line_offset`` say where the text lives, so errors point there."""
    async_, faults = _private_options(private, faults, max_misses)
    text = textwrap.dedent(source)
    tree = ast.parse(text)
    fn = sequence_of(tree)                  # the last function is the sequence; the others are the ones it calls
    if fn is None:
        raise SequenceSourceError("the source has no function definition")
    return _build(fn.name, text, filename, line_offset, _signature_of_source(text), faults, timeout, async_, None,
                  dict(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                       allow_overlap=allow_overlap, capture=capture, start_on=start_on,
                       start_timeout=start_timeout, safe_state_on=safe_state_on, link_timeout=link_timeout))


def _build(name: str, text: str, filename: str, line_offset: int, signature: inspect.Signature,
           faults: Optional[Mapping[str, Any]], timeout: Optional[float], async_: Optional[bool],
           wrapped: Optional[Callable[..., Any]], options: Optional[Mapping[str, Any]] = None,
           entry_line: int = 0, linemap: Optional[Dict[int, Tuple[str, int]]] = None) -> OnPodFunction:
    try:
        sent, step = extract_step_faults(translate(text))
        sent, tols = extract_sleep_tols(sent)
        for mapping in step.values():
            _faults.parse_faults(mapping)
    except (SequenceCompileError, SequenceWordError) as exc:
        efile, eline = (linemap.get(exc.line, (filename, 1)) if linemap is not None
                        else (filename, exc.line + line_offset))
        raise_at(SequenceCompileError(exc.message, filename=efile, line=eline, col=exc.col,
                                      fix=exc.fix), efile, eline)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None
    program = Program(name=name, source=sent, filename=filename, line_offset=line_offset,
                      step_faults={ln + line_offset: m for ln, m in step.items()}, signature=signature,
                      step_tols={ln + line_offset: t for ln, t in tols.items()}, entry_line=entry_line,
                      linemap=linemap, relabel_text=linemap is not None)
    try:
        return OnPodFunction(program, faults=faults, timeout=timeout, async_=async_, wrapped=wrapped,
                             **dict(options or {}))
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None


# -- running -----------------------------------------------------------------------------------

def _is_cloud(bp: Any) -> bool:
    from ..transport.cloud import CloudTransport

    return isinstance(getattr(bp, "_transport", None), CloudTransport)


def _require_sequences(bp: Any) -> None:
    """Refuse ahead when the pod's features table says its firmware has no ``sequence`` command. A pod
    that reports no table revision is asked instead (its ``BP0002`` is handled by the caller)."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if getattr(caps, "features_rev", 0) and not caps.has("sequences"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"timed sequences need pod firmware 4.1.0 or later (this pod runs {fw}): update it with "
            "`benchpod flash-self`", cmd="sequence", feature="sequences", firmware_version=fw)


def _require_timing(bp: Any, options: Mapping[str, Any]) -> None:
    """Refuse ahead when options are set and the pod's features table says its firmware does not
    know them: it would run the program and ignore ``require`` and the rest."""
    if not options:
        return
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    waits = sorted(k for k in options if k in ("start_on", "start_timeout_ms"))
    if waits and getattr(caps, "features_rev", 0) and not caps.has("sequence_wait"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"start_on needs pod firmware 4.1.0 or later (this pod runs {fw}): update it with `benchpod flash-self`, "
            "or leave start_on out",
            cmd="sequence", feature="sequence_wait", firmware_version=fw)
    options = {k: v for k, v in options.items() if k not in ("start_on", "start_timeout_ms")}
    if not options:
        return
    if getattr(caps, "features_rev", 0) and not caps.has("sequence_timing"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"the sequence options {', '.join(sorted(options))} need pod firmware 4.1.0 or later (this pod runs "
            f"{fw}): update it with `benchpod flash-self`, or leave the options out",
            cmd="sequence", feature="sequence_timing", firmware_version=fw)


def safety_features(source: str) -> List[str]:
    """What a program uses that needs the pod's ``sequence_safety`` feature: ``with safe_state()``, ``monitor(...)``
    (a statement or ``with monitor(...)``) and ``max_duration=`` on a call. Empty for a program without any (or one
    Python cannot parse: the pod reports the syntax error)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: List[str] = []

    def add(name: str) -> None:
        if name not in found:
            found.append(name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "monitor":
                add("monitor()")
            if isinstance(node.func, ast.Name) and node.func.id == "safe_state":
                add("with safe_state()")
            if any(k.arg == "max_duration" for k in node.keywords):
                add("max_duration=")
    return found


def task_features(source: str) -> List[str]:
    """``with task(...)`` in a program (it needs the pod's ``sequence_tasks`` feature): one entry per block, like
    ``'task "heartbeat"'``. Empty for a program without any (or one Python cannot parse: the pod reports the syntax
    error)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        for item in node.items:
            call = item.context_expr
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "task":
                name = next((k.value for k in call.keywords if k.arg == "name"), call.args[0] if call.args else None)
                label = name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None
                found.append(f'task "{label}"' if label else "task")
    return found


def _require_tasks(bp: Any, program: "Program") -> None:
    """Refuse ahead when the program has a ``with task(...)`` and the pod's features table says its firmware has no
    ``sequence_tasks`` (rev 37): its compiler would answer with an unknown name, or run the block as plain code."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if not getattr(caps, "features_rev", 0) or caps.has("sequence_tasks"):
        return
    used = task_features(program.source)
    if not used:
        return
    from ..errors import UnsupportedFeatureError

    fw = getattr(caps, "firmware_version", "") or "unknown"
    raise UnsupportedFeatureError(
        f"this sequence uses `with task(...)` ({', '.join(used)}), which needs pod firmware 4.1.0 or later "
        f"(this pod runs {fw}): update it with `benchpod flash-self`, or write the sequence "
        f"without tasks",
        cmd="sequence", feature="sequence_tasks", firmware_version=fw)


def _require_calls(bp: Any, program: "Program") -> None:
    """Refuse ahead when the program holds more than one function (the sequence calls the others) and the pod's
    features table says its firmware has no ``sequence_calls`` (rev 45): its compiler would refuse the source."""
    if len(functions_of(program.source)) < 2:
        return
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if not getattr(caps, "features_rev", 0) or caps.has("sequence_calls"):
        return
    from ..errors import UnsupportedFeatureError

    fw = getattr(caps, "firmware_version", "") or "unknown"
    raise UnsupportedFeatureError(
        f"{program.name} calls other functions, which needs pod firmware 4.1.0 or later with `sequence_calls` "
        f"(this pod runs {fw}): update it with `benchpod flash-self`, or write the called functions' "
        f"steps in {program.name} itself",
        cmd="sequence", feature="sequence_calls", firmware_version=fw)


def print_features(source: str) -> List[str]:
    """``print(...)`` and ``log(...)`` calls in a program (they need the pod's ``sequence_print`` feature): one entry per
    call, like ``'print (line 5)'``. Empty for a program without any (or one Python cannot parse)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    calls = sorted((n for n in ast.walk(tree)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("print", "log")),
                   key=lambda n: (n.lineno, n.col_offset))
    return [f"{n.func.id} (line {n.lineno})" for n in calls]


def _require_print(bp: Any, program: "Program") -> None:
    """Refuse ahead when the program prints and the pod's features table says its firmware has no ``sequence_print``
    (rev 46): an older pod refuses the program (format 7) with ``BP0107``."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if not getattr(caps, "features_rev", 0) or caps.has("sequence_print"):
        return
    used = print_features(program.source)
    if not used:
        return
    from ..errors import UnsupportedFeatureError

    fw = getattr(caps, "firmware_version", "") or "unknown"
    raise UnsupportedFeatureError(
        f"this sequence prints ({', '.join(used[:3])}), which needs pod firmware 4.1.0 or later with `sequence_print` "
        f"(this pod runs {fw}): update it with `benchpod flash-self`, or take the print out",
        cmd="sequence", feature="sequence_print", firmware_version=fw)


def _has_safety(bp: Any) -> Optional[bool]:
    """True when the pod's features table says its firmware has ``sequence_safety``, False when it says not,
    None when the pod reports no table (nothing is known: the pod's own refusal will say)."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return None
    if not getattr(caps, "features_rev", 0):
        return None
    return bool(caps.has("sequence_safety"))


def _require_safety(bp: Any, program: "Program", options: Mapping[str, Any]) -> None:
    """Refuse ahead when the program or the options use phase 5b safety (safe_state, monitors, max_duration,
    link_timeout, safe_state_on) and the pod's features table says its firmware has no ``sequence_safety`` (rev 36):
    its compiler would answer with a confusing "unknown name", or its run would ignore the options."""
    used = safety_features(program.source)
    used += [f"the option {k}" for k in sorted(options) if k in ("link_timeout_ms", "safe_state_on")]
    if not used or _has_safety(bp) is not False:
        return
    from ..errors import UnsupportedFeatureError

    fw = getattr(bp.capabilities, "firmware_version", "") or "unknown"
    raise UnsupportedFeatureError(
        f"this sequence uses {', '.join(used)}, which needs pod firmware 4.1.0 or later (this pod "
        f"runs {fw}): update it with `benchpod flash-self`, or leave them out",
        cmd="sequence", feature="sequence_safety", firmware_version=fw)


def _require_capture(bp: Any) -> None:
    """Refuse ahead when the pod's features table says its firmware cannot capture during a run."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if getattr(caps, "features_rev", 0) and not caps.has("sequence_capture"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"a capture during a run (capture=) needs pod firmware 4.1.0 or later (this pod runs {fw}): update it with "
            "`benchpod flash-self`, or leave capture out",
            cmd="sequence", feature="sequence_capture", firmware_version=fw)


def uses_capture_step(source: str) -> bool:
    """True when the program calls ``bp.capture(...)`` (a capture as a step, not the ``capture=`` option)."""
    if ".capture(" not in source:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "capture"
               and isinstance(n.func.value, ast.Name) for n in ast.walk(tree))


def _require_capture_step(bp: Any, program: "Program") -> None:
    """Refuse ahead when the program has a ``bp.capture(...)`` step and the pod's features table says its
    firmware has no ``sequence_capture_step``."""
    if not uses_capture_step(program.source):
        return
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if getattr(caps, "features_rev", 0) and not caps.has("sequence_capture_step"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"bp.capture(...) as a step needs pod firmware 4.1.0 or later (this pod runs {fw}): update it with "
            "`benchpod flash-self`, or use the capture option",
            cmd="sequence", feature="sequence_capture_step", firmware_version=fw)


def _require_waits(bp: Any, program: "Program") -> None:
    """Refuse ahead when the program has a ``wait_for`` and the pod's features table says its firmware has
    no edge wait (its compiler would not know the call)."""
    if "wait_for" not in program.source:
        return
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if getattr(caps, "features_rev", 0) and not caps.has("sequence_wait"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"bp.wait_for needs pod firmware 4.1.0 or later (this pod runs {fw}): update it with `benchpod flash-self`",
            cmd="sequence", feature="sequence_wait", firmware_version=fw)


_EDGE_FORMS = ("rising", "falling", "edge")


def flow_features(source: str) -> List[str]:
    """What a program uses that needs program format 2 (the pod's ``sequence_flow`` feature): ``if``, ``for``,
    ``while``, ``break``, ``continue``, ``with deadline(...)``, a polled ``bp.wait_for(condition, ...)``,
    ``bp.uart.wait_for`` and ``bp.can.wait_for``. Empty for a program without any (or one Python cannot
    parse: the pod reports the syntax error)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: List[str] = []

    def add(name: str) -> None:
        if name not in found:
            found.append(name)

    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            add("if")
        elif isinstance(node, ast.For):
            add("for")
        elif isinstance(node, ast.While):
            add("while")
        elif isinstance(node, ast.Break):
            add("break")
        elif isinstance(node, ast.Continue):
            add("continue")
        elif isinstance(node, ast.With):
            for item in node.items:
                c = item.context_expr
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "deadline":
                    add("with deadline")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "wait_for":
            owner = node.func.value
            if isinstance(owner, ast.Attribute) and owner.attr in ("uart", "can"):
                add(f"bp.{owner.attr}.wait_for")
                continue
            a0 = node.args[0] if node.args else None
            edge_form = isinstance(a0, ast.Call) and isinstance(a0.func, ast.Name) and a0.func.id in _EDGE_FORMS
            if (isinstance(a0, (ast.Compare, ast.BoolOp, ast.UnaryOp)) or (isinstance(a0, ast.Call) and not edge_form)) \
                    and not any(k.arg == "edge" for k in node.keywords):
                add("a polled bp.wait_for(condition)")
    return found


def _require_flow(bp: Any, program: "Program") -> None:
    """Refuse ahead when the program has control flow or a UART, CAN or polled wait and the pod's features
    table says its firmware has no ``sequence_flow`` (rev 35): its compiler would answer with a confusing
    "not supported" at the first ``if``."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return
    if not getattr(caps, "features_rev", 0) or caps.has("sequence_flow"):
        return
    used = flow_features(program.source)
    if not used:
        return
    from ..errors import UnsupportedFeatureError

    fw = getattr(caps, "firmware_version", "") or "unknown"
    raise UnsupportedFeatureError(
        f"this sequence uses {', '.join(used)}, which needs pod firmware 4.1.0 or later (this pod "
        f"runs {fw}): update it with `benchpod flash-self`, or write the sequence without them",
        cmd="sequence", feature="sequence_flow", firmware_version=fw)


def _wiring_of(bp: Any) -> Dict[str, str]:
    """The connection's active wiring as the names a sequence resolves (empty when it has none)."""
    return default_wiring(bp)


_plans: Dict[Tuple[str, str], Optional[float]] = {}


def _planned_seconds(program: Program, args: Mapping[str, Any], names: Mapping[str, str],
                     options: Optional[Mapping[str, Any]] = None) -> Optional[float]:
    """The planned length of the body, seconds, from the sequence engine when this install has one
    (None when not: the run then goes by its ``timeout``). Cached per program, arguments and wiring."""
    import json

    key = (program.key, json.dumps([args, names, options or {}], sort_keys=True, default=str))
    if key not in _plans:
        try:
            doc = load_engine().plan(program.source, args, names, options)
            total = doc.get("total_us") if doc.get("ok") else None
            _plans[key] = None if total is None else float(total) / 1e6
        except Exception:                       # no wasmtime, no file, or a plan the pod will judge itself
            _plans[key] = None
        if len(_plans) > 256:
            _plans.pop(next(iter(_plans)))
    return _plans[key]


_plan_steps_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
#: Request members that name an LA channel; a capture=True records the channels the program drives.
_PIN_KEYS = ("la", "dir_la", "sck", "mosi", "miso", "cs", "sda", "scl")


def _plan_steps(program: Program, args: Mapping[str, Any], names: Mapping[str, str],
                options: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The planned steps of the program (each step's call and request) from the sequence engine; empty
    when this install has none. Kept in the result so steps can be matched to the capture, also later."""
    import json

    key = (program.key, json.dumps([args, names, {k: v for k, v in options.items() if k != "capture"}],
                                   sort_keys=True, default=str))
    if key not in _plan_steps_cache:
        out: List[Dict[str, Any]] = []
        try:
            opts = {k: v for k, v in options.items() if k != "capture"}
            doc = load_engine().plan(program.source, args, names, _plannable_options(opts, names))
            for st in doc.get("steps") or []:
                if not isinstance(st, dict):
                    continue
                out.append({"i": st.get("i"), "line": int(st.get("line") or 0) + program.line_offset,
                            "builtin": st.get("builtin") or st.get("cmd"), "section": st.get("section") or "body",
                            "planned_us": st.get("planned_us"), "effect_us": st.get("effect_us"),
                            "request": st.get("request") or {}})
        except Exception:                       # no wasmtime, no file, or a plan the pod judges itself
            out = []
        _plan_steps_cache[key] = out
        if len(_plan_steps_cache) > 64:
            _plan_steps_cache.pop(next(iter(_plan_steps_cache)))
    return [dict(p) for p in _plan_steps_cache[key]]


def _driven_channels(plan: List[Dict[str, Any]], names: Mapping[str, str], options: Mapping[str, Any]) -> List[int]:
    """The LA channels a program drives (from its planned requests), plus the wiring's pins of the buses it
    uses (a ``wait_for`` step's pin is in its request), and the ``trigger_out``, ``mark_steps`` and
    ``start_on`` pins."""
    chans: set = set()
    buses = set()
    for p in plan:
        req = p.get("request") or {}
        verb = str(req.get("cmd") or "")
        for k in _PIN_KEYS:
            v = req.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 14:
                chans.add(v)
        if verb.startswith("spi"):
            buses.add("spi")
        if verb.startswith("i2c"):
            buses.add("i2c")
        if verb.startswith("uart") or req.get("op") == "uart_wait":
            buses.add("uart")
    wanted = {"spi": ("spi_sclk", "spi_mosi", "spi_miso", "spi_cs"), "i2c": ("i2c_sda", "i2c_scl"),
              "uart": ("uart_tx", "uart_rx")}
    for b in buses:
        for key in wanted[b]:
            v = names.get(key, "")
            if v[:2].upper() == "LA" and v[2:].isdigit():
                chans.add(int(v[2:]))
    for opt in ("trigger_out", "mark_steps"):
        v = options.get(opt)
        v = names.get(v, v) if isinstance(v, str) else v
        if isinstance(v, str) and v[:2].upper() == "LA" and v[2:].isdigit():
            chans.add(int(v[2:]))
    so = options.get("start_on")
    v = so.get("la") if isinstance(so, Mapping) else None
    v = names.get(v, v) if isinstance(v, str) else v
    if isinstance(v, str) and v[:2].upper() == "LA" and v[2:].isdigit():
        chans.add(int(v[2:]))
    elif isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 14:
        chans.add(v)
    return sorted(chans)


def _capture_option(spec: CaptureSpec, plan: List[Dict[str, Any]], names: Mapping[str, str],
                    options: Mapping[str, Any]) -> Dict[str, Any]:
    default = _driven_channels(plan, names, options)
    if not default:                             # no engine, or a program with no pin: record the wired channels
        default = sorted({int(v[2:]) for v in names.values() if v[:2].upper() == "LA" and v[2:].isdigit()}) \
            or list(range(1, 15))
    out = spec.to_option(default)
    return out


def _read_capture(bp: Any, result: SequenceResult) -> None:
    """Read the run's samples back (``capture_read``) into ``result.capture``. A failure is a ``capture``
    fault (owner bench, a warning by default), not an exception: the run itself happened."""
    from ..capture import read_run_capture

    cap = result.capture
    if cap is not None and cap.uart and cap.la_samples and (cap.la_rate_hz or 0) < 2 * cap.uart["baud"]:
        result.faults.append(SequenceFault(category="capture", message="UART trace has fewer than two samples per bit"))
    if cap is not None and result.options.get("capture", {}).get("power"):
        from ..power import PowerProfile

        try:
            rail = result.options["capture"]["power"]
            if cap.raw.get("power") != rail or not result.run_id:
                raise ValueError("missing sequence power capture metadata")
            req = {"cmd": "power_profile", "action": "stop", "run_id": result.run_id}
            profile = PowerProfile.from_chunks(bp._power_profile_chunks(req))
            if (profile.raw.get("run_id") != result.run_id or profile.supply != rail or
                    not isinstance(profile.raw.get("start_us"), int) or len(profile.samples) != profile.n):
                raise ValueError("incomplete or mismatched sequence power profile")
            cap.power = profile
            if profile.truncated or not profile.samples:
                raise ValueError("supply profile truncated" if profile.truncated else
                                 "no supply readings fit between the timed steps")
        except (BenchPodError, OSError, ValueError, TypeError, KeyError) as exc:
            result.faults.append(SequenceFault(category="capture", message=f"power capture: {exc}"))
    if cap is None or not cap.kept or (cap.la_samples <= 0 and cap.adc_samples <= 0):
        return
    try:
        cc = read_run_capture(bp._transport, bp.capabilities, adc_samples=cap.adc_samples,
                              la_samples=cap.la_samples, adc_rate_hz=cap.adc_rate_hz, la_rate_hz=cap.la_rate_hz)
    except (BenchPodError, OSError, ValueError, KeyError) as exc:
        cap.read_error = f"reading the capture back failed: {exc}"
        result.faults.append(SequenceFault(category="capture", message=cap.read_error))
        return
    cap.set_traces(cc.la if cap.la_samples else None, cc.adc if cap.adc_samples else None)
    if (cap.la_samples and not cap.has_la) or (cap.adc_samples and not cap.has_adc):
        cap.read_error = "the pod sent fewer samples than its result counts"
        result.faults.append(SequenceFault(category="capture", message=cap.read_error))


_NOT_STEP_CALLS = frozenset({"sleep", "at", "check", "fail", "print", "log", "range", "len", "abs", "min", "max",
                             "round", "int", "float", "monitor", "setup", "safe_state", "task", "deadline"})


def _tol_targets(program: Program, plan: List[Dict[str, Any]]) -> Dict[int, Optional[int]]:
    """For each ``sleep(tol=)`` (by its line): the plan index of the step after it, found from the source
    and the plan, not from line numbers alone. The statement after the sleep that calls a built-in or a helper
    gives the position: a built-in's line is a planned step's line; a helper's steps carry lines above the
    sequence, so the step is the one that follows the last planned step of an earlier line of the sequence.
    Empty when there is no usable plan (the caller then goes by line numbers)."""
    steps = sorted((p for p in plan if p.get("section", "body") == "body" and isinstance(p.get("i"), int)),
                   key=lambda p: p["i"])
    if not steps or not any(p.get("line") for p in steps):
        return {}
    try:
        tree = ast.parse(program.source)
    except SyntaxError:
        return {}
    fn = sequence_of(tree)
    if fn is None:
        return {}
    shift = program.line_offset
    own = (fn.lineno + shift, (fn.end_lineno or fn.lineno) + shift)
    helpers = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    first = fn.args.args[0].arg if fn.args.args else "bp"

    def steps_call(stmt: ast.stmt) -> bool:
        for n in ast.walk(stmt):
            if isinstance(n, ast.Call):
                f = n.func
                while isinstance(f, (ast.Attribute, ast.Call, ast.Subscript)):
                    f = f.func if isinstance(f, ast.Call) else f.value
                if isinstance(f, ast.Name) and f.id not in _NOT_STEP_CALLS and (f.id == first or f.id in helpers):
                    return True
        return False

    simple = sorted((n for n in ast.walk(fn) if isinstance(n, (ast.Expr, ast.Assign, ast.AugAssign, ast.Return,
                                                                ast.AnnAssign)) and steps_call(n)),
                    key=lambda n: (n.lineno, n.col_offset))
    out: Dict[int, Optional[int]] = {}
    for sleep_line in program.step_tols:
        rel = sleep_line - shift
        nxt = next((n for n in simple if n.lineno > rel), None)
        if nxt is None:
            out[sleep_line] = None
            continue
        line = nxt.lineno + shift
        direct = [p["i"] for p in steps if p.get("line") == line and own[0] <= line <= own[1]]
        if direct:
            out[sleep_line] = min(direct)
            continue
        before = [p["i"] for p in steps if own[0] <= (p.get("line") or 0) < line]
        after = [p["i"] for p in steps if p["i"] > (max(before) if before else -1)]
        out[sleep_line] = min(after) if after else None
    return out


def _check_tolerances(result: SequenceResult, program: Program) -> None:
    """Steps with ``sleep(..., tol=)``: assign each tolerance to the step after its sleep, then, after a
    captured run, check the steps against it. A step that was not measured is missing evidence (the
    verdict becomes ``inconclusive``); one off by more than its tolerance is a ``timing`` fault."""
    if not program.step_tols:
        return
    body = sorted((s for s in result.steps if s.section == "body"), key=lambda s: s.line)
    targets = _tol_targets(program, result.plan)
    for sleep_line, tol in sorted(program.step_tols.items()):
        if targets:
            # by the step's index in the plan: the same step in every loop pass, a helper's steps by position
            idx = targets.get(sleep_line)
            hit = [s for s in body if idx is not None and s.i == idx]
            for s in hit:
                s.tol = tol
            if not hit and result.capture is not None and result.status == "done":
                warnings.warn(_faults.BenchPodFaultWarning(
                    f"sleep(..., tol=) at line {sleep_line} has no step after it that ran: its tolerance is not "
                    f"checked"), stacklevel=6)
            continue
        target = next((s for s in body if s.line > sleep_line), None)
        if target is not None:
            target.tol = tol
        elif result.capture is not None and result.status == "done":
            warnings.warn(_faults.BenchPodFaultWarning(
                f"sleep(..., tol=) at line {sleep_line} has no step after it: its tolerance is not checked"),
                stacklevel=6)
    tolerant = [s for s in body if s.tol is not None]
    if not tolerant:
        return
    if result.capture is None:
        warnings.warn(_faults.BenchPodFaultWarning(
            "sleep(..., tol=) is only checked in a measured run: add capture=True to the function"), stacklevel=6)
        return
    missing = []
    unsure = None
    for s in tolerant:
        if s.measured is None or s.measured_offset is None:
            if s.ok:
                missing.append(s)
            continue
        u = clock_uncertainty(result.capture, s.planned)
        if abs(s.measured_offset) - u > (s.tol or 0.0):
            result.faults.append(SequenceFault(
                category="timing", step=s.i, line=s.line, tol=s.tol,
                message=f"{s.cmd} took effect {s.measured_offset * 1e6:+.1f} us from its plan, more than the "
                        f"{(s.tol or 0.0) * 1e6:.1f} us tolerance (planned {_fmt_us(s.planned)}, "
                        f"measured {_fmt_us(s.measured)})"))
        elif abs(s.measured_offset) + u > (s.tol or 0.0) and unsure is None:
            unsure = s
    if missing and result.status == "done":
        why = result.capture.read_error or (
            f"the capture failed: {result.capture.error.get('message')}" if result.capture.error else
            "the step's effect is not in the capture (a command the capture cannot see, or no match)")
        result.verdict_reason = (f"step {missing[0].i} (line {missing[0].line}) has a tolerance but was not "
                                 f"measured: {why}")
    elif unsure is not None and result.status == "done":
        result.verdict_reason = (f"step {unsure.i} (line {unsure.line}) has a tolerance, but the pod sent no clock "
                                 f"correction for this capture (a run without hard steps, waits or start_on) and "
                                 f"the capture's clock may be off by up to "
                                 f"{_fmt_us(clock_uncertainty(result.capture, unsure.planned))} at that time")


def _fmt_us(t: Optional[float]) -> str:
    return "-" if t is None else f"{t * 1e6:.1f} us"


def _compile(bp: Any, wire: SequenceWire, program: Program) -> str:
    """Compile on the pod; returns the program's ``prog_hash`` ("" when the pod sends none). The pod holds one
    program for every client and ``run`` names none unless it is given the hash, so a program this connection
    loaded earlier may have been replaced by the web app, an MCP session or a second connection since: a pod with
    ``prog_hash`` says so (``BP0106``) and the run compiles again; a pod without it is compiled before every run."""
    _require_sequences(bp)
    try:
        reply = wire.compile(program.source, line_offset=program.line_offset)
    except FirmwareError as exc:
        if exc.__class__.__name__ == "UnsupportedFeatureError" or error_name(exc) == "unknown_command":
            from ..errors import UnsupportedFeatureError

            raise UnsupportedFeatureError(
                "this pod's firmware has no sequence command (timed sequences need a newer firmware: "
                "update the pod with `benchpod flash-self`)", cmd="sequence", feature="sequence") from None
        raise
    return reply.prog_hash


def _hash_cache(bp: Any) -> Dict[str, str]:
    """The ``prog_hash`` of each program this connection compiled (program key to hash), kept on the connection.
    Empty and not kept for an object that cannot hold attributes."""
    try:
        cache = bp.__dict__.setdefault("_seq_prog_hashes", {})
    except AttributeError:
        return {}
    return cache


def _miss_options(program: Program, args: Mapping[str, Any], names: Mapping[str, str],
                  options: Mapping[str, Any], resolver: Resolver) -> Dict[str, Any]:
    """The pod's ``max_misses`` and ``miss_ignore`` for this run, from the fault policy: ``max_misses`` is the N of
    the ``timing(max_misses=N)`` action in force at the function, test, session or project level, and
    ``miss_ignore`` lists the steps that have a policy of their own for ``timing`` (the pod does not count
    their misses). An option the caller set itself stays. The host-side count of :func:`faults.apply` is
    unchanged, so the two agree."""
    out: Dict[str, Any] = {}
    n = resolver.timing_budget()
    if n is None or "max_misses" in options:
        return out
    out["max_misses"] = n
    lines = set(resolver.own_timing_lines())
    if lines and "miss_ignore" not in options:
        plan = _plan_steps(program, args, names, dict(options))
        ignore = sorted({int(st["i"]) for st in plan if st.get("line") in lines and isinstance(st.get("i"), int)
                         and st.get("section") == "body"})
        if ignore:
            out["miss_ignore"] = ignore
    return out


def _failed(program: Program, status: str, fault: SequenceFault) -> SequenceResult:
    return SequenceResult(status=status, faults=[fault], source=program.source)


def run_once(bp: Any, wire: SequenceWire, program: Program, args: Mapping[str, Any],
             timeout: Optional[float], async_: Optional[bool],
             options: Optional[Mapping[str, Any]] = None,
             capture: Optional[CaptureSpec] = None, resolver: Optional[Resolver] = None) -> SequenceResult:
    """Compile if needed, run, read the result. A lost link or a refusal of the program becomes a
    fault in the result; anything else raises. With ``capture`` the run records its pins and the
    result carries the capture's report (:func:`_read_capture` reads the samples). ``resolver`` is the fault policy:
    a ``timing(max_misses=N)`` action in it is sent to the pod as ``max_misses`` (with ``miss_ignore``)."""
    __tracebackhide__ = True
    names = _wiring_of(bp)
    opts = dict(options or {})
    _require_timing(bp, opts)
    _require_safety(bp, program, opts)
    _require_waits(bp, program)
    _require_flow(bp, program)
    _require_tasks(bp, program)
    _require_capture_step(bp, program)
    _require_calls(bp, program)
    _require_print(bp, program)
    plan: List[Dict[str, Any]] = []
    if capture is not None:
        _require_capture(bp)
        plan = _plan_steps(program, args, names, opts)
    planned = _planned_seconds(program, args, names, opts)
    uart = None
    if capture is not None:
        uart = capture.uart_settings(names, getattr(bp, "_wiring", None))
        if capture.power:
            if _is_cloud(bp):
                raise ValueError("power capture needs a direct USB or LAN connection for waveform readback")
            if not bp.capabilities.has("sequence_power_capture"):
                from ..errors import UnsupportedFeatureError

                raise UnsupportedFeatureError(
                    "capture power needs firmware with sequence_power_capture. Update the pod or omit power.",
                    cmd="sequence", feature="sequence_power_capture", firmware_version=bp.capabilities.firmware_version)
        opts["capture"] = _capture_option(capture, plan, names, opts)
        if uart:
            # All LA channels are recorded. Include RX even for an ADC-only selection.
            opts["capture"]["rate_hz"] = capture.uart_rate(uart["baud"])
            channels = opts["capture"].setdefault("la", [])
            pin = f"LA{uart['rx']}"
            if pin not in channels and not any(names.get(ch) == pin for ch in channels):
                channels.append(pin)
    safety = _has_safety(bp) is True
    if safety and resolver is not None:
        opts.update(_miss_options(program, args, names, opts, resolver))
    sent = wire_used(names, program.source, json.dumps(dict(args), default=str), json.dumps(opts, default=str))
    hashes = _hash_cache(bp)
    try:
        try:
            h = hashes.get(program.key, "")
            if not h:
                h = _compile(bp, wire, program)
                if h:
                    hashes[program.key] = h
            resends = getattr(getattr(bp, "_transport", None), "request_resends", 0)
            doc = wire.run(args, timeout_s=timeout, async_=async_, cloud=_is_cloud(bp), wiring=sent,
                           planned_s=planned, options=opts, prog_hash=h, auto_link=safety)
        except FirmwareError as exc:
            if error_name(exc) != NO_PROGRAM:
                raise
            if getattr(getattr(bp, "_transport", None), "request_resends", 0) > resends:
                # The run request was sent again after the link was lost, and the pod now has no program: it
                # may have restarted, and the first copy may have run. Sending the program and the run once
                # more could start the sequence a second time: leave that to the user.
                return _failed(program, "failed", SequenceFault(
                    category="connection", message=(
                        "the connection was lost while the run was being started, and the pod then answered that it "
                        "has no program (it may have restarted): the run was not started again, because it may "
                        "already have run once. Check the pod (`sequence status`), then run it again")))
            hashes.pop(program.key, None)
            h = _compile(bp, wire, program)              # the pod dropped it or holds another: send it again
            if h:
                hashes[program.key] = h
            doc = wire.run(args, timeout_s=timeout, async_=async_, cloud=_is_cloud(bp), wiring=sent,
                           planned_s=planned, options=opts, prog_hash=h, auto_link=safety)
    except WireCompileError as exc:
        raise_at(compile_error(exc, program), *program.where(exc.line))
        raise
    except PodLeaseLostError as exc:
        return _failed(program, "failed", SequenceFault(category="connection", message=str(exc), code=exc.code))
    except (PodBusyError, DeviceBusyError):
        raise
    except TransportError as exc:
        if getattr(exc, "unacknowledged", False):
            # Every attempt to send the start failed with no answer: the pod may never have got it.
            return _failed(program, "failed", SequenceFault(
                category="connection", message=f"the start of the run did not reach the pod: no answer after "
                f"{getattr(exc, 'tries', '?')} tries, so it is unknown whether the run started ({exc}); "
                f"check `sequence status` before running it again"))
        tried = getattr(exc, "recovery_tried", False)
        more = ("; the SDK reconnected for up to 10 s and could not read the run's result back (the pod keeps it: "
                "read it with `sequence result` once it is reachable)" if tried else "")
        return _failed(program, "failed", SequenceFault(
            category="connection", message=f"lost the pod during the run ({exc}); the pod runs `finally` itself{more}"))
    except FirmwareError as exc:
        # The pod checks every step before anything moves. A step the program gets wrong (a bad
        # argument, an unknown name) is a compile error at its line; a step a gate would refuse (a
        # lease, a limit, no analog board) is a fault in the result, with the gate's own code.
        # The pod stores file lines (compile's line_offset is added there), in refusals too.
        gate = gate_refusal(exc)
        if gate is not None:
            return _failed(program, "failed", SequenceFault(
                category="step_error", code=gate.code, message=gate.message, step=gate.step,
                line=gate.line))
        failure = program_failure(exc)
        if failure is not None:
            raise_at(compile_error(failure, program), *program.where(failure.line))
            raise
        v = exc.values if isinstance(exc.values, Mapping) else {}
        if error_name(exc) == WAIT_UNAVAILABLE and v.get("step") == -1:
            # start_on is not a step: say so, with the pod's detail and fix
            fix = str(v.get("fix") or "")
            return _failed(program, "failed", SequenceFault(
                category="step_error", code=exc.code, message=(
                    f"start_on cannot wait for its edge ({v.get('reason')}): {v.get('detail')}"
                    + (f"; {fix}" if fix else ""))))
        if "line" in v or "step" in v:
            return _failed(program, "failed", SequenceFault(
                category="step_error", code=exc.code, message=str(exc), step=v.get("step"), line=v.get("line")))
        raise
    result = SequenceResult.from_json(doc, source=program.source)
    if result.capture is not None:
        result.capture.uart = uart
    result._flag_missing_steps()        # no steps although the timing counts some: the result was cut
    result.name, result.args, result.wiring_names = program.name, dict(args), dict(names)
    result.options, result.plan = {k: v for k, v in opts.items()}, plan
    result.filename, result.line_offset = program.filename, program.line_offset
    result.linemap = program.linemap
    try:
        result.firmware = str(getattr(bp.capabilities, "firmware_version", "") or "")
        w = getattr(bp, "_wiring", None)
        result.wiring_profile = w.to_dict() if w is not None else {}
    except Exception:
        pass
    if capture is not None and result.capture is None and result.status != "refused":
        result.faults.append(SequenceFault(category="capture", message="the pod's result has no capture object"))
    return result


#: Where :func:`execute` registers the results of a run (the pytest plugin collects them per test).
_collector: Optional[List[SequenceResult]] = None


def collect_results(into: Optional[List[SequenceResult]]) -> Optional[List[SequenceResult]]:
    """Start (a list) or stop (None) collecting the results of runs; returns what was collecting before."""
    global _collector
    prev, _collector = _collector, into
    return prev


def _evaluate(bp: Any, result: SequenceResult, program: Program) -> None:
    """After a run: read the capture back, match the steps to it, apply the tolerances."""
    if result.capture is not None:
        _read_capture(bp, result)
        if result.capture.step is not None:
            pass                         # a capture step records around its own step: no per-step matching
        elif result.capture.has_la or result.capture.has_adc:
            if result.plan:
                try:
                    wiring = getattr(bp, "_wiring", None)
                    measure_steps(result, wiring)
                except Exception as exc:                 # a matcher bug must not lose the run
                    result.faults.append(SequenceFault(category="capture", message=f"matching steps to the capture "
                                                                              f"failed: {exc}"))
            else:
                result.faults.append(SequenceFault(
                    category="capture", message="step times were not measured: that needs the sequence engine "
                                           "(pip install 'embeddedci[sequences]'); the capture is in r.capture"))
    _check_tolerances(result, program)


def execute(bp: Any, program: Program, args: Mapping[str, Any], *, faults: Optional[Mapping[str, Any]] = None,
            timeout: Optional[float] = None, async_: Optional[bool] = None,
            options: Optional[Mapping[str, Any]] = None, capture: Optional[CaptureSpec] = None,
            stacklevel: int = 4) -> SequenceResult:
    """Run ``program`` on ``bp`` under the fault policy and return the result; raises
    :class:`~embeddedci.benchpod.SequenceFaultError` (or ``SequenceBenchError``, a bench fault) when the
    policy fails it."""
    __tracebackhide__ = True
    wire = SequenceWire(bp)
    resolver = Resolver(bp, function=faults, step=program.step_faults)
    previous: List[SequenceResult] = []
    attempt = 0
    while True:
        attempt += 1
        result = run_once(bp, wire, program, args, timeout, async_, options, capture, resolver)
        result.attempt = attempt
        result._resolver = resolver
        _evaluate(bp, result, program)
        outcome = _faults.apply(result, resolver)
        for f in result.faults:
            f.attempt = attempt
        only_retry = bool(outcome.failing) and all(f.action.startswith("retry") for f in outcome.failing)
        if only_retry and attempt <= outcome.retry:
            previous.append(result)
            continue
        break
    result.attempts = previous
    if _collector is not None:
        _collector.append(result)
    err = _faults.finish(result, outcome, stacklevel=stacklevel)
    if err is not None:
        first = next((f for f in err.faults if f.line), None)
        filename, line = program.where(first.line if first else None)
        raise_at(err, filename, line)
    return result
