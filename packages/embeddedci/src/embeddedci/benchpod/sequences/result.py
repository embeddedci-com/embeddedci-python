"""What a sequence run returns: :class:`SequenceResult` with its steps, faults and checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

__all__ = ["SequenceStep", "SequenceFault", "SequenceCheck", "SequenceResult", "SequenceTimingError",
           "Timeline", "PlannedStep"]


def _sec(us: Any) -> Optional[float]:
    return None if us is None else float(us) / 1e6


def _fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    us = seconds * 1e6
    if abs(us) >= 1000:
        return f"{us / 1000:.3f} ms"
    return f"{us:.0f} us"


@dataclass
class SequenceStep:
    """One step as the pod ran it. Times are seconds since the start of the body (``t0``);
    setup steps have none. ``late`` is how far the step started after its planned time."""

    i: int
    line: int
    cmd: str
    section: str = "body"
    planned: Optional[float] = None
    issued: Optional[float] = None
    end: Optional[float] = None
    late: Optional[float] = None
    ok: bool = True
    data: Any = None
    #: True when the pod ran the whole command at the step's deadline (every step in this release).
    unsplit: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceStep":
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0), cmd=str(d.get("cmd", "")),
                   section=str(d.get("sec", "body")), planned=_sec(d.get("planned_us")),
                   issued=_sec(d.get("issued_us")), end=_sec(d.get("end_us")),
                   late=_sec(d.get("late_us")), ok=d.get("ok", True) is not False, data=d.get("data"),
                   unsplit=bool(d.get("unsplit", False)), raw=dict(d))


#: Who owns each fault category (bench = the BenchPod or the SDK side, dut = the device under
#: test). The pod reports the category; the owner picks verdict ``error`` or ``failed``.
FAULT_OWNERS = {
    "step_error": "bench", "timing": "bench", "start_timeout": "bench", "capture": "bench",
    "connection": "bench", "unsplit": "bench",
    "wait_timeout": "dut", "expect": "dut", "bus": "dut", "power": "dut",
}


@dataclass
class SequenceFault:
    """A problem during a run: ``cat`` (category), ``step`` and ``line`` where known, the BP
    ``code`` when there is one. :attr:`action` and :attr:`level` say what the fault policy did
    with it (``"fail"``, ``"warn"``, ``"ignore"`` or ``"retry(n)"``, and which level decided)."""

    cat: str
    message: str = ""
    step: Optional[int] = None
    line: Optional[int] = None
    code: str = ""
    action: str = ""
    level: str = ""
    #: The attempt of a retried sequence this fault belongs to (1 for the first run).
    attempt: int = 1
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def owner(self) -> str:
        """``"bench"`` or ``"dut"``."""
        return FAULT_OWNERS.get(self.cat, "bench")

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceFault":
        step, line = d.get("step"), d.get("line")
        return cls(cat=str(d.get("cat", "step_error")), message=str(d.get("message", "") or ""),
                   step=None if step is None else int(step), line=None if line is None else int(line),
                   code=str(d.get("code", "") or ""), raw=dict(d))

    def __str__(self) -> str:
        where = []
        if self.step is not None:
            where.append(f"step {self.step}")
        if self.line:
            where.append(f"line {self.line}")
        head = f"{self.cat}" + (f" ({', '.join(where)})" if where else "")
        code = f" {self.code}:" if self.code else ":"
        return f"{head}{code} {self.message}".rstrip(":").rstrip()


@dataclass
class SequenceCheck:
    """One ``check(...)``: where it is, whether it held, and its message."""

    line: int
    ok: bool
    message: str = ""

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceCheck":
        return cls(line=int(d.get("line", 0) or 0), ok=d.get("ok", True) is not False,
                   message=str(d.get("message", "") or ""))


class SequenceTimingError(AssertionError):
    """:meth:`SequenceResult.assert_timing`: steps started later than the tolerance."""


@dataclass
class SequenceResult:
    """The outcome of calling an ``@on_pod`` function or leaving a ``with bp.sequence()`` block.

    ``value`` is what the function returned, ``status`` is ``"done"``, ``"failed"``,
    ``"aborted"`` or ``"refused"``. ``verdict`` is what the fault policy made of it: ``"passed"``,
    ``"failed"`` (a DUT fault), ``"error"`` (a bench fault; pytest reports ERROR) or
    ``"inconclusive"`` (the run stopped early without a failing fault). A failing verdict raises
    when the function is called, so a result you hold normally passed; ``faults`` lists every fault
    whatever the policy did.

    ``attempts`` holds the earlier results of a retried run (``retry(n)`` policy); ``attempt`` is
    this one's number (1 for no retry).
    """

    status: str = "done"
    value: Any = None
    steps: List[SequenceStep] = field(default_factory=list)
    faults: List[SequenceFault] = field(default_factory=list)
    checks: List[SequenceCheck] = field(default_factory=list)
    source: str = ""
    run_id: int = 0
    verdict: str = "passed"
    attempt: int = 1
    attempts: List["SequenceResult"] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, doc: Mapping[str, Any], *, source: str = "") -> "SequenceResult":
        return cls(status=str(doc.get("status", "done")), value=doc.get("value"),
                   steps=[SequenceStep.from_json(s) for s in doc.get("steps") or [] if isinstance(s, dict)],
                   faults=[SequenceFault.from_json(f) for f in doc.get("faults") or [] if isinstance(f, dict)],
                   checks=[SequenceCheck.from_json(c) for c in doc.get("checks") or [] if isinstance(c, dict)],
                   source=source, run_id=int(doc.get("run_id", 0) or 0), raw=dict(doc))

    @property
    def ok(self) -> bool:
        """True when the verdict is ``"passed"``."""
        return self.verdict == "passed"

    def timeline(self) -> str:
        """The steps as a text table: planned, issued and end times and how late each started."""
        rows = [("step", "line", "section", "command", "planned", "issued", "late", "end", "ok")]
        for s in self.steps:
            rows.append((str(s.i), str(s.line), s.section, s.cmd, _fmt_time(s.planned), _fmt_time(s.issued),
                         _fmt_time(s.late), _fmt_time(s.end), "yes" if s.ok else "NO"))
        return _table(rows)

    def assert_timing(self, tol: float = 100e-6) -> None:
        """Raise :class:`SequenceTimingError` when a body step started more than ``tol`` seconds
        after its planned time (``tol=100 * us``); the message lists the worst steps. In this
        release timing is measured, not enforced, so this is where a test says how much it
        accepts."""
        timed = [s for s in self.steps if s.late is not None]
        bad = sorted((s for s in timed if s.late > tol), key=lambda s: s.late or 0.0, reverse=True)
        if not bad:
            return
        lines = [f"{len(bad)} of {len(timed)} steps started more than {_fmt_time(tol)} late "
                 f"(worst first):"]
        for s in bad[:5]:
            lines.append(f"  step {s.i} line {s.line} {s.cmd}: planned {_fmt_time(s.planned)}, "
                         f"issued {_fmt_time(s.issued)}, late {_fmt_time(s.late)}")
        if len(bad) > 5:
            lines.append(f"  ... and {len(bad) - 5} more")
        raise SequenceTimingError("\n".join(lines))


def _table(rows: List[Tuple[str, ...]]) -> str:
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    out = []
    for n, r in enumerate(rows):
        out.append("  ".join(cell.rjust(widths[c]) if c in (0, 1, 4, 5, 6, 7) else cell.ljust(widths[c])
                             for c, cell in enumerate(r)).rstrip())
        if n == 0:
            out.append("  ".join("-" * w for w in widths))
    return "\n".join(out)


@dataclass
class PlannedStep:
    """A step as planned without a pod (:meth:`OnPodFunction.timeline`)."""

    i: int
    line: int
    cmd: str
    section: str = "body"
    planned: Optional[float] = None
    #: A refusal that needs no live pod (a step that cannot be timed, a time that goes backwards).
    refusal: str = ""
    #: The JSON command the pod will send for the step (``{"cmd": "gpio", "la": 5, ...}``).
    request: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "PlannedStep":
        """``cmd`` is the call (``gpio.high``) when the engine names it, else the command's verb."""
        req = d.get("request")
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0),
                   cmd=str(d.get("builtin") or d.get("cmd", "")),
                   section=str(d.get("section") or d.get("sec") or "body"), planned=_sec(d.get("planned_us")),
                   refusal=str(d.get("refusal", "") or ""), request=dict(req) if isinstance(req, dict) else {})


@dataclass
class Timeline:
    """The planned steps and times of a function for given arguments, from the offline engine."""

    steps: List[PlannedStep] = field(default_factory=list)
    refusals: List[Dict[str, Any]] = field(default_factory=list)
    #: Where the body ends, seconds (a trailing ``sleep`` counts); None when the engine did not say.
    total: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> "Timeline":
        return cls(steps=[PlannedStep.from_json(s) for s in doc.get("steps") or [] if isinstance(s, dict)],
                   refusals=[r for r in doc.get("refusals") or [] if isinstance(r, dict)],
                   total=_sec(doc.get("total_us")), raw=dict(doc))

    @property
    def duration(self) -> float:
        """Planned end of the body, seconds: the engine's total when it gives one, else the time of
        the last step."""
        last = max((s.planned or 0.0 for s in self.steps if s.section != "setup"), default=0.0)
        return max(last, self.total or 0.0)

    def __str__(self) -> str:
        rows = [("step", "line", "section", "command", "planned")]
        for s in self.steps:
            rows.append((str(s.i), str(s.line), s.section, s.cmd, _fmt_time(s.planned)))
        text = _table([r + ("",) * 0 for r in rows])
        for r in self.refusals:
            text += f"\nrefused: line {r.get('line', '?')}: {r.get('message', '')}"
        return text
