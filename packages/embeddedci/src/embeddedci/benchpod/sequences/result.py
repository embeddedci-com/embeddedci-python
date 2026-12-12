"""What a sequence run returns: :class:`SequenceResult` with its steps, faults and checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from .measure import SequenceCapture
from .checks import CheckResult

__all__ = ["SequenceStep", "SequenceCapture", "CheckResult", "SequenceFault", "SequenceCheck", "SequencePrint", "SequenceResult", "SequenceTimingError",
           "SequenceTiming", "FpgaTiming", "FpgaBroken", "YieldInfo", "TriggerOut", "StartOn", "Plan", "PlannedStep", "FlowStep",
           "StepStats", "StepsTruncated", "MonitorStats", "SafeStateReport", "LinkReport", "MaxDurationEntry",
           "PlannedMonitor"]

#: The timing levels a body step runs at (``level`` on a step), best timing first.
LEVELS = ("hard", "bounded", "best_effort")
#: The commands of the result's wait entries: an edge wait (or a polled wait on a condition, which has no pin),
#: a UART wait and a CAN wait. They are what ``SequenceStep.is_wait`` means.
WAIT_CMDS = ("wait_for", "uart.wait_for", "can.wait_for")


def _sec(us: Any) -> Optional[float]:
    return None if us is None else float(us) / 1e6


def _ns(ns: Any) -> Optional[float]:
    return None if ns is None else float(ns) / 1e9


def _read_value(data: Any) -> Any:
    """A step's ``value``: the number of a single-value reply (``{"value": 1.6}``), else the reply itself."""
    if isinstance(data, Mapping) and set(data) == {"value"} and isinstance(data["value"], (int, float)):
        return data["value"]
    return data


def _opt_int(v: Any) -> Optional[int]:
    return None if v is None or isinstance(v, bool) else int(v)


def _level_text(level: str, unsplit: bool = False) -> str:
    """The LEVEL column: the level the pod reported; a step of an older pod that ran its whole
    command (``unsplit``) is best effort; ``-`` for setup and ``finally`` steps and unknowns."""
    return level or ("best_effort" if unsplit else "-")


def format_time(seconds: Optional[float]) -> str:
    """A time in the unit that reads best, three significant digits: ``800 ns``, ``3.2 us``, ``10 ms``,
    ``1.25 s``. The one formatter for messages, tables and the CLI; ``-`` for None."""
    if seconds is None:
        return "-"
    a = abs(seconds)
    if a == 0:
        return "0 us"
    for unit, scale in (("ns", 1e-9), ("us", 1e-6), ("ms", 1e-3), ("s", 1.0)):
        if a < scale * 1000 or unit == "s":
            text = f"{seconds / scale:.3g}"
            if "e" in text:                                   # 999.9 rounds up to 1e+03: the next unit
                continue
            return f"{text} {unit}"
    return f"{seconds:.3g} s"


_fmt_effect = format_time
_fmt_time = format_time


@dataclass(frozen=True)
class StepRef:
    """A step of the body or of a task: ``task`` is its task's name (``"body"`` for the body) and ``line`` its
    line in your file. ``SequenceStep.waited_for`` is one. ``task_no`` and ``i`` are the pod's numbers for
    the task (0 for the body, else 1 to 3) and the step."""

    task: str = "body"
    line: int = 0
    task_no: int = field(default=0, repr=False)
    i: int = field(default=0, repr=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "StepRef":
        no = _opt_int(d.get("task")) or 0
        return cls(task="body" if not no else f"task {no}", line=_opt_int(d.get("line")) or 0, task_no=no,
                   i=_opt_int(d.get("i")) or 0)

    def __str__(self) -> str:
        return f"line {self.line}" + ("" if self.task == "body" else f" ({self.task})")


@dataclass
class SequenceTask:
    """One ``with task(...)`` of the run (``result.tasks``; pod firmware 4.1.0 or later). ``number`` is
    its number (1 to 3, source order), ``name`` the ``name=`` it was given and ``line``
    the line of the ``with``. ``start`` and ``end`` are seconds since the start of the body (t0). ``outcome`` is
    how it ended: ``"done"`` (its last step ran), ``"cancelled"`` (``cancel_at_end=True`` stopped it when the
    body ended, or another cursor's fault stopped it) or ``"failed"`` (its own fault stopped every cursor)."""

    number: int
    name: Optional[str] = None
    line: int = 0
    start: Optional[float] = None
    end: Optional[float] = None
    outcome: str = "done"
    #: The steps this task ran (set when the task belongs to a result).
    steps: List["SequenceStep"] = field(default_factory=list, repr=False, compare=False)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceTask":
        name = d.get("name")
        return cls(number=_opt_int(d.get("task")) or 0, name=name if isinstance(name, str) else None,
                   line=_opt_int(d.get("line")) or 0, start=_sec(d.get("start_us")), end=_sec(d.get("end_us")),
                   outcome=str(d.get("end", "done") or "done"), raw=dict(d))

    @property
    def done(self) -> bool:
        """True when the task ran to its last step."""
        return self.outcome == "done"

    @property
    def cancelled(self) -> bool:
        """True when the task was stopped before its last step (the body ended, or another cursor faulted)."""
        return self.outcome == "cancelled"

    @property
    def failed(self) -> bool:
        """True when this task's own fault stopped the run."""
        return self.outcome == "failed"

    def __str__(self) -> str:
        label = f'"{self.name}" ' if self.name else ""
        return (f"task {self.number} {label}(line {self.line}): {self.outcome}, "
                f"from {_fmt_time(self.start)} to {_fmt_time(self.end)}")


class TaskList(list):  # type: ignore[type-arg]
    """``result.tasks``: a list of :class:`SequenceTask` that also takes a name: ``result.tasks["heartbeat"]``."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            for t in self:
                if t.name == key:
                    return t
            raise KeyError(f"no task named {key!r} (this run had: {', '.join(repr(t.name) for t in self) or 'none'})")
        return super().__getitem__(key)


def _section(value: Any) -> str:
    """The pod calls the untimed part ``setup``; the SDK calls it ``prepare`` (``with prepare():``)."""
    name = str(value)
    return "prepare" if name == "setup" else name


@dataclass
class SequenceStep:
    """One step as the pod ran it. Times are seconds since the start of the body (``t0``);
    setup steps have none. ``late`` is how far the step started after its planned time."""

    i: int
    line: int
    cmd: str
    section: str = "body"
    planned: Optional[float] = None
    started: Optional[float] = None
    end: Optional[float] = None
    late: Optional[float] = None
    ok: bool = True
    #: What the step returned: the number of a read (an ADC read in volts, a pin read as 0 or 1) and of a
    #: call that reports one value, else the call's reply (see ``reply``).
    value: Any = None
    #: The pod's whole reply for the step (a dict such as ``{"value": 1.6}`` or ``bp.power_status()``'s fields);
    #: None when the call had no reply. ``value`` is ``reply["value"]`` when that is the only key.
    reply: Any = None
    #: True when the pod ran the whole command at the step's deadline (a best-effort step).
    unsplit: bool = False
    #: The timing level of a body step: ``"hard"`` (the FPGA applies frames armed before the deadline,
    #: pod firmware 4.1.0 or later), ``"bounded"`` (only a write the pod built before the run happens at the
    #: deadline) or ``"best_effort"``; ``""`` for setup and ``finally`` steps and for results of
    #: firmware without timing levels.
    level: str = ""
    #: The pod resource the step uses (``"fpga"``, ``"stepper"``, ...); ``""`` when not reported.
    resource: str = ""
    #: Bounded steps: when the change reached the pin, seconds since the start of the body (the
    #: issue time plus the write's latency).
    effect: Optional[float] = None
    #: Bounded steps: how long the pod kept interrupts off for the step's write, seconds.
    masked: Optional[float] = None
    #: Bounded steps: how late the write started, nanoseconds (``late`` is the same in seconds,
    #: at the resolution of ``late_us``).
    late_ns: Optional[int] = None
    #: Hard steps: when the effect happened on the FPGA's counter, in 24 MHz clocks, on the same scale as
    #: ``timing.fpga.t0_ts``; None for other steps (and for a hard step that ran bounded).
    fpga_ticks: Optional[int] = None
    #: A hard step whose arm failed or came too late: it ran bounded instead, late (``level`` stays
    #: ``"hard"``). The run has a ``timing`` fault with ``guarantee_broken`` for it.
    ran_bounded: bool = False
    #: A hard step that landed off its plan by more than one FPGA clock (84 ns with the counter's sync),
    #: was deferred by a frame on the link, or was not applied as armed.
    guarantee_broken: bool = False
    #: With ``allow_overlap``: the step this one collides with (a schedule conflict that ran anyway).
    overlapped_with: Optional[int] = None
    #: True for a ``trigger_out`` step.
    trigger: bool = False
    #: True when the step had no ``sleep`` or ``at`` before it and the pod moved it after the previous
    #: step on its resource (``planned`` is the moved time).
    chained: bool = False
    #: Measured runs (``capture=``): when the step's effect was seen in the capture, seconds since t0,
    #: or None (not captured, nothing matched, or a command the capture cannot see).
    measured: Optional[float] = None
    #: A pulse's width as captured, seconds.
    measured_width: Optional[float] = None
    #: The end of what the step did on the pins: a pulse's trailing edge, the end of a decoded frame.
    measured_end: Optional[float] = None
    #: A frame step (spi.xfer, i2c.write, uart): True when the decoded bytes equal the bytes sent,
    #: False when they differ, None when not decoded.
    measured_ok: Optional[bool] = None
    #: ``measured`` minus ``planned``, seconds.
    measured_offset: Optional[float] = None
    #: Measured runs: the capture should show this step (a pin write, a frame) and nothing in it matched.
    #: ``assert_timing`` cannot then fall back to the pod's own lateness for it.
    capture_missed: bool = False
    #: The step's tolerance from ``sleep(..., tol=)``, seconds.
    tol: Optional[float] = None
    #: A ``bp.wait_for`` step (``cmd == "wait_for"``): the LA channel it watched, the edge it waited for
    #: (``"rising"``, ``"falling"`` or ``"edge"``) and its timeout, seconds.
    la: Optional[int] = None
    edge: str = ""
    timeout: Optional[float] = None
    #: A wait that saw its edge: when the edge happened, seconds since t0 (on the FPGA's clock when
    #: ``fpga_ticks`` is set), and how long the wait took from setting the edge latch, seconds.
    event_time: Optional[float] = None
    waited: Optional[float] = None
    #: A wait whose edge the pod saw later than its detection time (a step before the wait raised the pin
    #: early in its write): the steps after the wait moved by this much, seconds.
    seen_late: Optional[float] = None
    #: A wait whose edge time is when the pod saw the edge, because the FPGA sync edges failed
    #: (``fpga_ticks`` is None).
    edge_from_poll: bool = False
    #: The first step after a wait (or after ``start_on``'s edge) that was planned closer than the reaction
    #: time and moved to it (``planned`` is the moved time).
    after_edge: bool = False
    #: Control flow: the iteration numbers of the loops around this occurrence, outermost first (a ``while``
    #: loop counts its passes from 0 like a ``for``); empty outside loops. With control flow ``steps`` lists
    #: every occurrence of a step, ``i`` is the step's index in the program (``static``).
    iter: Tuple[int, ...] = ()
    #: Control flow: how far jumps and late decisions moved the timeline before this occurrence, seconds (0
    #: when they did not). ``planned`` and the other times are on the run's own timeline; ``planned - anchor``
    #: is the step's offset in the program.
    anchor: float = 0.0
    #: The step was planned less than 20 us after the decision before it (an ``if``, a loop's end test, a
    #: deadline's expiry) and moved later (``planned`` is the moved time).
    after_decision: bool = False
    #: A ``with deadline`` block or a polled ``bp.wait_for(condition, ...)``: True when it ran out (a wait
    #: that ran out is a ``wait_timeout`` fault), False when the loop ended or the condition was met first.
    expired: Optional[bool] = None
    #: The call that made the step (``"gpio.high"``), from the plan; set in measured runs, else "".
    call: str = ""
    #: Tasks (pod firmware 4.1.0 or later): the name of the task the step belongs to, ``"body"`` for a
    #: step of the body (an unnamed task is ``"task 1"``, ``"task 2"``...). A task's steps have ``section == "body"``.
    task: str = "body"
    #: The pod's number for ``task``: 0 for the body, else 1 to 3 (source order).
    task_no: int = field(default=0, repr=False)
    #: Tasks: the step this one waited for because both needed the pod at the same time (its start slipped
    #: behind it); None when it did not wait for another cursor's step.
    waited_for: Optional["StepRef"] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.iter = tuple(int(x) for x in self.iter or ())

    #: The fields that describe how the pod's executor ran the step, not what the test asked for. They can change
    #: with the firmware; :attr:`diagnostics` lists them.
    _DIAGNOSTIC = ("unsplit", "resource", "effect", "masked", "late_ns", "fpga_ticks", "ran_bounded", "guarantee_broken",
                   "overlapped_with", "chained", "capture_missed", "seen_late", "edge_from_poll", "after_edge",
                   "after_decision", "anchor", "iter", "task_no", "measured_end", "measured_ok", "tol")

    @property
    def diagnostics(self) -> Dict[str, Any]:
        """How the pod ran the step: the executor's own numbers (masked interrupt time, FPGA timestamps, moved
        starts...). Only the ones that are set. Unstable: they follow the firmware, so do not build tests on them."""
        out: Dict[str, Any] = {}
        for name in self._DIAGNOSTIC:
            if name == "late_ns":
                continue                     # ``late`` already has the nanoseconds
            v = getattr(self, name)
            if v not in (None, False, 0, 0.0, "", ()):
                out[name] = v
        return out

    def __repr__(self) -> str:
        parts = [f"line={self.line}", f"call={(self.call or self.cmd)!r}"]
        if self.level:
            parts.append(f"level={self.level!r}")
        if self.task != "body":
            parts.append(f"task={self.task!r}")
        parts += [f"planned={self.planned!r}", f"late={self.late!r}", f"ok={self.ok}"]
        return f"SequenceStep({', '.join(parts)})"

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceStep":
        late_ns = _opt_int(d.get("late_ns"))
        # late_us is whole microseconds; late_ns (bounded steps) is finer
        late = late_ns / 1e9 if late_ns is not None else _sec(d.get("late_us"))
        wait = str(d.get("cmd", "")) in WAIT_CMDS
        waitkw: Dict[str, Any] = {}
        if wait:                       # a UART or CAN wait, or a polled one, has no pin: la is None
            waitkw = dict(la=_opt_int(d.get("la")), edge=str(d.get("edge", "") or ""),
                          timeout=_sec(d.get("timeout_us")), event_time=_sec(d.get("measured_us")),
                          waited=_sec(d.get("waited_us")), seen_late=_sec(d.get("seen_late_us")),
                          edge_from_poll=d.get("edge_from_poll") is True)
        elif str(d.get("cmd", "")) == "deadline":
            waitkw = dict(waited=_sec(d.get("waited_us")))
        flowkw: Dict[str, Any] = dict(
            iter=tuple(int(x) for x in d.get("iter") or [] if isinstance(x, int) and not isinstance(x, bool)),
            anchor=(_sec(d.get("anchor_us")) or 0.0), after_decision=d.get("after_decision") is True,
            expired=d.get("expired") if isinstance(d.get("expired"), bool) else None)
        cw = d.get("collided_with")
        flowkw["task_no"] = _opt_int(d.get("task")) or 0
        flowkw["task"] = "body" if not flowkw["task_no"] else f"task {flowkw['task_no']}"
        flowkw["waited_for"] = StepRef.from_json(cw) if isinstance(cw, dict) else None
        return cls(**waitkw, **flowkw, after_edge=d.get("after_edge") is True, i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0), cmd=str(d.get("cmd", "")),
                   section=_section(d.get("sec", "body")), planned=_sec(d.get("planned_us")),
                   started=_sec(d.get("issued_us")), end=_sec(d.get("end_us")),
                   late=late, ok=d.get("ok", True) is not False, value=_read_value(d.get("data")), reply=d.get("data"),
                   unsplit=bool(d.get("unsplit", False)), level="wait" if wait else str(d.get("level", "") or ""),
                   resource=str(d.get("resource", "") or ""), effect=_sec(d.get("effect_us")),
                   masked=_ns(d.get("masked_ns")), late_ns=late_ns, fpga_ticks=_opt_int(d.get("fpga_ts")),
                   ran_bounded=d.get("ran_bounded") is True, guarantee_broken=d.get("guarantee_broken") is True,
                   overlapped_with=_opt_int(d.get("conflict_with")), trigger=bool(d.get("trigger", False)),
                   chained=bool(d.get("chained", False)), raw=dict(d))

    @property
    def bounded(self) -> bool:
        """True when the step ran at the ``bounded`` level."""
        return self.level == "bounded"

    @property
    def hard(self) -> bool:
        """True when the step was planned at the ``hard`` level (see also :attr:`ran_bounded`)."""
        return self.level == "hard"

    @property
    def static(self) -> int:
        """The step's index in the program (the same as ``i``): with control flow one step has many
        occurrences in ``result.steps``, each with its own ``iter``."""
        return self.i

    @property
    def is_wait(self) -> bool:
        """True for a wait entry: ``bp.wait_for`` (an edge or a polled condition), ``bp.uart.wait_for`` or
        ``bp.can.wait_for``."""
        return self.cmd in WAIT_CMDS

    @property
    def is_deadline(self) -> bool:
        """True for the entry of a ``with deadline(...)`` block (``expired`` says whether it ran out)."""
        return self.cmd == "deadline"

    @property
    def wait_kind(self) -> str:
        """What a wait entry waited for: ``"edge"`` (a pin), ``"poll"`` (a condition read until true),
        ``"uart"`` or ``"can"``; ``""`` for any other step."""
        if self.cmd == "uart.wait_for":
            return "uart"
        if self.cmd == "can.wait_for":
            return "can"
        if self.cmd == "wait_for":
            return "edge" if self.la is not None or self.edge else "poll"
        return ""

    @property
    def _edge_seen(self) -> bool:
        """True for a wait that saw its edge."""
        return self.is_wait and self.ok and self.event_time is not None


#: Who owns each fault category (bench = the BenchPod or the SDK side, dut = the device under
#: test). The pod reports the category; the owner picks verdict ``error`` or ``failed``.
FAULT_OWNERS = {
    "step_error": "bench", "timing": "bench", "start_timeout": "bench", "capture": "bench",
    "connection": "bench", "unsplit": "bench",
    "wait_timeout": "dut", "expect": "dut", "bus": "dut", "power": "dut",
    # a `with deadline(T, fault=True)` that ran out: the test's own limit on the DUT (the pod reports it
    # only when the test asked for the fault, so it fails by default like wait_timeout)
    "deadline": "dut",
    # phase 5b (safety): a monitor's condition failed, an output stayed on past its max_duration (both are the
    # test's own limits on the DUT); a safe_state step that failed is the bench's
    "monitor": "dut", "max_duration": "dut", "safe_state": "bench",
    # a capture step with require_trigger=True whose trigger edge did not come: the DUT did not do its part
    "capture_timeout": "dut",
}


@dataclass
class SequenceFault:
    """A problem during a run: ``category`` (``cat`` on the wire), ``step`` and ``line`` where known, the BP
    ``code`` when there is one. :attr:`action` and :attr:`level` say what the fault policy did
    with it (``"fail"``, ``"warn"``, ``"ignore"`` or ``"retry(n)"``, and which level decided)."""

    category: str
    message: str = ""
    step: Optional[int] = None
    line: Optional[int] = None
    code: str = ""
    action: str = ""
    level: str = ""
    #: The attempt of a retried sequence this fault belongs to (1 for the first run).
    attempt: int = 1
    #: A ``timing`` fault from a tolerance the test gave (``sleep(tol=)``, ``assert_timing(tol=)``):
    #: it fails by default, where a bounded step's plain lateness only warns.
    tol: Optional[float] = None
    #: A hard step missed its guarantee (off its plan by more than one FPGA clock, deferred, collided,
    #: replaced, not applied, or ran bounded). Fails by default, whatever the tolerance.
    guarantee_broken: bool = False
    #: Tasks: the name of the task whose step faulted (its entry in ``result.tasks`` has ``outcome == "failed"``),
    #: ``"body"`` for the body or a fault that belongs to no step.
    task: str = "body"
    task_no: int = field(default=0, repr=False)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __repr__(self) -> str:
        return f"SequenceFault({self.category!r}, line={self.line}, {self.message!r}, action={self.action!r})"

    @property
    def owner(self) -> str:
        """``"bench"`` or ``"dut"``."""
        return FAULT_OWNERS.get(self.category, "bench")

    @property
    def monitor(self) -> Optional[int]:
        """A ``monitor`` fault: the index of the monitor (``result.monitors[i].m``) that tripped."""
        return _opt_int(self.raw.get("monitor", self.raw.get("m")))

    @property
    def max_misses_exceeded(self) -> bool:
        """A ``timing`` fault that is the miss after ``max_misses`` (the pod stopped the body for it)."""
        return self.raw.get("max_misses_exceeded") is True

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceFault":
        step, line = d.get("step"), d.get("line")
        return cls(category=str(d.get("cat", "step_error")), message=str(d.get("message", "") or ""),
                   step=None if step is None else int(step), line=None if line is None else int(line),
                   code=str(d.get("code", "") or ""), guarantee_broken=d.get("guarantee_broken") is True,
                   raw=dict(d))

    def describe(self, wiring_names: Optional[Mapping[str, str]] = None, path: str = "",
                 where_of: Optional[Any] = None) -> str:
        """The fault in one line, in the test's words: the line, the category and the message, with times in
        natural units and the pin names of the wiring (``READY (LA4)``)."""
        from .messages import polish

        if self.line and where_of is not None:
            wfile, wline = where_of(self.line)
            path, line = (wfile or path), wline
        else:
            line = self.line
        where = (f"{path}:{line}: " if path else f"line {line}: ") if self.line else ""
        task = f" (task {self.task})" if self.task != "body" else ""
        code = f"{self.code} " if self.code else ""
        return f"{where}{self.category}{task}: {code}{polish(self.message, wiring_names)}".rstrip(": ")

    def __str__(self) -> str:
        return self.describe()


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


@dataclass
class SequencePrint:
    """One line of ``print(...)`` / ``log(...)`` in the sequence: where it is, when it ran and its text. ``t`` is seconds
    from the body's start (in ``setup`` and ``finally``: from the section's start); ``sec`` is ``setup``, ``body``,
    ``finally`` or ``task`` (then ``task`` is the task's number)."""

    line: int
    t: float
    text: str = ""
    sec: str = "body"
    task: Optional[int] = None

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequencePrint":
        task = d.get("task")
        return cls(line=int(d.get("line", 0) or 0), t=float(d.get("t_us", 0) or 0) * 1e-6, text=str(d.get("text", "") or ""),
                   sec=str(d.get("sec", "body") or "body"), task=int(task) if isinstance(task, int) else None)

    def __str__(self) -> str:
        return f"{_fmt_time(self.t)}  line {self.line}: {self.text}"


class SequenceTimingError(AssertionError):
    """:meth:`SequenceResult.assert_timing`: steps started later than the tolerance."""


@dataclass
class FpgaBroken:
    """``result.timing.fpga.broken``: the hard steps that did not hold their plan (only present when one
    did not). ``off_plan`` counts steps whose edge was off the plan, ``flags`` steps whose check flags
    were raised, ``not_applied`` steps whose outputs the FPGA did not apply, ``failed`` steps that
    failed, and ``off_max_ns`` is the largest miss in nanoseconds."""

    off_plan: int = 0
    flags: int = 0
    not_applied: int = 0
    failed: int = 0
    off_max_ns: int = 0

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "FpgaBroken":
        return cls(off_plan=int(d.get("off_plan", 0) or 0), flags=int(d.get("flags", 0) or 0),
                   not_applied=int(d.get("not_applied", 0) or 0), failed=int(d.get("failed", 0) or 0),
                   off_max_ns=int(d.get("off_max_ns", 0) or 0))


@dataclass
class YieldInfo:
    """``result.timing.yield_info``: how the pod's own work went between the steps of a run (the pod's
    ``timing.yield``). ``tick`` ticks given to the network and watchdog, ``mon_sleep`` sleeps to the next
    monitor sample, ``served`` pings and ``sequence`` ``status``/``abort`` lines answered during the run,
    ``busy`` other commands that had to wait (they are answered after the run), ``busy_kind`` the last
    waiting command's kind (15 a command other than ping, 14 one on a sync run's own connection, 13 more
    pings than one answer, 12 commands held aside, 1 a console line, 2 a cloud command, 3 a connection's
    close, 4 to 10 a tunnel reset or an update step). ``serve_max_ns`` is the longest answer,
    ``serve_parts_ns`` its parts (diagnostics: before it, taking it off the queue, handling it) and
    ``head`` the first bytes of the last waiting command (diagnostics)."""

    tick: int = 0
    mon_sleep: int = 0
    served: int = 0
    busy: int = 0
    busy_kind: int = 0
    serve_max_ns: Optional[int] = None
    serve_parts_ns: Optional[List[int]] = None
    head: str = ""

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "YieldInfo":
        parts = d.get("serve_parts_ns")
        return cls(tick=int(d.get("tick", 0) or 0), mon_sleep=int(d.get("mon_sleep", 0) or 0),
                   served=int(d.get("served", 0) or 0), busy=int(d.get("busy", 0) or 0),
                   busy_kind=int(d.get("busy_kind", 0) or 0), serve_max_ns=_opt_int(d.get("serve_max_ns")),
                   serve_parts_ns=[int(x) for x in parts] if isinstance(parts, list) else None,
                   head=str(d.get("head", "") or ""))


@dataclass
class FpgaTiming:
    """``result.timing.fpga``: the FPGA clock of a run with hard steps. ``clk_hz`` is its rate (24 MHz),
    ``t0_ts`` where t0 falls on its counter (the scale of a step's ``fpga_ticks``), ``ppm`` its rate
    against the sequence clock. The ``*_ns`` fields are the executor's own times over the hard steps,
    in nanoseconds: the longest arm (``arm_ns``) and status read (``status_ns``), the least time left
    between an arm's end and its edge (``slack_ns``), the longest preparation of a step (``prep_ns``)
    and its checks alone (``check_ns``), and the least time between a hard step's status read and the
    next hard step's arm (``gap_ns``). ``lead_min_ns`` is the least time from reaching a hard step to its
    edge, at step ``lead_min_step``. ``broken`` (:class:`FpgaBroken`) is set only when a hard step did
    not hold its plan. None when the pod did not report one."""

    clk_hz: int = 24_000_000
    t0_ts: Optional[int] = None
    ppm: Optional[float] = None
    arm_ns: Optional[int] = None
    status_ns: Optional[int] = None
    slack_ns: Optional[int] = None
    prep_ns: Optional[int] = None
    check_ns: Optional[int] = None
    gap_ns: Optional[int] = None
    lead_min_ns: Optional[int] = None
    lead_min_step: Optional[int] = None
    broken: Optional[FpgaBroken] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "FpgaTiming":
        br = d.get("broken")
        ppm = d.get("ppm")
        return cls(clk_hz=int(d.get("clk_hz", 24_000_000) or 24_000_000), t0_ts=_opt_int(d.get("t0_ts")),
                   ppm=None if ppm is None or isinstance(ppm, bool) else float(ppm),
                   arm_ns=_opt_int(d.get("arm_ns")), status_ns=_opt_int(d.get("status_ns")),
                   slack_ns=_opt_int(d.get("slack_ns")), prep_ns=_opt_int(d.get("prep_ns")),
                   check_ns=_opt_int(d.get("check_ns")), gap_ns=_opt_int(d.get("gap_ns")),
                   lead_min_ns=_opt_int(d.get("lead_min_ns")), lead_min_step=_opt_int(d.get("lead_min_step")),
                   broken=FpgaBroken.from_json(br) if isinstance(br, dict) else None, raw=dict(d))


@dataclass
class SequenceTiming:
    """The run's timing summary (``result.timing``): how the bounded and hard steps did. Times in seconds."""

    #: How many body steps ran at the ``bounded`` level (the hard ones are counted in ``hard_steps``).
    bounded_steps: int = 0
    #: How many body steps ran at the ``hard`` level.
    hard_steps: int = 0
    #: The FPGA clock summary of a run with hard steps (:class:`FpgaTiming`); None without hard steps,
    #: and when the pod could not sync the FPGA clock (the hard steps then ran bounded).
    fpga: Optional["FpgaTiming"] = None
    #: The latest start of a bounded or hard step after its planned time, and which step it was.
    max_late: Optional[float] = None
    max_late_step: Optional[int] = None
    #: The longest the pod kept interrupts off for one bounded step's write.
    max_masked: Optional[float] = None
    #: The longest stretch the pod spent recording steps' state between writes (it does that only when no
    #: masked window is due within 50 us), when it reports it.
    max_post: Optional[float] = None
    #: Control flow: how many times the pod moved the timeline because a decision came late (a slow read
    #: before it, a best-effort step that ran long), and the largest move, seconds. The next step then keeps
    #: its time from the decision instead of running late (its ``anchor`` says where the timeline was).
    late_decisions: int = 0
    late_decision_max: Optional[float] = None
    #: Phase 5b: the timing misses that count for ``max_misses`` (a bounded step late past its bound, a hard
    #: step off its plan), the run option's value when set, the executor's busy share of the body (percent),
    #: the monitors total CPU time (ns) and how often the pod gave the network and the watchdog a tick
    #: in a stretch of steps closer than 1.5 ms. None when the pod does not report one.
    misses: Optional[int] = None
    max_misses: Optional[int] = None
    load_pct: Optional[float] = None
    monitor_ns: Optional[int] = None
    yields: Optional[int] = None
    #: The pod's ``timing.yield`` (:class:`YieldInfo`); None when the pod does not report one.
    yield_info: Optional[YieldInfo] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceTiming":
        fpga = d.get("fpga")
        load = d.get("load_pct")
        yi = d.get("yield")
        return cls(yield_info=YieldInfo.from_json(yi) if isinstance(yi, dict) else None, misses=_opt_int(d.get("misses")), max_misses=_opt_int(d.get("max_misses")),
                   load_pct=None if load is None or isinstance(load, bool) else float(load),
                   monitor_ns=_opt_int(d.get("monitor_ns")), yields=_opt_int(d.get("yields")),
                   late_decisions=int(d.get("late_decisions", 0) or 0),
                   late_decision_max=_sec(d.get("late_decision_max_us")), bounded_steps=int(d.get("bounded_steps", 0) or 0), hard_steps=int(d.get("hard_steps", 0) or 0),
                   fpga=FpgaTiming.from_json(fpga) if isinstance(fpga, dict) else None,
                   max_late=_sec(d.get("max_late_us")),
                   max_late_step=_opt_int(d.get("max_late_step")), max_masked=_ns(d.get("max_masked_ns")),
                   max_post=_ns(d.get("max_post_ns")), raw=dict(d))


@dataclass
class TriggerOut:
    """The ``trigger_out`` run option's pulse (``result.trigger_out``): where it was, when it
    reached the pin relative to t0 (negative: before), and whether it was issued."""

    #: The LA channel the pulse went to.
    la: Optional[int] = None
    #: When the write started and when the pulse reached the pin, seconds since t0.
    issued: Optional[float] = None
    effect: Optional[float] = None
    #: How late the write started, nanoseconds.
    late_ns: Optional[int] = None
    ok: bool = True
    #: Set when the pulse rode in the write of this step (the first bounded step was too close to t0).
    with_step: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "TriggerOut":
        return cls(la=_opt_int(d.get("la")), issued=_sec(d.get("issued_us")), effect=_sec(d.get("effect_us")),
                   late_ns=_opt_int(d.get("late_ns")), ok=d.get("ok", True) is not False,
                   with_step=_opt_int(d.get("with_step")), raw=dict(d))


@dataclass
class StartOn:
    """The ``start_on`` run option as it ran (``result.start_on``): t0 was an edge on an LA channel. ``seen``
    is False when no edge came within the timeout (a ``start_timeout`` fault; nothing in the body ran).
    ``waited`` is how long the pod waited for the edge, seconds (None without one) and ``seen_late`` how much
    later than its detection time the pod saw it (t0 moved by that much)."""

    la: Optional[int] = None
    edge: str = "rising"
    #: The run option's timeout, seconds.
    timeout: Optional[float] = None
    seen: bool = False
    waited: Optional[float] = None
    seen_late: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "StartOn":
        return cls(la=_opt_int(d.get("la")), edge=str(d.get("edge", "rising") or "rising"),
                   timeout=_sec(d.get("timeout_us")), seen=d.get("seen") is True, waited=_sec(d.get("waited_us")),
                   seen_late=_sec(d.get("seen_late_us")), raw=dict(d))


@dataclass
class StepStats:
    """What the pod counted of a step that ran more than once, when the result could not list every
    occurrence (:class:`StepsTruncated`): how many times it ran (``count``), how many ended in a fault
    and how late it started (``late_min``, ``late_max``, ``late_mean``; seconds, against each
    occurrence's own planned time)."""

    i: int
    count: int = 0
    faults: int = 0
    late_min: Optional[float] = None
    late_max: Optional[float] = None
    late_mean: Optional[float] = None

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "StepStats":
        return cls(i=int(d.get("i", 0) or 0), count=int(d.get("count", 0) or 0), faults=int(d.get("faults", 0) or 0),
                   late_min=_ns(d.get("late_min_ns")), late_max=_ns(d.get("late_max_ns")),
                   late_mean=_ns(d.get("late_mean_ns")))


@dataclass
class StepsTruncated:
    """``result.steps_truncated``: a run with control flow listed its first 128 step occurrences (then
    each step's last one) and counted the rest. ``dropped`` is how many occurrences are not listed;
    ``per_step`` has the counts of every step that ran more than once. The faults and the checks of the
    run cover every occurrence, listed or not."""

    dropped: int = 0
    per_step: List[StepStats] = field(default_factory=list)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "StepsTruncated":
        return cls(dropped=int(d.get("dropped", 0) or 0),
                   per_step=[StepStats.from_json(x) for x in d.get("per_step") or [] if isinstance(x, dict)])

    def stats(self, i: int) -> Optional[StepStats]:
        """The counts of step ``i`` (its index in the program), or None when it ran once."""
        return next((s for s in self.per_step if s.i == i), None)

    def to_saved(self) -> Dict[str, Any]:
        return {"dropped": self.dropped, "per_step": [
            {"i": s.i, "count": s.count, "faults": s.faults, "late_min": s.late_min, "late_max": s.late_max,
             "late_mean": s.late_mean} for s in self.per_step]}

    @classmethod
    def from_saved(cls, d: Mapping[str, Any]) -> "StepsTruncated":
        return cls(dropped=int(d.get("dropped", 0) or 0), per_step=[
            StepStats(i=int(x["i"]), count=int(x.get("count", 0) or 0), faults=int(x.get("faults", 0) or 0),
                      late_min=x.get("late_min"), late_max=x.get("late_max"), late_mean=x.get("late_mean"))
            for x in d.get("per_step") or [] if isinstance(x, dict)])


def _fl(v: Any) -> Optional[float]:
    return None if v is None or isinstance(v, bool) else float(v)


def _floats(v: Any) -> List[float]:
    return [float(x) for x in v or [] if isinstance(x, (int, float)) and not isinstance(x, bool)]


@dataclass
class MonitorStats:
    """One ``monitor(...)`` of the run (``result.monitors``), as the pod counted it. Times are seconds since the
    start of the body (t0). ``m`` is the monitor's index, ``on_fail`` is ``"fault"``, ``"abort"`` or
    ``"safe_state"``. ``samples`` were taken between ``start`` and ``end``; ``violations`` of them found the
    condition false (or a read failed: ``read_errors``). ``first_value``, ``min`` and ``max`` hold each read of the
    condition (a GPIO read is 0 or 1, an ADC read volts). ``slipped`` samples ran after a timed step they fell
    inside (``max_slip`` is the largest delay, ``max_gap`` the longest time between two samples). ``reaction`` is
    the time from the violating sample to the first effect of ``safe_state`` when this monitor tripped it."""

    m: int
    line: int = 0
    name: Optional[str] = None
    every: Optional[float] = None
    on_fail: str = "fault"
    confirm: int = 1
    start: Optional[float] = None
    end: Optional[float] = None
    samples: int = 0
    violations: int = 0
    read_errors: int = 0
    first_violation: Optional[float] = None
    first_value: List[float] = field(default_factory=list)
    min: List[float] = field(default_factory=list)
    max: List[float] = field(default_factory=list)
    max_gap: Optional[float] = None
    slipped: int = 0
    max_slip: Optional[float] = None
    tripped: bool = False
    reaction: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "MonitorStats":
        name = d.get("name")
        return cls(m=int(d.get("m", 0) or 0), line=int(d.get("line", 0) or 0),
                   name=name if isinstance(name, str) else None, every=_sec(d.get("every_us")),
                   on_fail=str(d.get("on_fail", "fault") or "fault"), confirm=int(d.get("confirm", 1) or 1),
                   start=_sec(d.get("start_us")), end=_sec(d.get("end_us")), samples=int(d.get("samples", 0) or 0),
                   violations=int(d.get("violations", 0) or 0), read_errors=int(d.get("read_errors", 0) or 0),
                   first_violation=_sec(d.get("first_violation_us")), first_value=_floats(d.get("first_value")),
                   min=_floats(d.get("min")), max=_floats(d.get("max")), max_gap=_sec(d.get("max_gap_us")),
                   slipped=int(d.get("slipped", 0) or 0), max_slip=_sec(d.get("max_slip_us")),
                   tripped=d.get("tripped") is True, reaction=_sec(d.get("reaction_us")), raw=dict(d))

    def __str__(self) -> str:
        label = f'"{self.name}" ' if self.name else ""
        every = _fmt_time(self.every)
        return (f"monitor {self.m} {label}(line {self.line}, every {every}, on_fail {self.on_fail}): "
                f"{self.samples} samples, {self.violations} violations" + (", tripped" if self.tripped else ""))


@dataclass
class SafeStateReport:
    """What ``safe_state`` did (``result.safe_state``; None when the run did not need it). ``reason`` is
    ``"monitor"`` (``monitor`` says which), ``"link"``, ``"abort"``, ``"timeout"``, ``"max_duration"``,
    ``"max_misses"`` or ``"fault"`` (``safe_state_on="any_fault"``). Times are seconds since t0: the
    ``trigger`` that caused the trip, the ``first_effect`` of the safe state and the ``reaction`` between them.
    ``ok`` is False when a step failed (``failed_steps``; the others still ran); ``ignored`` counts the
    second and later trips, which only add to the count."""

    reason: str = ""
    monitor: Optional[int] = None
    trigger: Optional[float] = None
    first_effect: Optional[float] = None
    reaction: Optional[float] = None
    ok: bool = True
    failed_steps: int = 0
    ignored: int = 0
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SafeStateReport":
        return cls(reason=str(d.get("reason", "") or ""), monitor=_opt_int(d.get("monitor")),
                   trigger=_sec(d.get("trigger_us")), first_effect=_sec(d.get("first_effect_us")),
                   reaction=_sec(d.get("reaction_us")), ok=d.get("ok", True) is not False,
                   failed_steps=int(d.get("failed_steps", 0) or 0), ignored=int(d.get("ignored", 0) or 0),
                   raw=dict(d))

    def __str__(self) -> str:
        r = f"safe_state ran ({self.reason}"
        if self.monitor is not None:
            r += f" {self.monitor}"
        r += f"), reaction {_fmt_time(self.reaction)}"
        return r + ("" if self.ok else f", {self.failed_steps} step(s) failed")


@dataclass
class LinkReport:
    """The run's link supervision (``result.link``). ``timeout`` is the heartbeat, seconds (None: off, only a
    closed connection counts); ``last_seen`` when the last command arrived on the run's connection. ``lost`` is
    None, ``"closed"`` (the connection closed) or ``"timeout"`` (no command for ``timeout`` seconds), ``lost_at``
    when the pod noticed. A lost link trips ``safe_state`` (reason ``link``) and is a ``connection`` fault."""

    timeout: Optional[float] = None
    last_seen: Optional[float] = None
    lost: Optional[str] = None
    lost_at: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "LinkReport":
        ms = _fl(d.get("timeout_ms"))
        lost = d.get("lost")
        return cls(timeout=ms / 1000.0 if ms else None, last_seen=_sec(d.get("last_seen_us")),
                   lost=lost if isinstance(lost, str) else None, lost_at=_sec(d.get("lost_us")), raw=dict(d))


@dataclass
class MaxDurationEntry:
    """One output with a ``max_duration`` that was set during the run (``result.max_duration``). ``output`` is
    ``"LA13"``, ``"dac:cal1"``, ``"rail:5v"`` or ``"current_out"``; ``limit`` the allowed time, ``set`` when the
    timer started and ``reset`` when the pod put the output back (seconds since t0). ``expired`` is True when
    the limit ran out (a ``max_duration`` fault, then ``safe_state``), ``at_run_end`` when the run ended with the
    output still timed and the pod put it back; ``late`` how long after the expiry the reset took effect and
    ``reset_ok`` whether it worked."""

    i: int
    line: int = 0
    output: str = ""
    limit: Optional[float] = None
    set: Optional[float] = None
    reset: Optional[float] = None
    late: Optional[float] = None
    expired: bool = False
    at_run_end: bool = False
    reset_ok: bool = True
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "MaxDurationEntry":
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0), output=str(d.get("output", "") or ""),
                   limit=_sec(d.get("limit_us")), set=_sec(d.get("set_us")), reset=_sec(d.get("reset_us")),
                   late=_sec(d.get("late_us")), expired=d.get("expired") is True, at_run_end=d.get("at_run_end") is True,
                   reset_ok=d.get("reset_ok", True) is not False, raw=dict(d))


@dataclass
class PlannedMonitor:
    """A monitor in the offline plan (``Plan.monitors``): its read (``"gpio"`` or ``"adc"``), ``every``, the
    pod time one sample costs (``cost``), its share of the executor (``load_pct``), ``on_fail``, ``confirm`` and
    its ``scope`` (``"body"`` or ``"block"``)."""

    m: int
    line: int = 0
    name: Optional[str] = None
    read: str = "gpio"
    every: Optional[float] = None
    cost: Optional[float] = None
    load_pct: Optional[float] = None
    on_fail: str = "fault"
    confirm: int = 1
    scope: str = "body"

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "PlannedMonitor":
        name = d.get("name")
        return cls(m=int(d.get("m", 0) or 0), line=int(d.get("line", 0) or 0),
                   name=name if isinstance(name, str) else None, read=str(d.get("read", "gpio") or "gpio"),
                   every=_sec(d.get("every_us")), cost=_sec(d.get("cost_us")), load_pct=_fl(d.get("load_pct")),
                   on_fail=str(d.get("on_fail", "fault") or "fault"), confirm=int(d.get("confirm", 1) or 1),
                   scope=str(d.get("scope", "body") or "body"))


@dataclass
class SequenceResult:
    """The outcome of calling an ``@on_pod`` function or leaving a ``with benchpod.timeline()`` block.

    ``value`` is what the function returned, ``status`` is ``"done"``, ``"failed"``,
    ``"aborted"`` or ``"refused"``. ``verdict`` is what the fault policy made of it: ``"passed"``,
    ``"failed"`` (a DUT fault), ``"error"`` (a bench fault; pytest reports ERROR) or
    ``"inconclusive"`` (the run stopped early without a failing fault). A failing verdict raises
    when the function is called, so a result you hold normally passed; ``faults`` lists every fault
    whatever the policy did.

    ``attempts`` holds the earlier results of a retried run (``retry(n)`` policy); ``attempt`` is
    this one's number (1 for no retry).

    ``timing`` summarizes the bounded and hard steps (None when the pod reports none), ``trigger_out`` is the
    pulse of the ``trigger_out`` run option (None without it).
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
    timing: Optional[SequenceTiming] = None
    trigger_out: Optional[TriggerOut] = None
    #: The LA channel the ``mark_steps`` run option toggled, when it was set.
    mark_steps: Optional[int] = None
    #: What t0 was: ``"timer"`` (the run started when the pod was ready) or ``"start_on"`` (an edge on a pin).
    t0_source: str = "timer"
    #: The ``start_on`` run option as it ran (None without it).
    start_on: Optional["StartOn"] = None
    #: Control flow: set when the run had more step occurrences than the pod lists (the first 128, then each
    #: step's last): how many are missing and every step's counts and lateness. None otherwise.
    steps_truncated: Optional["StepsTruncated"] = None
    #: Control flow: how many occurrences at the end of the list did not fit in the pod's reply (0 normally).
    steps_cut: int = 0
    #: each ``monitor``'s counts and times, what ``safe_state`` did
    #: (None when it did not run), the link supervision, and the outputs that had a ``max_duration``. Empty or None
    #: for a program without them.
    monitors: List["MonitorStats"] = field(default_factory=list)
    safe_state: Optional["SafeStateReport"] = None
    link: Optional["LinkReport"] = None
    max_duration: List["MaxDurationEntry"] = field(default_factory=list)
    #: Tasks (pod firmware 4.1.0 or later): each ``with task(...)`` of the run, in source order
    #: (``tasks[k].number == k + 1``); ``tasks["heartbeat"]`` finds one by name. Empty for a program without tasks.
    tasks: List["SequenceTask"] = field(default_factory=list)
    #: Where t0's edge falls on the FPGA's counter (the scale of a step's ``fpga_ticks``), for a ``start_on`` run that saw it.
    t0_edge_fpga_ticks: Optional[int] = None
    #: Measured runs: the capture the pod took during the run (traces with t0), None without ``capture=``.
    capture: Optional["SequenceCapture"] = None
    #: Why the verdict is ``inconclusive`` (empty otherwise).
    verdict_reason: str = ""
    #: Results of the checks run on this result (:meth:`assert_timing`, :meth:`stays_in`, ...).
    capture_checks: List["CheckResult"] = field(default_factory=list)
    #: True for a result read back with :meth:`load`: its checks are marked ``reevaluated``.
    reevaluated: bool = False
    #: True for a result of :meth:`OnPodFunction.simulate`: no pod ran it, its times are the model's (every step
    #: takes no time) and it has no lateness, ``timing`` or capture.
    simulated: bool = False
    #: What the run was called with, kept for :meth:`save`: the function's name, its arguments, the
    #: wiring names, the run options, the planned steps (each step's request) and the pod's firmware.
    name: str = ""
    args: Dict[str, Any] = field(default_factory=dict)
    wiring_names: Dict[str, str] = field(default_factory=dict)
    wiring_profile: Dict[str, Any] = field(default_factory=dict)
    options: Dict[str, Any] = field(default_factory=dict)
    plan: List[Dict[str, Any]] = field(default_factory=list)
    firmware: str = ""
    line_offset: int = 0
    filename: str = ""
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    #: The lines of ``print(...)`` / ``log(...)`` that ran, in order, and how many more did not fit (64 a run).
    #: (Last, so that a result built with positional arguments keeps its field order.)
    prints: List[SequencePrint] = field(default_factory=list)
    prints_dropped: int = 0
    #: True when the pod's result did not fit its buffer and the pod sent it with no steps (``steps_unavailable``),
    #: or sent no steps although its timing counts bounded or hard steps. The result then has a ``step_error``
    #: fault: nothing in it says whether the steps were on time.
    steps_unavailable: bool = False
    #: Set when a function the sequence calls comes from another file: the pod's lines (every ``line`` of the
    #: result) are then lines of the program text, and this maps each to ``(file, line)``. None otherwise.
    #: (Last, after the fields that were there before it, for the same reason as ``prints``.)
    linemap: Optional[Dict[int, Tuple[str, int]]] = field(default=None, repr=False, compare=False)
    #: What ran a simulated result: ``"executor"`` (the pod's own executor in the sequence engine, on a virtual clock)
    #: or ``"model"`` (the SDK's model of it, for an older engine: no command takes time). Empty for a pod's result
    #: and for a simulated result saved before there was an executor (that was the model).
    simulator: str = ""

    def __post_init__(self) -> None:
        #: The fault policy of the run (kept so a later check applies it); not saved.
        self._resolver: Any = None

    @classmethod
    def from_json(cls, doc: Mapping[str, Any], *, source: str = "") -> "SequenceResult":
        timing, trig, mark = doc.get("timing"), doc.get("trigger_out"), doc.get("mark_steps")
        cap, so = doc.get("capture"), doc.get("start_on")
        trunc = doc.get("steps_truncated")
        ss, lk = doc.get("safe_state"), doc.get("link")
        res = cls(monitors=[MonitorStats.from_json(x) for x in doc.get("monitors") or [] if isinstance(x, dict)],
                   tasks=[SequenceTask.from_json(x) for x in doc.get("tasks") or [] if isinstance(x, dict)],
                   safe_state=SafeStateReport.from_json(ss) if isinstance(ss, dict) else None,
                   link=LinkReport.from_json(lk) if isinstance(lk, dict) else None,
                   max_duration=[MaxDurationEntry.from_json(x) for x in doc.get("max_duration") or []
                                 if isinstance(x, dict)],
                   steps_truncated=StepsTruncated.from_json(trunc) if isinstance(trunc, dict) else None,
                   steps_cut=int(doc.get("steps_cut", 0) or 0), t0_source=str(doc.get("t0_source", "timer") or "timer"),
                   start_on=StartOn.from_json(so) if isinstance(so, dict) else None,
                   t0_edge_fpga_ticks=_opt_int(doc.get("t0_edge_fpga_ts")), capture=SequenceCapture.from_json(cap) if isinstance(cap, dict) else None,
                   timing=SequenceTiming.from_json(timing) if isinstance(timing, dict) else None,
                   trigger_out=TriggerOut.from_json(trig) if isinstance(trig, dict) else None,
                   mark_steps=_opt_int(mark.get("la")) if isinstance(mark, dict) else None,
                   status=str(doc.get("status", "done")), value=doc.get("value"),
                   steps=[SequenceStep.from_json(s) for s in doc.get("steps") or [] if isinstance(s, dict)],
                   faults=[SequenceFault.from_json(f) for f in doc.get("faults") or [] if isinstance(f, dict)],
                   checks=[SequenceCheck.from_json(c) for c in doc.get("checks") or [] if isinstance(c, dict)],
                   prints=[SequencePrint.from_json(c) for c in doc.get("prints") or [] if isinstance(c, dict)],
                   prints_dropped=int(doc.get("prints_dropped", 0) or 0),
                   source=source, run_id=int(doc.get("run_id", 0) or 0), raw=dict(doc))._with_clock()._with_tasks()
        if doc.get("steps_unavailable") is True:
            res._flag_missing_steps(doc)
        return res

    def _flag_missing_steps(self, doc: Optional[Mapping[str, Any]] = None) -> None:
        """A result that came back with no steps because it outgrew the pod's buffer (or with none although
        the timing counts steps that ran) cannot show lateness, faults or checks: fail it instead of passing."""
        tm = self.timing
        counted = tm is not None and (tm.bounded_steps + tm.hard_steps) > 0
        flagged = doc is not None and doc.get("steps_unavailable") is True
        if not (flagged or (not self.steps and counted and self.status not in ("refused",))):
            return
        self.steps_unavailable = True
        text = ("the pod's result did not fit its reply buffer, so it has no steps: late steps, faults and "
                "checks are not in it and the run cannot be judged; shorten the run, or print less and use fewer "
                "steps in loops")
        if not any(f.message == text for f in self.faults):
            self.faults.append(SequenceFault(category="step_error", message=text))
        if self.verdict == "passed":
            self.verdict = "failed"

    @property
    def fault_sets(self) -> List[Dict[str, Any]]:
        """Fault sets (``with fault_set(...)``): per set ``name``, ``line``, ``duration_us``, ``switches`` (each
        ``on``, ``source``, ``t_us``, ``step``, ``took_us``, and for an edge ``edge``, ``level``, ``deferred``),
        ``switch_count`` and ``noop``. Empty for a program without sets."""
        return [dict(x) for x in self.raw.get("fault_sets") or [] if isinstance(x, dict)]

    @property
    def stimuli(self) -> List[Dict[str, Any]]:
        """One entry per ``stimulus(...)`` of the program: ``target``, ``name``, ``line``, ``start_us``,
        ``duration_us``, ``ticks``, ``stopped``, ``last``, and ``dac`` for a DAC output. Empty without any."""
        return [dict(x) for x in self.raw.get("stimuli") or [] if isinstance(x, dict)]

    @property
    def sensor_tick(self) -> Optional[Dict[str, Any]]:
        """The sensor tick that stepped the stimuli on emulated sensors: ``tick_hz``, ``ticks``, ``slipped``,
        ``max_slip_us``, ``max_us``, ``planned_us``, ``errors``; None without one."""
        v = self.raw.get("sensor_tick")
        return dict(v) if isinstance(v, dict) else None

    def _with_tasks(self) -> "SequenceResult":
        """Name each step's and fault's task, give each task its steps and each ``waited_for`` its line (the pod
        numbers tasks 1 to 3 and steps by index; the SDK says names and lines)."""
        self.tasks = TaskList(self.tasks)
        names = {0: "body"}
        for t in self.tasks:
            names[t.number] = t.name or f"task {t.number}"
        line_of = {(st.task_no, st.i): st.line for st in self.steps}
        for st in self.steps:
            st.task = names.get(st.task_no, st.task)
            if st.waited_for is not None:
                st.waited_for = StepRef(task=names.get(st.waited_for.task_no, st.waited_for.task),
                                        line=line_of.get((st.waited_for.task_no, st.waited_for.i), 0),
                                        task_no=st.waited_for.task_no, i=st.waited_for.i)
        owner = {st.i: st.task_no for st in self.steps if st.task_no}
        for f in self.faults:
            if f.step is not None and not f.task_no:
                f.task_no = owner.get(f.step, 0)
            f.task = names.get(f.task_no, f.task)
        for t in self.tasks:
            t.steps = [st for st in self.steps if st.task_no == t.number]
        return self

    def _with_clock(self) -> "SequenceResult":
        """Give the capture the FPGA clock's rate (``timing.fpga.ppm``): the capture's samples run on the FPGA's
        clock and the step times on the sequence clock, tens of ppm apart, so a captured time is scaled by it to
        compare with a step's time (about 90 us after a 2 s wait)."""
        if self.capture is not None and self.capture.ppm is None and self.timing is not None \
                and self.timing.fpga is not None:
            self.capture.ppm = self.timing.fpga.ppm
        return self

    @property
    def ok(self) -> bool:
        """True when the verdict is ``"passed"``."""
        return self.verdict == "passed"

    @property
    def waits(self) -> List[SequenceStep]:
        """The wait entries (``bp.wait_for``, ``bp.uart.wait_for``, ``bp.can.wait_for``), in order."""
        return [s for s in self.steps if s.is_wait]

    @property
    def deadlines(self) -> List[SequenceStep]:
        """The entries of the ``with deadline(...)`` blocks that ran, in order (``expired`` says whether
        a block ran out)."""
        return [s for s in self.steps if s.is_deadline]

    def occurrences(self, step: Union[int, str]) -> List[SequenceStep]:
        """Every listed occurrence of one step of the program: ``step`` is its index (``i``) or its call
        (``"gpio.pulse"``). Without control flow that is the one step. A run with ``steps_truncated`` lists
        the first 128 occurrences and each step's last one; its counts are in ``steps_truncated.per_step``."""
        if isinstance(step, int) and not isinstance(step, bool):
            return [s for s in self.steps if s.i == step]
        return [s for s in self.steps if step in (s.call, s.cmd)]

    def table(self) -> str:
        """The steps as a text table, one row per call, by line of your file: the timing level, the planned and
        started times and how late it started. A wait shows the edge, bytes or frame it saw and how long it waited
        in a ``note``; a failed step says so there. A run with control flow lists every occurrence (an ``iter``
        column holds the loop iteration numbers); a run started by ``start_on`` says so in a line above."""
        measured = any(s.measured is not None for s in self.steps)
        looped = any(s.iter for s in self.steps)
        tasked = bool(self.tasks) or any(s.task != "body" for s in self.steps)
        sectioned = any(s.section != "body" for s in self.steps)
        notes = [("FAILED; " if not s.ok else "") + _step_note(s) for s in self.steps]
        notes = [n[:-2] if n.endswith("; ") else n for n in notes]
        noted = any(notes)
        head = ("line",) + (("section",) if sectioned else ()) + (("task",) if tasked else ()) + ("command",) + (
            ("iter",) if looped else ()) + ("level", "planned", "started", "late")
        head += (("measured", "offset") if measured else ()) + (("note",) if noted else ())
        rows = [head]
        for s, note in zip(self.steps, notes):
            row = (str(s.line),) + ((s.section,) if sectioned else ()) + ((s.task,) if tasked else ()) + (
                s.cmd,) + ((",".join(str(n) for n in s.iter) or "-",) if looped else ()) + (
                _level_text(s.level, s.unsplit), _fmt_time(s.planned), _fmt_time(s.started), _fmt_time(s.late))
            if measured:
                row += (_fmt_time(s.measured), _fmt_time(s.measured_offset))
            if noted:
                row += (note,)
            rows.append(row)
        right = tuple(n for n, h in enumerate(head) if h in _RIGHT_COLUMNS)
        text = _table(rows, right=right)
        text += self._flow_notes() + self._task_notes() + self._safety_notes()
        if self.start_on is not None:
            text = self._t0_line() + "\n" + text
        if self.simulated:
            text = ("simulated without a pod: the times are the model's, every step takes no time\n"
                    if self.simulator != "executor" else
                    "simulated without a pod: the pod's executor on a virtual clock, the times are the simulation's\n") + text
        return text

    @property
    def levels(self) -> Dict[str, int]:
        """How many body steps ran at each timing level: ``{"hard": 3, "bounded": 1}``."""
        out: Dict[str, int] = {}
        for st in self.steps:
            if st.section == "body" and st.level and st.level != "wait":
                out[st.level] = out.get(st.level, 0) + 1
        return out

    @property
    def diagnostics(self) -> Dict[str, Any]:
        """The executor's own timing numbers (``fpga``, ``yield_info``, ``link``): unstable, they follow the
        firmware."""
        out: Dict[str, Any] = {}
        if self.timing is not None:
            f = getattr(self.timing, "fpga", None)
            if f is not None:
                d: Dict[str, Any] = {"clock_hz": f.clk_hz}
                if f.ppm is not None:
                    d["ppm"] = f.ppm
                for name in ("arm", "status", "slack", "prep", "check", "gap", "lead_min"):
                    ns = getattr(f, name + "_ns", None)
                    if ns is not None:
                        d[name] = ns / 1e9              # seconds, like every public time
                if f.lead_min_step is not None:
                    d["lead_min_step"] = f.lead_min_step
                if f.broken is not None:
                    d["broken"] = f.broken
                out["fpga"] = d
            y = getattr(self.timing, "yield_info", None)
            if y is not None:
                yd: Dict[str, Any] = {"ticks": y.tick, "monitor_sleeps": y.mon_sleep, "served": y.served,
                                      "commands_held": y.busy}
                if y.serve_max_ns is not None:
                    yd["serve_max"] = y.serve_max_ns / 1e9
                out["yield"] = yd
        if self.link is not None:
            out["link"] = self.link
        return out

    @property
    def worst_late(self) -> Optional[SequenceStep]:
        """The body step that started latest after its plan (None when none has a lateness)."""
        late = [s for s in self.steps if s.late is not None and s.section == "body"]
        return max(late, key=lambda s: s.late or 0.0) if late else None

    def where(self, line: int) -> Tuple[str, int]:
        """``(file, line)`` of a line of this result (a fault's, step's or print's ``line``): the sequence's file
        and the line itself, unless a function the sequence calls comes from another file."""
        if self.linemap is not None and line in self.linemap:
            return self.linemap[line]
        return self.filename, line

    def summary(self) -> str:
        """One line: the verdict, the function, the steps, the worst lateness and the faults."""
        parts = [f"{len(self.steps)} step{'s' if len(self.steps) != 1 else ''}"]
        w = self.worst_late
        if w is not None and not self.simulated:
            parts.append(f"worst late {_fmt_time(w.late)} (line {w.line})")
        if self.faults:
            parts.append(f"{len(self.faults)} fault{'s' if len(self.faults) != 1 else ''}")
        where = f" {self.name}" if self.name else ""
        text = f"{self.verdict.upper()}:{where} {', '.join(parts)}"
        if self.verdict_reason:
            text += f" ({self.verdict_reason})"
        if self.simulated:
            text += " [simulated]"
        return text

    def __str__(self) -> str:
        """What ran: :meth:`summary`, the :meth:`table` and one line per fault."""
        out = [self.summary()]
        if self.steps_unavailable:
            out.append("steps unavailable: the pod's result did not fit its buffer, so this run has no steps and "
                       "cannot be judged")
        if self.steps:
            out.append(self.table())
        out += [f"  {f}" for f in self.faults]
        if self.prints:
            out.append("prints:")
            out += [f"  {p}" for p in self.prints]
        if self.prints_dropped:
            out.append(f"  ({self.prints_dropped} more not kept: the pod keeps 64 lines a run)")
        return "\n".join(out)

    def __repr__(self) -> str:
        return (f"SequenceResult(verdict={self.verdict!r}, steps={len(self.steps)}, faults={len(self.faults)}, "
                f"value={self.value!r})")

    def _task_notes(self) -> str:
        """The lines under the table about the tasks."""
        return "".join(f"\n{t}" for t in self.tasks)

    def _flow_notes(self) -> str:
        """The lines under the table about the occurrences the pod did not list, and the decisions that came late."""
        out = ""
        by_i = {s.i: s for s in self.steps}
        if self.steps_truncated is not None and self.steps_truncated.dropped:
            tr = self.steps_truncated
            out += (f"\n{tr.dropped} step occurrences are not listed (the pod lists the first 128, then each "
                    f"step's last); counts of the steps that ran more than once:")
            for st in tr.per_step:
                s = by_i.get(st.i)
                late = (f", late {_fmt_time(st.late_min)} to {_fmt_time(st.late_max)} (mean {_fmt_time(st.late_mean)})"
                        if st.late_max is not None else "")
                out += (f"\n  step {st.i}" + (f" line {s.line} {s.cmd}" if s is not None else "") +
                        f": ran {st.count} times" + (f", {st.faults} with a fault" if st.faults else "") + late)
        if self.steps_cut:
            out += f"\n{self.steps_cut} more occurrences did not fit in the pod's reply."
        tm = self.timing
        if tm is not None and tm.late_decisions:
            out += (f"\n{tm.late_decisions} decisions came late and moved the timeline (the largest by "
                    f"{_fmt_time(tm.late_decision_max)}); the next step kept its time from the decision.")
        return out

    def _safety_notes(self) -> str:
        """The lines under the table about monitors, ``safe_state``, the link and ``max_duration`` outputs."""
        out = ""
        for mon in self.monitors:
            out += f"\n{mon}"
            if mon.tripped and mon.first_violation is not None:
                out += f"; first violation at {_fmt_time(mon.first_violation)}"
        if self.safe_state is not None:
            out += f"\n{self.safe_state}"
        if self.link is not None and self.link.lost:
            out += f"\nlink lost ({self.link.lost}) at {_fmt_time(self.link.lost_at)}"
        for md in self.max_duration:
            what = "expired" if md.expired else ("put back at the run's end" if md.at_run_end else "cleared in time")
            out += f"\nmax_duration {md.output} (line {md.line}, {_fmt_time(md.limit)}): {what}"
        return out

    def _t0_line(self) -> str:
        """One line on what t0 was: ``t0: timer`` or ``t0: rising edge on LA6 after waiting 1.234 ms``."""
        so = self.start_on
        if so is None:
            return f"t0: {self.t0_source}"
        edge = {"edge": "either edge"}.get(so.edge, f"{so.edge} edge")
        if not so.seen:
            return f"t0: {edge} on LA{so.la}: none within {_fmt_time(so.timeout)}"
        late = f", seen {_fmt_time(so.seen_late)} late" if so.seen_late else ""
        return f"t0: {edge} on LA{so.la} after waiting {_fmt_time(so.waited)}{late}"

    # -- checks on the capture ------------------------------------------------------------------

    def _check(self, cr: "CheckResult") -> "CheckResult":
        __tracebackhide__ = True
        from .faults import apply_check

        return apply_check(self, cr, stacklevel=4)

    def assert_timing(self, tol: float = 100e-6) -> "CheckResult":
        """Every body step is within ``tol`` seconds of its plan (``tol=2 * us``): by the capture when
        the step was measured (``capture=``; ``error``), else by how late the pod started it (``late``).
        A failure adds a ``timing`` fault (owner bench; it fails by default because a tolerance was
        given) and raises :class:`SequenceTimingError` listing the worst steps; with
        ``faults={"timing": "warn"}`` it warns instead. Returns the :class:`CheckResult`."""
        __tracebackhide__ = True
        from . import checks

        if self.simulated:
            from .simulate import SequenceSimulationError

            raise SequenceSimulationError("assert_timing() checks how a pod kept the plan; this result is simulated "
                                          "(fn.simulate), its times are the simulation's and its lateness is not a pod's to check")
        return self._check(checks.timing(self, tol))

    def stays_in(self, signal: Any, lo: float, hi: float, *, during: Optional[Tuple[float, float]] = None,
                 strictness: float = 1.0) -> "CheckResult":
        """``signal`` (a wiring name or LA number for a digital line, ``"ext"`` for the captured ADC) is
        inside ``lo`` to ``hi`` for at least ``strictness`` (a fraction, 0.99) of the samples in
        ``during=(start, stop)`` seconds since t0 (default: the whole capture). A failure adds an
        ``expect`` fault (owner DUT, fails by default)."""
        __tracebackhide__ = True
        from . import checks

        return self._check(checks.stays_in(self, signal, lo, hi, during, strictness))

    def settles_within(self, signal: Any, target: float, *, tol: float, within: float,
                       after: Any = None) -> "CheckResult":
        """``signal`` is inside ``target +- tol`` within ``within`` seconds of ``after`` (a time since t0,
        ``step(...)`` or ``line(...)``; default t0) and stays there to the end of the capture."""
        __tracebackhide__ = True
        from . import checks

        return self._check(checks.settles_within(self, signal, target, tol, within, after))

    def responds_within(self, signal: Any, edge: str, *, within: float, after: Any = None) -> "CheckResult":
        """A digital ``signal`` has an ``edge`` (``rising`` or ``falling``) within ``within`` seconds of ``after``."""
        __tracebackhide__ = True
        from . import checks

        return self._check(checks.responds_within(self, signal, edge, within, after))

    def cycle_time(self, signal: Any, period: float, *, tol: float,
                   during: Optional[Tuple[float, float]] = None) -> "CheckResult":
        """Every period between rising edges of a digital ``signal`` in ``during`` is ``period +- tol``."""
        __tracebackhide__ = True
        from . import checks

        return self._check(checks.cycle_time(self, signal, period, tol, during))

    # -- saving ---------------------------------------------------------------------------------

    def save(self, path: Any) -> str:
        """Write the run to one compressed file (JSON with the capture's samples): the program, its
        arguments, the wiring, the firmware version, the steps, the faults and the capture. Read it back
        with :meth:`load`. Returns the path written."""
        from .store import save_result

        return save_result(self, path)

    @classmethod
    def load(cls, path: Any) -> "SequenceResult":
        """Read a run written by :meth:`save`. Every check works on it, offline; the results of checks run
        on a loaded result have ``reevaluated=True``."""
        from .store import load_result

        return load_result(path)


def _step_note(s: "SequenceStep") -> str:
    notes: List[str] = []
    if s.is_deadline:
        if s.expired:
            notes.append(f"deadline ran out after {_fmt_time(s.waited)}" + ("" if s.ok else " (fault)"))
        else:
            notes.append(f"left after {_fmt_time(s.waited)}, before the deadline")
    elif s.is_wait:
        notes.append(_wait_note(s))
    if s.after_edge:
        notes.append("after the edge")
    if s.after_decision:
        notes.append("after the decision (moved later)")
    if s.waited_for is not None:
        notes.append(f"waited for {s.waited_for} (both needed the pod at once)")
    return "; ".join(n for n in notes if n)


def _wait_note(s: "SequenceStep") -> str:
    kind = s.wait_kind
    seen = s._edge_seen
    if kind == "edge":
        if seen:
            how = " (pod's poll time)" if s.edge_from_poll else ""
            late = f", seen {_fmt_time(s.seen_late)} late" if s.seen_late else ""
            return f"{s.edge} edge on LA{s.la} at {_fmt_time(s.event_time)}{how}, waited {_fmt_time(s.waited)}{late}"
        if s.ok is False and s.end is not None:
            return f"no {s.edge} edge on LA{s.la} within {_fmt_time(s.timeout)}"
        return ""
    what = {"uart": "UART bytes", "can": "CAN frame", "poll": "condition"}[kind]
    if seen:
        verb = "met" if kind == "poll" else "matched"
        return f"{what} {verb} at {_fmt_time(s.event_time)}, waited {_fmt_time(s.waited)}"
    if s.ok is False:
        within = f" within {_fmt_time(s.timeout)}" if s.timeout else ""
        if kind == "poll":
            return f"condition not met{within or f' after {_fmt_time(s.waited)}'}"
        return f"no {what}{within}"
    return ""


#: The columns of the result table that are numbers (right aligned).
_RIGHT_COLUMNS = frozenset({"step", "line", "planned", "started", "late", "end", "measured", "offset"})


def _table(rows: List[Tuple[str, ...]], right: Tuple[int, ...] = (0, 1, 4, 5, 6, 7)) -> str:
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    out = []
    for n, r in enumerate(rows):
        out.append("  ".join(cell.rjust(widths[c]) if c in right else cell.ljust(widths[c])
                             for c, cell in enumerate(r)).rstrip())
        if n == 0:
            out.append("  ".join("-" * w for w in widths))
    return "\n".join(out)


def _plan_note(s: "PlannedStep") -> str:
    notes: List[str] = []
    if s.wait:
        t = s.wait.get("timeout_us")
        upto = f", up to {_fmt_time(_sec(t))}" if t else ""
        if s.cmd == "uart.wait_for":
            notes.append(f"waits for the UART bytes {_bytes_text(s.request.get('data'))}{upto}")
        elif s.cmd == "can.wait_for":
            rq = s.request
            frame = f"id {int(rq.get('id') or 0):#x}" + (" (29 bit)" if rq.get("ext") else "")
            if rq.get("data"):
                frame += f" starting {_bytes_text(rq.get('data'))}"
            notes.append(f"waits for a CAN frame {frame}{upto}")
        else:
            edge = {"edge": "either edge"}.get(str(s.wait.get("edge")), f"{s.wait.get('edge')} edge")
            notes.append(f"waits for a {edge} on LA{s.wait.get('la')}{upto}")
    elif s.after_edge:
        notes.append("after the edge, at its reaction time")
    if s.after_decision:
        notes.append("after the decision (at least 20 us, moved later)")
    if s.max_duration:
        notes.append(f"max_duration {_fmt_time(s.max_duration)}")
    if s.section == "safe_state":
        notes.append("runs from the trip")
    if s.loops:
        notes.append(f"in {s.loops} loop{'s' if s.loops != 1 else ''}")
    return "; ".join(notes)


def _bytes_text(v: Any) -> str:
    """A planned request's bytes (base64url text) as ``b'APP_OK'``."""
    import base64

    if not isinstance(v, str):
        return "?"
    try:
        return repr(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)))
    except ValueError:
        return "?"


def _plan_wait(w: Any) -> Dict[str, Any]:
    """A planned wait's pin, edge and timeout; a wait with no pin (a CAN wait) has ``la`` None."""
    if not isinstance(w, dict):
        return {}
    out = dict(w)
    la = out.get("la")
    if isinstance(la, int) and not 1 <= la <= 14:
        out["la"] = None
    return out


@dataclass
class FlowStep:
    """A control-flow step of the planned program (``Plan.flow``): ``kind`` is ``"loop"`` (a ``for``, or
    a ``while`` with ``while_loop`` set; ``range`` is a ``for``'s ``(start, stop, step)``), ``"loop_end"``,
    ``"branch"`` (a decision: an ``if``/``elif``, a loop's test), ``"jump"``, ``"deadline"`` (a ``with
    deadline`` block, or a polled ``bp.wait_for(condition)`` with ``wait_for`` set; ``timeout`` in seconds,
    ``fault`` for ``fault=True`` and the wait's expiry) or ``"deadline_end"``. ``target`` is the step it
    jumps to. Flow steps take no time on the plan."""

    i: int
    line: int
    kind: str
    target: Optional[int] = None
    range: Optional[Tuple[int, int, int]] = None
    timeout: Optional[float] = None
    while_loop: bool = False
    wait_for: bool = False
    fault: bool = False

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "FlowStep":
        r = d.get("range")
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0), kind=str(d.get("kind", "") or ""),
                   target=_opt_int(d.get("target")),
                   range=tuple(int(x) for x in r) if isinstance(r, (list, tuple)) and len(r) == 3 else None,  # type: ignore[arg-type]
                   timeout=_sec(d.get("timeout_us")), while_loop=d.get("while") is True,
                   wait_for=d.get("wait_for") is True, fault=d.get("fault") is True)

    def __str__(self) -> str:
        where = f"line {self.line}: "
        if self.kind == "loop":
            if self.while_loop:
                return where + "while loop"
            a, b, c = self.range or (0, 0, 1)
            return where + f"for loop over range({a}, {b}, {c}) ({max(0, -(-(b - a) // c)) if c > 0 else 0} passes)"
        if self.kind == "deadline":
            what = "polled wait_for" if self.wait_for else "deadline"
            return where + f"{what}, {_fmt_time(self.timeout)}" + (", expiry is a fault" if self.fault else "")
        if self.kind == "branch":
            return where + "decision"
        return where + self.kind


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
    #: The timing level the step runs at by its command (``"bounded"`` or ``"best_effort"``); the pod
    #: can downgrade a bounded step when the state of its pin is unknown before the run. ``""`` for
    #: setup and ``finally`` steps.
    level: str = ""
    #: The pod resource the step uses (``"fpga"``, ``"stepper"``, ...).
    resource: str = ""
    #: Bounded steps: when the change reaches the pin, seconds since the start of the body.
    effect: Optional[float] = None
    #: With ``allow_overlap``: the step this one collides with.
    overlapped_with: Optional[int] = None
    #: True when the step has no ``sleep`` or ``at`` before it and the pod moved it after the previous
    #: step on its resource (``planned`` is the moved time).
    chained: bool = False
    #: A ``bp.wait_for`` step (``level == "wait"``): its pin, edge and timeout (``{"la": 2, "edge": "rising",
    #: "timeout_us": 10000}``). Times after it are offsets from the edge.
    wait: Dict[str, Any] = field(default_factory=dict)
    #: The first step after a wait (or after ``start_on``'s edge) was planned closer than the reaction time
    #: (60 us, or 2.06 ms when the wait's timeout is over 100 ms) and moved to it; ``planned`` is the moved time.
    after_edge: bool = False
    #: Control flow: the step is planned less than 20 us after a decision and moved later (``planned`` is the
    #: moved time). ``require="bounded"`` and ``"hard"`` refuse such a step: put a ``sleep(20 * us)`` before it.
    after_decision: bool = False
    #: Control flow: how many loops (``for`` or ``while``) are around the step. A planned step is one entry
    #: however often the loops run it; its time is that of the first pass.
    loops: int = 0
    #: A step with ``max_duration=``: the limit, seconds. A ``safe_state`` step (``section == "safe_state"``)
    #: has ``level`` and ``resource`` as it would run from the trip.
    max_duration: Optional[float] = None
    #: Tasks: the name of the task the step belongs to (``"body"`` for the body). A planned task step's
    #: ``planned`` time counts from the body's t0, like the body's.
    task: str = "body"
    task_no: int = field(default=0, repr=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "PlannedStep":
        """``cmd`` is the call (``gpio.high``) when the engine names it, else the command's verb."""
        req = d.get("request")
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0),
                   cmd=str(d.get("builtin") or d.get("cmd", "")),
                   section=_section(d.get("section") or d.get("sec") or "body"), planned=_sec(d.get("planned_us")),
                   refusal=str(d.get("refusal", "") or ""), request=dict(req) if isinstance(req, dict) else {},
                   level=str(d.get("level", "") or ""), resource=str(d.get("resource", "") or ""),
                   effect=_sec(d.get("effect_us")), overlapped_with=_opt_int(d.get("conflict_with")),
                   chained=bool(d.get("chained", False)), max_duration=_sec(d.get("max_duration_us")),
                   wait=_plan_wait(d.get("wait")), loops=_opt_int(d.get("loops")) or 0,
                   after_edge=d.get("after_edge") is True, after_decision=d.get("after_decision") is True,
                   task_no=_opt_int(d.get("task")) or 0)


@dataclass
class PlannedTask:
    """A task in the offline plan (``Plan.tasks``): its ``number`` (1 to 3), ``name``, the ``line`` of
    its ``with``, ``cancel_at_end``, and the planned ``start`` and ``end`` (seconds since t0; the first pass of loops).
    ``anchored`` is False when a wait or a decision before the task makes its start time depend on the run."""

    number: int
    name: Optional[str] = None
    line: int = 0
    cancel_at_end: bool = False
    start: Optional[float] = None
    end: Optional[float] = None
    anchored: bool = True

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "PlannedTask":
        name = d.get("name")
        return cls(number=_opt_int(d.get("task")) or 0, name=name if isinstance(name, str) else None,
                   line=_opt_int(d.get("line")) or 0, cancel_at_end=d.get("join") is not True,
                   start=_sec(d.get("start_us")),
                   end=_sec(d.get("end_us")), anchored=d.get("anchored") is not False)

    def __str__(self) -> str:
        label = f'"{self.name}" ' if self.name else ""
        return (f"task {self.number} {label}(line {self.line}{', cancelled at the body end' if self.cancel_at_end else ''}): planned "
                f"{_fmt_time(self.start)} to {_fmt_time(self.end)}" + ("" if self.anchored else ", start not fixed"))


@dataclass
class PossibleConflict:
    """Two steps of different cursors (the body and its tasks) that may need the pod at the same time at run
    time (``Plan.possible_conflicts``; ``require="hard"`` refuses them with ``BP0111``): the ``line`` of one in
    ``task`` and the ``other_line`` of the other in ``other_task`` (``"body"`` or a task's name). At run time
    the later step waits and its result has ``waited_for``."""

    line: int
    task: str = "body"
    other_line: int = 0
    other_task: str = "body"
    i: int = field(default=0, repr=False)
    other: int = field(default=0, repr=False)
    task_no: int = field(default=0, repr=False)
    other_task_no: int = field(default=0, repr=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "PossibleConflict":
        return cls(line=0, i=_opt_int(d.get("i")) or 0, task_no=_opt_int(d.get("task")) or 0,
                   other=_opt_int(d.get("other")) or 0, other_task_no=_opt_int(d.get("other_task")) or 0)

    def __str__(self) -> str:
        def who(t: str) -> str:
            return "the body" if t == "body" else t
        return (f"line {self.line} ({who(self.task)}) may meet line {self.other_line} ({who(self.other_task)}) "
                f"at run time")


@dataclass
class Plan:
    """The planned steps and times of a function for given arguments, from the sequence engine."""

    steps: List[PlannedStep] = field(default_factory=list)
    refusals: List[Dict[str, Any]] = field(default_factory=list)
    #: The control-flow steps of the program (loops, decisions, deadlines): empty for a program without any.
    flow: List["FlowStep"] = field(default_factory=list)
    #: Where the body ends, seconds (a trailing ``sleep`` counts); None when the engine did not say.
    total: Optional[float] = None
    #: The program's monitors (what each costs, its share of the pod) and their total load, percent of the
    #: executor (the pod refuses more than 40).
    monitors: List["PlannedMonitor"] = field(default_factory=list)
    monitor_load_pct: Optional[float] = None
    #: Tasks: each ``with task(...)`` with its planned start and end, and the pairs of steps of two cursors that
    #: may meet at run time (a step after a wait, a decision or a later loop pass: the planner cannot place them).
    tasks: List["PlannedTask"] = field(default_factory=list)
    possible_conflicts: List["PossibleConflict"] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> "Plan":
        plan = cls(tasks=[PlannedTask.from_json(t) for t in doc.get("tasks") or [] if isinstance(t, dict)],
                   possible_conflicts=[PossibleConflict.from_json(c) for c in doc.get("conflicts_possible") or []
                                       if isinstance(c, dict)],
                   monitors=[PlannedMonitor.from_json(m) for m in doc.get("monitors") or [] if isinstance(m, dict)],
                   monitor_load_pct=_fl(doc.get("monitor_load_pct")),
                   steps=[PlannedStep.from_json(s) for s in doc.get("steps") or [] if isinstance(s, dict)],
                   refusals=[r for r in doc.get("refusals") or [] if isinstance(r, dict)],
                   flow=[FlowStep.from_json(f) for f in doc.get("flow") or [] if isinstance(f, dict)],
                   total=_sec(doc.get("total_us")), raw=dict(doc))
        names = {0: "body"}
        for t in plan.tasks:
            names[t.number] = t.name or f"task {t.number}"
        line_of = {(st.task_no, st.i): st.line for st in plan.steps}
        for st in plan.steps:
            st.task = names.get(st.task_no, "body")
        for c in plan.possible_conflicts:
            c.task, c.other_task = names.get(c.task_no, "body"), names.get(c.other_task_no, "body")
            c.line, c.other_line = line_of.get((c.task_no, c.i), 0), line_of.get((c.other_task_no, c.other), 0)
        return plan

    @property
    def duration(self) -> float:
        """Planned end of the body, seconds: the engine's total when it gives one, else the time of
        the last step."""
        last = max((s.planned or 0.0 for s in self.steps if s.section != "prepare"), default=0.0)
        return max(last, self.total or 0.0)

    def __str__(self) -> str:
        tasked = bool(self.tasks) or any(s.task != "body" for s in self.steps)
        sectioned = any(s.section != "body" for s in self.steps)
        rows = [("line",) + (("section",) if sectioned else ()) + (("task",) if tasked else ()) + (
            "command", "level", "resource", "planned", "effect")]
        noted = any(s.wait or s.after_edge or s.after_decision or s.loops or s.max_duration or s.section == "safe_state"
                    for s in self.steps)
        if noted:
            rows[0] += ("note",)
        for s in self.steps:
            row = (str(s.line),) + ((s.section,) if sectioned else ()) + ((s.task,) if tasked else ()) + (
                s.cmd, _level_text(s.level), s.resource or "-", _fmt_time(s.planned), _fmt_effect(s.effect))
            if noted:
                row += (_plan_note(s),)
            rows.append(row)
        pos = 4 + (1 if tasked else 0) + (1 if sectioned else 0)
        text = _table(rows, right=(0, pos, pos + 1))
        shown = [f for f in self.flow if f.kind in ("loop", "deadline", "branch")]
        if shown:
            text += "\nflow (a planned step is listed once, at its first pass):\n" + "\n".join(f"  {f}" for f in shown)
        for t in self.tasks:
            text += f"\n{t}"
        for c in self.possible_conflicts:
            text += f"\nmay meet: {c}"
        for m in self.monitors:
            who = f' "{m.name}"' if m.name else ""
            text += (f"\nmonitor{who} (line {m.line}): {m.read} read every {_fmt_time(m.every)}, "
                     f"{m.load_pct:g} % of the pod, on_fail {m.on_fail}" if m.load_pct is not None else
                     f"\nmonitor{who} (line {m.line}): {m.read} read every {_fmt_time(m.every)}, on_fail {m.on_fail}")
        if self.monitors and self.monitor_load_pct is not None:
            text += f"\nmonitors together: {self.monitor_load_pct:g} % of the pod (at most 40)"
        for r in self.refusals:
            text += f"\nrefused: line {r.get('line', '?')}: {r.get('message', '')}"
        return text
