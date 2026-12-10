"""``with bp.sequence() as seq:`` records SDK calls and runs them as one timed sequence.

Inside the block every SDK method that sends one pod command is recorded instead of sent. On
leaving the block the recorded commands become the sequence language (``seq.source``), are
compiled on the pod and run like an ``@on_pod`` function::

    with benchpod.sequence() as seq:
        benchpod.gpio("WAKE").high()          # recorded, not sent
        seq.sleep(1 * ms)
        benchpod.gpio("WAKE").low()
    print(seq.source)
    seq.result.assert_timing(tol=100e-6)

Set up what the sequence needs (pins as outputs, UART, wiring) before the block, as ordinary
calls: only commands that map to a sequence command are allowed inside. A method that needs a
reply halfway or several round trips raises an error that names the command and suggests an
``@on_pod`` function. Reads return a placeholder (a dict) that is filled after the block.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..errors import BenchPodError
from . import builtins as _builtins
from .core import Program, execute
from .measure import parse_capture
from .result import SequenceResult
from .wire import run_options

__all__ = ["SequenceRecorder", "SequenceRecordError", "RecordedReply"]

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: Commands the recorder lets through to the pod untouched: reads the SDK makes for itself.
_PASSTHROUGH = frozenset({"status", "ping", "la_pins"})


class SequenceRecordError(BenchPodError, ValueError):
    """A command that cannot be part of a recorded sequence."""


class RecordedReply(dict):  # type: ignore[type-arg]
    """What a recorded read returns: an empty dict until the block ends, then the step's reply."""

    filled: bool = False


class _Entry:
    def __init__(self, section: str, text: str, site: Tuple[str, int], faults: Optional[Dict[str, Any]],
                 reply: Optional[RecordedReply]) -> None:
        self.section = section
        self.tol: Optional[float] = None
        self.text = text
        self.site = site
        self.faults = faults
        self.reply = reply
        self.line = 0


def _call_site() -> Tuple[str, int]:
    """The first frame outside this package: the user's line."""
    f = sys._getframe(1)
    while f is not None:
        fn = os.path.abspath(f.f_code.co_filename)
        if not fn.startswith(_PKG_DIR + os.sep):
            return f.f_code.co_filename, f.f_lineno
        f = f.f_back  # type: ignore[assignment]
    return "<sequence>", 1


class PinClaims:
    """Turns the SDK's pin requests into sequence calls (shared by the recorder and timeline mode): the
    SDK claims a pin (a mode) and sets levels later, a sequence call carries both. ``_claims`` holds the
    modes seen so far; ``_pod`` is the pod."""

    _pod: Any
    _claims: Dict[int, str]

    def _pin_mode(self, la: int) -> str:
        """The mode of a pin claimed before the block: the pod's own answer."""
        if la in self._claims:
            return self._claims[la]
        try:
            reply = self._pod.command({"cmd": "la_pins", "la": [la]})
        except Exception:
            reply = None
        pins = reply.get("pins") if isinstance(reply, Mapping) else None
        mode = next((p.get("gpio") for p in pins or [] if isinstance(p, Mapping) and p.get("la") == la), None)
        if mode not in ("output", "open_drain"):
            raise SequenceRecordError(
                f"cannot tell whether LA{la} is a push-pull or an open-drain output, so a level on it cannot be "
                f"recorded. Claim the pin inside the block: benchpod.gpio({la}, 'output') or "
                f"benchpod.gpio({la}, 'open_drain').")
        return str(mode)

    def _gpio_requests(self, req: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """The SDK splits a pin into a claim (``mode``, level 0 for an output, released for an
        open-drain) and later level sets (``level`` only). A sequence call is one request with both:
        ``bp.gpio(3).high()``. A group (``la`` a list) becomes one request per pin."""
        las = req.get("la")
        if las is None:
            return [dict(req)]
        out: List[Dict[str, Any]] = []
        for la in las if isinstance(las, (list, tuple)) else [las]:
            one: Dict[str, Any] = {k: v for k, v in req.items() if v is not None}
            one["la"] = la
            mode, level = one.get("mode"), one.get("level")
            if mode is None and level is not None and set(one) <= {"cmd", "la", "level"} and isinstance(la, int):
                mode = self._pin_mode(la)
            if mode in ("output", "open_drain"):
                one["mode"] = mode
                one["level"] = level if level is not None else (0 if mode == "output" else 1)
            if isinstance(la, int):
                if mode == "off":
                    self._claims.pop(la, None)
                elif mode is not None:
                    self._claims[la] = str(mode)
            out.append(one)
        return out


class SequenceRecorder(PinClaims):
    """The object ``bp.sequence()`` returns (a context manager). Options as on
    :func:`~embeddedci.benchpod.on_pod`: ``faults``, ``timeout`` (seconds), ``async_``, and the
    timing options ``require``, ``trigger_out``, ``mark_steps``, ``allow_overlap``, ``start_on`` and
    ``start_timeout``, and the safety options ``safe_state_on`` and ``link_timeout``."""

    def __init__(self, pod: Any, *, faults: Optional[Mapping[str, Any]] = None,
                 timeout: Optional[float] = None, async_: Optional[bool] = None,
                 require: Optional[str] = None, trigger_out: Any = None, mark_steps: Any = None,
                 allow_overlap: Optional[bool] = None, capture: Any = None, start_on: Any = None,
                 start_timeout: Optional[float] = None, safe_state_on: Optional[str] = None,
                 link_timeout: Any = "auto") -> None:
        from . import faults as _f

        _f.parse_faults(faults)
        #: The timing options sent with the run, as the pod takes them.
        self.options = run_options(require=require, trigger_out=trigger_out, mark_steps=mark_steps,
                                   allow_overlap=allow_overlap, start_on=start_on,
                                   start_timeout=start_timeout, safe_state_on=safe_state_on,
                                   link_timeout=link_timeout)
        #: The run's capture (``capture=``), a CaptureSpec or None.
        self.capture = parse_capture(capture)
        self._pod = pod
        self._faults = dict(faults or {})
        self._timeout = timeout
        self._async = async_
        self._entries: List[_Entry] = []
        self._section = "body"
        self._step_faults: Optional[Dict[str, Any]] = None
        self._owner: Optional[int] = None
        self._active = False
        self._program: Optional[Program] = None
        #: Pin modes seen in the block (``{3: "output"}``): a level set after a claim has no mode of its own.
        self._claims: Dict[int, str] = {}
        self.result: Optional[SequenceResult] = None

    # -- the block ------------------------------------------------------------------------

    def __enter__(self) -> "SequenceRecorder":
        if getattr(self._pod, "_recorder", None) is not None:
            raise SequenceRecordError("a with bp.sequence() block is already open on this pod")
        self._pod.capabilities                      # read now: a status request is not allowed inside
        self._owner = threading.get_ident()
        self._pod._recorder = self
        self._active = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        __tracebackhide__ = True
        self._active = False
        self._pod._recorder = None
        if exc_type is not None:
            return False
        self.result = self._run()
        return False

    # -- recording ------------------------------------------------------------------------

    def recording(self) -> bool:
        """True for the thread that opened the block, while it is open."""
        return self._active and threading.get_ident() == self._owner

    def record(self, req: Mapping[str, Any]) -> Any:
        """Called by ``BenchPod.command`` with the request an SDK method wants to send."""
        cmd = req.get("cmd")
        if cmd in _PASSTHROUGH:
            return None
        reqs = self._gpio_requests(req) if cmd == "gpio" else [dict(req)]
        site = _call_site()
        reply: Optional[RecordedReply] = None
        for one in reqs:
            m = _builtins.match(one)
            if m is None:
                raise self._not_a_step(one)
            reply = RecordedReply() if m.builtin.returns != "none" else None
            self._entries.append(_Entry(self._section, _builtins.render(m), site,
                                        dict(self._step_faults) if self._step_faults else None, reply))
        return reply if reply is not None else {}

    @staticmethod
    def _not_a_step(req: Mapping[str, Any]) -> "SequenceRecordError":
        tbl = _builtins.table()
        hint = ""
        if req.get("cmd") == "gpio" and not req.get("la"):
            hint = " A pin read names its pin in a sequence: write an @on_pod function with bp.gpio(pin).read()."
        for item in tbl.not_available:
            if item["name"] == req.get("cmd"):
                hint = f" {item['name']}: {item['reason']}."
        return SequenceRecordError(
            f"the command {req.get('cmd')!r} ({dict(req)}) is not a sequence command, so it cannot be "
            f"recorded.{hint} Do it before the `with benchpod.sequence()` block, or write the sequence as an "
            f"@on_pod function. Commands a sequence has: {', '.join(sorted(b.name for b in tbl.builtins))}.")

    def sleep(self, seconds: float, tol: Optional[float] = None) -> None:
        """Wait ``seconds`` before the next recorded command: ``seq.sleep(1 * ms)``. ``tol`` is the
        tolerance of that command's time (checked in a measured run, see ``capture=``)."""
        e = _Entry(self._section, f"sleep({_builtins.render_value(float(seconds), 'seconds')})",
                   _call_site(), None, None)
        if tol is not None:
            if isinstance(tol, bool) or not isinstance(tol, (int, float)) or tol < 0:
                raise ValueError(f"tol is a time in seconds (50 * us), got {tol!r}")
            e.tol = float(tol)
        self._entries.append(e)

    def at(self, seconds: float) -> None:
        """Wait until ``seconds`` after the start of the sequence: ``seq.at(5 * ms)``."""
        self._entries.append(_Entry(self._section, f"at({_builtins.render_value(float(seconds), 'seconds')})",
                                    _call_site(), None, None))

    @contextlib.contextmanager
    def setup(self) -> Iterator[None]:
        """Commands recorded inside run before the timed body, untimed."""
        prev, self._section = self._section, "setup"
        try:
            yield
        finally:
            self._section = prev

    @contextlib.contextmanager
    def finally_(self) -> Iterator[None]:
        """Commands recorded inside always run last, also after a fault (power off, release pins)."""
        prev, self._section = self._section, "finally"
        try:
            yield
        finally:
            self._section = prev

    @contextlib.contextmanager
    def step_faults(self, **faults: Any) -> Iterator[None]:
        """Fault policy for the commands recorded inside: ``with seq.step_faults(bus="ignore"):``."""
        from . import faults as _f

        _f.parse_faults(faults)
        prev, self._step_faults = self._step_faults, dict(faults)
        try:
            yield
        finally:
            self._step_faults = prev

    # -- the program ----------------------------------------------------------------------

    def _build(self) -> Program:
        import inspect

        lines = ["@on_pod", "def sequence_block(bp):"]
        sections = {s: [e for e in self._entries if e.section == s] for s in ("setup", "body", "finally")}
        linemap: Dict[int, Tuple[str, int]] = {}
        step_faults: Dict[int, Dict[str, Any]] = {}
        step_tols: Dict[int, float] = {}

        def emit(entries: List[_Entry], indent: str) -> None:
            for e in entries:
                lines.append(indent + e.text)
                e.line = len(lines)
                linemap[e.line] = e.site
                if e.faults:
                    step_faults[e.line] = e.faults
                if e.tol is not None:
                    step_tols[e.line] = e.tol

        if sections["setup"]:
            lines.append("    with setup():")
            emit(sections["setup"], "        ")
        if sections["finally"]:
            lines.append("    try:")
            if sections["body"]:
                emit(sections["body"], "        ")
            else:
                lines.append("        pass")
            lines.append("    finally:")
            emit(sections["finally"], "        ")
        elif sections["body"]:
            emit(sections["body"], "    ")
        elif not sections["setup"]:
            lines.append("    pass")
        text = "\n".join(lines) + "\n"
        first = next((e.site for e in self._entries), ("<sequence>", 1))
        return Program(name="sequence_block", source=text, filename=first[0], line_offset=0,
                       step_faults=step_faults, signature=inspect.Signature([inspect.Parameter("bp", inspect.Parameter.POSITIONAL_OR_KEYWORD)]),
                       linemap=linemap, step_tols=step_tols)

    @property
    def source(self) -> str:
        """The sequence language text of what has been recorded so far."""
        return self._build().source

    def _run(self) -> SequenceResult:
        __tracebackhide__ = True
        program = self._build()
        self._program = program
        result = execute(self._pod, program, {}, faults=self._faults, timeout=self._timeout, async_=self._async,
                         options=self.options, capture=self.capture, stacklevel=5)
        by_line = {s.line: s for s in result.steps}
        for e in self._entries:
            if e.reply is not None and e.line in by_line and isinstance(by_line[e.line].data, dict):
                e.reply.update(by_line[e.line].data)
                e.reply.filled = True
        return result
