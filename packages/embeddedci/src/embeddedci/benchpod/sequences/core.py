"""``@on_pod``: a Python function that runs on the pod.

The function's source is sent to the pod, compiled there and run on the pod's own clock. Calling
it runs it (there is no ``.run()``)::

    from embeddedci.benchpod import on_pod
    from embeddedci.benchpod.pod import ms

    @on_pod
    def pulse(bp, width=1 * ms):
        bp.gpio("WAKE").pulse(width)

    def test_pulse(benchpod):
        r = pulse(benchpod)          # compile on the pod (cached), run, apply the fault policy
        r.assert_timing(tol=100e-6)

The body is a strict subset of Python (see the user guide, "Timed sequences"). A compile error
points at your file and line in the pytest report.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import inspect
import textwrap
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, overload

from ..errors import BenchPodError, FirmwareError, PodBusyError, DeviceBusyError, PodLeaseLostError, TransportError
from . import faults as _faults
from .engine import load_engine
from .faults import Resolver
from .result import SequenceFault, SequenceResult, Timeline
from .wire import (LEVEL_NOT_MET, NO_PROGRAM, SCHEDULE_CONFLICT, SequenceWire, WireCompileError, error_name,
                   gate_refusal, program_failure, run_options, timing_failure, wiring_map)

__all__ = ["on_pod", "on_pod_source", "OnPodFunction", "SequenceCompileError", "SequenceScheduleError",
           "SequenceLevelError", "SequenceSourceError", "SequenceInfo"]


class SequenceCompileError(BenchPodError):
    """The pod (or the offline engine) could not compile the function. ``filename``, ``line`` and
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


class SequenceSourceError(BenchPodError, ValueError):
    """The function's source text is not available (defined at a prompt, in ``exec``, or built at
    run time). Pass the text with :func:`on_pod_source` instead."""


@dataclass
class SequenceInfo:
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
    #: Recorder only: generated line -> (file, line) of the recorded call.
    linemap: Optional[Dict[int, Tuple[str, int]]] = None

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.line_offset}\n{self.source}".encode("utf-8")).hexdigest()

    def where(self, line: Optional[int]) -> Tuple[str, int]:
        """The user's ``(file, line)`` for a line the pod reported."""
        if line is None or line <= 0:
            return self.filename, max(1, self.line_offset + 1)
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
    fn = next((n for n in tree.body if isinstance(n, (ast.FunctionDef,))), None)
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
                 require: Optional[str] = None, trigger_out: Any = None, mark_steps: Any = None,
                 allow_overlap: Optional[bool] = None,
                 wrapped: Optional[Callable[..., Any]] = None) -> None:
        self._program = program
        #: The timing options sent with every run (``require``, ``trigger_out``, ``mark_steps``,
        #: ``allow_overlap``), as the pod takes them; empty when none is set.
        self.options = run_options(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                                   allow_overlap=allow_overlap)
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
                       async_=self.async_, options=self.options)

    # -- offline ------------------------------------------------------------------------

    def check(self) -> SequenceInfo:
        """Compile with the offline engine, without a pod: raises :class:`SequenceCompileError` at
        the bad line, returns the parameters and step count. Needs ``pip install
        'embeddedci[offline]'``."""
        __tracebackhide__ = True
        doc = load_engine().compile(self._program.source, self._program.line_offset)
        _raise_if_error(doc, self._program)
        return SequenceInfo(params=[p for p in doc.get("params") or [] if isinstance(p, dict)],
                            steps=int(doc.get("steps") or 0), prog_bytes=int(doc.get("prog_bytes") or 0))

    def timeline(self, *args: Any, wiring: Any = None, **kwargs: Any) -> Timeline:
        """The planned steps and times for these arguments, without a pod (the arguments are those
        after ``benchpod``). ``wiring`` is a :class:`~embeddedci.benchpod.Wiring` (or dict) that
        names are resolved against. The function's timing options (``require``, ``trigger_out``,
        ``mark_steps``, ``allow_overlap``) apply: the plan shows each step's timing level, resource
        and effect time, and raises :class:`SequenceScheduleError` or :class:`SequenceLevelError` for
        a program the pod would refuse at prepare. Needs ``pip install 'embeddedci[offline]'``.
        Print it for a table."""
        __tracebackhide__ = True
        arguments = self._program.bind(args, kwargs)
        w: Dict[str, Any] = {}
        if wiring is not None:
            w = wiring_map(wiring)
        doc = load_engine().plan(self._program.source, arguments, w, _plannable_options(self.options, w))
        # The planner numbers lines from the start of the source; the user's file starts further down.
        shift = self._program.line_offset
        if doc.get("ok") is False and doc.get("line"):
            doc = {**doc, "line": int(doc["line"]) + shift}
        _raise_if_error(doc, self._program)
        doc = {**doc, "steps": [{**st, "line": int(st.get("line") or 0) + shift} if st.get("line") else st
                                for st in doc.get("steps") or [] if isinstance(st, dict)]}
        return Timeline.from_json(doc)

    def __repr__(self) -> str:
        return f"<on_pod {self._program.name} ({self._program.filename}:{self._program.line_offset + 1})>"


def _plannable_options(options: Mapping[str, Any], wiring: Mapping[str, str]) -> Dict[str, Any]:
    """The run options for the offline plan. A ``trigger_out`` or ``mark_steps`` name the wiring
    does not have (no wiring was given, or it lacks the name) stands in as a free LA channel: the
    pin only carries the marker, so it changes no planned time, and the pod resolves the name when
    the function runs."""
    out = dict(options)
    used = {int(str(v)[2:]) for v in wiring.values() if str(v)[:2].upper() == "LA" and str(v)[2:].isdigit()}
    for key in ("trigger_out", "mark_steps"):
        v = out.get(key)
        if not isinstance(v, str) or v in wiring:
            continue
        t = v[2:] if v[:2].upper() == "LA" else v
        if t.isdigit():
            continue
        free = [n for n in range(14, 0, -1) if n not in used]
        if free:
            out[key] = free[0]
            used.add(free[0])
    return out


def _raise_if_error(doc: Mapping[str, Any], program: Program) -> None:
    __tracebackhide__ = True
    if doc.get("ok") is False:
        name = str(doc.get("code", "") or "")
        line = int(doc.get("line") or 0)
        if name in (SCHEDULE_CONFLICT, LEVEL_NOT_MET):
            values = {k: v for k, v in doc.items() if k not in ("ok", "code", "message", "fix")}
            values.setdefault("detail", str(doc.get("message") or ""))
            # The plan carries level and required (firmware ac3ef03a on); older engines did not:
            # only require="bounded" refused a step in a plan, and it is a best-effort step it refused.
            values.setdefault("level", "best_effort")
            values.setdefault("required", "bounded")
            failure = timing_failure(name, values, line=line)
        else:
            failure = WireCompileError(str(doc.get("message") or doc.get("error") or "compile error"),
                                       code=name, line=line, col=int(doc.get("col") or 0),
                                       fix=str(doc.get("fix") or ""))
        raise_at(compile_error(failure, program), *program.where(line))


def compile_error(exc: WireCompileError, program: Program) -> SequenceCompileError:
    filename, line = program.where(exc.line)
    kw: Dict[str, Any] = dict(filename=filename, line=line if exc.line else 0, col=exc.col, fix=exc.fix,
                              code=exc.code)
    v = exc.values
    if exc.name == SCHEDULE_CONFLICT:
        return SequenceScheduleError(exc.message, step=_int(v.get("step")), other=_int(v.get("other")),
                                     resource=str(v.get("resource") or ""), **kw)
    if exc.name == LEVEL_NOT_MET:
        return SequenceLevelError(exc.message, step=_int(v.get("step")), level=str(v.get("level") or ""),
                                  required=str(v.get("required") or ""), **kw)
    return SequenceCompileError(exc.message, **kw)


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else -1


@overload
def on_pod(fn: Callable[..., Any]) -> OnPodFunction: ...
@overload
def on_pod(*, faults: Optional[Mapping[str, Any]] = None, timeout: Optional[float] = None,
           async_: Optional[bool] = None, require: Optional[str] = None, trigger_out: Any = None,
           mark_steps: Any = None, allow_overlap: Optional[bool] = None
           ) -> Callable[[Callable[..., Any]], OnPodFunction]: ...


def on_pod(fn: Optional[Callable[..., Any]] = None, *, faults: Optional[Mapping[str, Any]] = None,
           timeout: Optional[float] = None, async_: Optional[bool] = None, require: Optional[str] = None,
           trigger_out: Any = None, mark_steps: Any = None, allow_overlap: Optional[bool] = None) -> Any:
    """Make a function run on the pod. The first parameter is the pod (``bp``); calling the
    function runs it and returns a :class:`~embeddedci.benchpod.SequenceResult`.

    Options (all optional)::

        @on_pod(faults={"bus": "warn"}, timeout=10 * s, async_=None)

    * ``faults``: the function-level fault policy (``{"bench": "retry(2)", "expect": "fail"}``; see
      the module :mod:`~embeddedci.benchpod.sequences.faults`)
    * ``timeout``: the longest body time in seconds (default 60, at most 600)
    * ``async_``: ``True`` runs it as a start-and-poll run, ``False`` waits for one reply, ``None``
      (default) picks by ``timeout``: async over 5 s on the cloud or 60 s elsewhere
    * ``require``: ``"bounded"`` refuses the run (``BP0111``, :class:`SequenceLevelError`, at the
      step's line) when a body step would run best effort. See "Timing levels" in the user guide
    * ``trigger_out``: a pin that gets a 1 us pulse at t0, for a scope or logic analyzer
    * ``mark_steps``: a pin that toggles with every timed body step
    * ``allow_overlap``: ``True`` runs steps that collide on one resource (``BP0110``,
      :class:`SequenceScheduleError`) and marks them in the result instead of refusing the run

    Examples (more in the user guide, "Timed sequences")::

        @on_pod
        def pin_pulse(bp):                      # 1 ms pulse on WAKE, timed on the pod
            bp.gpio("WAKE").high()
            sleep(1 * ms)
            bp.gpio("WAKE").low()

        @on_pod
        def bootloader(bp):                     # reset the DUT into its bootloader
            with setup():
                bp.uart.open(baud=115200)
            try:
                bp.power_off()
                sleep(50 * ms)
                bp.gpio("BOOT0").high()
                bp.power_on()
                sleep(5 * ms)
                bp.gpio("NRST").pulse(2 * ms)
                sleep(2 * ms)
                bp.uart.write(b"\\x7f")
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

    def wrap(f: Callable[..., Any]) -> OnPodFunction:
        try:
            lines, first = inspect.getsourcelines(f)
        except (OSError, TypeError) as exc:
            raise SequenceSourceError(
                f"the source of {getattr(f, '__name__', f)!r} is not available ({exc}); @on_pod reads the "
                "function from its file. For text built at run time use on_pod_source(text).") from None
        text = textwrap.dedent("".join(lines))
        filename = inspect.getsourcefile(f) or inspect.getfile(f)
        return _build(f.__name__, text, filename, first - 1, inspect.signature(f), faults, timeout, async_, f,
                      dict(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                           allow_overlap=allow_overlap))

    return wrap(fn) if fn is not None else wrap


def on_pod_source(source: str, *, filename: str = "<sequence>", line_offset: int = 0,
                  faults: Optional[Mapping[str, Any]] = None, timeout: Optional[float] = None,
                  async_: Optional[bool] = None, require: Optional[str] = None, trigger_out: Any = None,
                  mark_steps: Any = None, allow_overlap: Optional[bool] = None) -> OnPodFunction:
    """The same as :func:`on_pod` for source text: a string, or a file the web app or CLI saved.
    ``filename`` and ``line_offset`` say where the text lives, so errors point there."""
    text = textwrap.dedent(source)
    tree = ast.parse(text)
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef)), None)
    if fn is None:
        raise SequenceSourceError("the source has no function definition")
    return _build(fn.name, text, filename, line_offset, _signature_of_source(text), faults, timeout, async_, None,
                  dict(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                       allow_overlap=allow_overlap))


def _build(name: str, text: str, filename: str, line_offset: int, signature: inspect.Signature,
           faults: Optional[Mapping[str, Any]], timeout: Optional[float], async_: Optional[bool],
           wrapped: Optional[Callable[..., Any]], options: Optional[Mapping[str, Any]] = None) -> OnPodFunction:
    try:
        sent, step = extract_step_faults(text)
        for mapping in step.values():
            _faults.parse_faults(mapping)
    except SequenceCompileError as exc:
        raise_at(SequenceCompileError(exc.message, filename=filename, line=exc.line + line_offset, col=exc.col,
                                      fix=exc.fix), filename, exc.line + line_offset)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None
    program = Program(name=name, source=sent, filename=filename, line_offset=line_offset,
                      step_faults={ln + line_offset: m for ln, m in step.items()}, signature=signature)
    try:
        return OnPodFunction(program, faults=faults, timeout=timeout, async_=async_, wrapped=wrapped,
                             **dict(options or {}))
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None


# -- running -----------------------------------------------------------------------------------

def _is_cloud(bp: Any) -> bool:
    from ..transport.cloud import CloudTransport

    return isinstance(getattr(bp, "_transport", None), CloudTransport)


def _loaded(bp: Any) -> Optional[str]:
    return getattr(bp, "_sequence_loaded", None)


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
            f"timed sequences need newer pod firmware (this pod runs {fw}): update it with "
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
    if getattr(caps, "features_rev", 0) and not caps.has("sequence_timing"):
        from ..errors import UnsupportedFeatureError

        fw = getattr(caps, "firmware_version", "") or "unknown"
        raise UnsupportedFeatureError(
            f"the sequence options {', '.join(sorted(options))} need newer pod firmware (this pod runs "
            f"{fw}): update it with `benchpod flash-self`, or leave the options out",
            cmd="sequence", feature="sequence_timing", firmware_version=fw)


def _wiring_of(bp: Any) -> Dict[str, str]:
    """The connection's active wiring as the names a sequence resolves (empty when it has none)."""
    w = getattr(bp, "_wiring", None)
    if w is None:
        try:
            w = bp.wiring
        except Exception:                     # no profile to read: the pod falls back to its default
            return {}
    try:
        return wiring_map(w)
    except (TypeError, ValueError):
        return {}


_plans: Dict[Tuple[str, str], Optional[float]] = {}


def _planned_seconds(program: Program, args: Mapping[str, Any], names: Mapping[str, str],
                     options: Optional[Mapping[str, Any]] = None) -> Optional[float]:
    """The planned length of the body, seconds, from the offline engine when this install has one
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


def _ensure_compiled(bp: Any, wire: SequenceWire, program: Program, force: bool = False) -> None:
    """Compile on the pod unless this connection already holds this exact program."""
    if not force and _loaded(bp) == program.key:
        return
    _require_sequences(bp)
    bp._sequence_loaded = None
    try:
        wire.compile(program.source, line_offset=program.line_offset)
    except FirmwareError as exc:
        if exc.__class__.__name__ == "UnsupportedFeatureError" or error_name(exc) == "unknown_command":
            from ..errors import UnsupportedFeatureError

            raise UnsupportedFeatureError(
                "this pod's firmware has no sequence command (timed sequences need a newer firmware: "
                "update the pod with `benchpod flash-self`)", cmd="sequence", feature="sequence") from None
        raise
    bp._sequence_loaded = program.key


def _failed(program: Program, status: str, fault: SequenceFault) -> SequenceResult:
    return SequenceResult(status=status, faults=[fault], source=program.source)


def run_once(bp: Any, wire: SequenceWire, program: Program, args: Mapping[str, Any],
             timeout: Optional[float], async_: Optional[bool],
             options: Optional[Mapping[str, Any]] = None) -> SequenceResult:
    """Compile if needed, run, read the result. A lost link or a refusal of the program becomes a
    fault in the result; anything else raises."""
    __tracebackhide__ = True
    names = _wiring_of(bp)
    opts = dict(options or {})
    _require_timing(bp, opts)
    planned = _planned_seconds(program, args, names, opts)
    try:
        try:
            _ensure_compiled(bp, wire, program)
            doc = wire.run(args, timeout_s=timeout, async_=async_, cloud=_is_cloud(bp), wiring=names,
                           planned_s=planned, options=opts)
        except FirmwareError as exc:
            if error_name(exc) != NO_PROGRAM:
                raise
            _ensure_compiled(bp, wire, program, force=True)       # the pod dropped it: send it again
            doc = wire.run(args, timeout_s=timeout, async_=async_, cloud=_is_cloud(bp), wiring=names,
                           planned_s=planned, options=opts)
    except WireCompileError as exc:
        raise_at(compile_error(exc, program), *program.where(exc.line))
        raise
    except PodLeaseLostError as exc:
        return _failed(program, "failed", SequenceFault(cat="connection", message=str(exc), code=exc.code))
    except (PodBusyError, DeviceBusyError):
        raise
    except TransportError as exc:
        return _failed(program, "failed", SequenceFault(
            cat="connection", message=f"lost the pod during the run ({exc}); the pod runs `finally` itself"))
    except FirmwareError as exc:
        # The pod checks every step before anything moves. A step the program gets wrong (a bad
        # argument, an unknown name) is a compile error at its line; a step a gate would refuse (a
        # lease, a limit, no analog board) is a fault in the result, with the gate's own code.
        # The pod stores file lines (compile's line_offset is added there), in refusals too.
        gate = gate_refusal(exc)
        if gate is not None:
            return _failed(program, "failed", SequenceFault(
                cat="step_error", code=gate.code, message=gate.message, step=gate.step,
                line=gate.line))
        failure = program_failure(exc)
        if failure is not None:
            raise_at(compile_error(failure, program), *program.where(failure.line))
            raise
        v = exc.values if isinstance(exc.values, Mapping) else {}
        if "line" in v or "step" in v:
            return _failed(program, "failed", SequenceFault(
                cat="step_error", code=exc.code, message=str(exc), step=v.get("step"), line=v.get("line")))
        raise
    return SequenceResult.from_json(doc, source=program.source)


def execute(bp: Any, program: Program, args: Mapping[str, Any], *, faults: Optional[Mapping[str, Any]] = None,
            timeout: Optional[float] = None, async_: Optional[bool] = None,
            options: Optional[Mapping[str, Any]] = None, stacklevel: int = 4) -> SequenceResult:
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
        result = run_once(bp, wire, program, args, timeout, async_, options)
        result.attempt = attempt
        outcome = _faults.apply(result, resolver)
        for f in result.faults:
            f.attempt = attempt
        only_retry = bool(outcome.failing) and all(f.action.startswith("retry") for f in outcome.failing)
        if only_retry and attempt <= outcome.retry:
            previous.append(result)
            continue
        break
    result.attempts = previous
    err = _faults.finish(result, outcome, stacklevel=stacklevel)
    if err is not None:
        first = next((f for f in err.faults if f.line), None)
        filename, line = program.where(first.line if first else None)
        raise_at(err, filename, line)
    return result
