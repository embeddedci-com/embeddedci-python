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
from .result import SequenceResult

__all__ = ["SequenceRecorder", "SequenceRecordError", "RecordedReply"]

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: Commands the recorder lets through to the pod untouched: reads the SDK makes for itself.
_PASSTHROUGH = frozenset({"status", "ping"})


class SequenceRecordError(BenchPodError, ValueError):
    """A command that cannot be part of a recorded sequence."""


class RecordedReply(dict):  # type: ignore[type-arg]
    """What a recorded read returns: an empty dict until the block ends, then the step's reply."""

    filled: bool = False


class _Entry:
    def __init__(self, section: str, text: str, site: Tuple[str, int], faults: Optional[Dict[str, Any]],
                 reply: Optional[RecordedReply]) -> None:
        self.section = section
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


class SequenceRecorder:
    """The object ``bp.sequence()`` returns (a context manager). Options as on
    :func:`~embeddedci.benchpod.on_pod`: ``faults``, ``timeout`` (seconds), ``async_``."""

    def __init__(self, pod: Any, *, faults: Optional[Mapping[str, Any]] = None,
                 timeout: Optional[float] = None, async_: Optional[bool] = None) -> None:
        from . import faults as _f

        _f.parse_faults(faults)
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
        m = _builtins.match(req)
        if m is None:
            raise SequenceRecordError(
                f"the command {cmd!r} ({dict(req)}) is not a sequence command, so it cannot be recorded. Do it "
                f"before the `with benchpod.sequence()` block, or write the sequence as an @on_pod function. "
                f"Commands a sequence has: {', '.join(sorted(b.name for b in _builtins.table().builtins))}.")
        reply = RecordedReply() if m.builtin.returns != "none" else None
        self._entries.append(_Entry(self._section, _builtins.render(m), _call_site(),
                                    dict(self._step_faults) if self._step_faults else None, reply))
        return reply if reply is not None else {}

    def sleep(self, seconds: float) -> None:
        """Wait ``seconds`` before the next recorded command: ``seq.sleep(1 * ms)``."""
        self._entries.append(_Entry(self._section, f"sleep({_builtins.render_value(float(seconds), 'seconds')})",
                                    _call_site(), None, None))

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

        def emit(entries: List[_Entry], indent: str) -> None:
            for e in entries:
                lines.append(indent + e.text)
                e.line = len(lines)
                linemap[e.line] = e.site
                if e.faults:
                    step_faults[e.line] = e.faults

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
                       linemap=linemap)

    @property
    def source(self) -> str:
        """The sequence language text of what has been recorded so far."""
        return self._build().source

    def _run(self) -> SequenceResult:
        __tracebackhide__ = True
        program = self._build()
        self._program = program
        result = execute(self._pod, program, {}, faults=self._faults, timeout=self._timeout, async_=self._async,
                         stacklevel=5)
        by_line = {s.line: s for s in result.steps}
        for e in self._entries:
            if e.reply is not None and e.line in by_line and isinstance(by_line[e.line].data, dict):
                e.reply.update(by_line[e.line].data)
                e.reply.filled = True
        return result
