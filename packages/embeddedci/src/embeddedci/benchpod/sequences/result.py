"""What a sequence run returns: :class:`SequenceResult` with its steps, faults and checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .measure import SequenceCapture
from .checks import CheckResult

__all__ = ["SequenceStep", "SequenceCapture", "CheckResult", "SequenceFault", "SequenceCheck", "SequenceResult", "SequenceTimingError",
           "SequenceTiming", "FpgaTiming", "TriggerOut", "Timeline", "PlannedStep"]

#: The timing levels a body step runs at (``level`` on a step), best timing first.
LEVELS = ("hard", "bounded", "best_effort")


def _sec(us: Any) -> Optional[float]:
    return None if us is None else float(us) / 1e6


def _ns(ns: Any) -> Optional[float]:
    return None if ns is None else float(ns) / 1e9


def _opt_int(v: Any) -> Optional[int]:
    return None if v is None or isinstance(v, bool) else int(v)


def _level_text(level: str, unsplit: bool = False) -> str:
    """The LEVEL column: the level the pod reported; a step of an older pod that ran its whole
    command (``unsplit``) is best effort; ``-`` for setup and ``finally`` steps and unknowns."""
    return level or ("best_effort" if unsplit else "-")


def _fmt_effect(seconds: Optional[float]) -> str:
    """An effect time with a tenth of a microsecond (the pod's own resolution)."""
    if seconds is None:
        return "-"
    us = seconds * 1e6
    return f"{us / 1000:.3f} ms" if abs(us) >= 1000 else f"{us:.1f} us"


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
    #: True when the pod ran the whole command at the step's deadline (a best-effort step).
    unsplit: bool = False
    #: The timing level of a body step: ``"hard"`` (the FPGA applies frames armed before the deadline,
    #: gateware 70 and later), ``"bounded"`` (only a write the pod built before the run happens at the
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
    fpga_ts: Optional[int] = None
    #: A hard step whose arm failed or came too late: it ran bounded instead, late (``level`` stays
    #: ``"hard"``). The run has a ``timing`` fault with ``guarantee_broken`` for it.
    ran_bounded: bool = False
    #: A hard step that landed off its plan by more than one FPGA clock (84 ns with the counter's sync),
    #: was deferred by a frame on the link, or was not applied as armed.
    guarantee_broken: bool = False
    #: With ``allow_overlap``: the step this one collides with (a schedule conflict that ran anyway).
    conflict_with: Optional[int] = None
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
    error: Optional[float] = None
    #: The step's tolerance from ``sleep(..., tol=)``, seconds.
    tol: Optional[float] = None
    #: The call that made the step (``"gpio.high"``), from the plan; set in measured runs, else "".
    call: str = ""
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceStep":
        late_ns = _opt_int(d.get("late_ns"))
        # late_us is whole microseconds; late_ns (bounded steps) is finer
        late = late_ns / 1e9 if late_ns is not None else _sec(d.get("late_us"))
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0), cmd=str(d.get("cmd", "")),
                   section=str(d.get("sec", "body")), planned=_sec(d.get("planned_us")),
                   issued=_sec(d.get("issued_us")), end=_sec(d.get("end_us")),
                   late=late, ok=d.get("ok", True) is not False, data=d.get("data"),
                   unsplit=bool(d.get("unsplit", False)), level=str(d.get("level", "") or ""),
                   resource=str(d.get("resource", "") or ""), effect=_sec(d.get("effect_us")),
                   masked=_ns(d.get("masked_ns")), late_ns=late_ns, fpga_ts=_opt_int(d.get("fpga_ts")),
                   ran_bounded=d.get("ran_bounded") is True, guarantee_broken=d.get("guarantee_broken") is True,
                   conflict_with=_opt_int(d.get("conflict_with")), trigger=bool(d.get("trigger", False)),
                   chained=bool(d.get("chained", False)), raw=dict(d))

    @property
    def bounded(self) -> bool:
        """True when the step ran at the ``bounded`` level."""
        return self.level == "bounded"

    @property
    def hard(self) -> bool:
        """True when the step was planned at the ``hard`` level (see also :attr:`ran_bounded`)."""
        return self.level == "hard"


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
    #: A ``timing`` fault from a tolerance the test gave (``sleep(tol=)``, ``assert_timing(tol=)``):
    #: it fails by default, where a bounded step's plain lateness only warns.
    tol: Optional[float] = None
    #: A hard step missed its guarantee (off its plan by more than one FPGA clock, deferred, collided,
    #: replaced, not applied, or ran bounded). Fails by default, whatever the tolerance.
    guarantee_broken: bool = False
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
                   code=str(d.get("code", "") or ""), guarantee_broken=d.get("guarantee_broken") is True,
                   raw=dict(d))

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
class FpgaTiming:
    """``result.timing.fpga``: the FPGA clock of a run with hard steps. ``clk_hz`` is its rate (24 MHz),
    ``t0_ts`` where t0 falls on its counter (the scale of a step's ``fpga_ts``), ``ppm`` its rate
    against the sequence clock. The ``*_ns`` fields are the executor's own times over the hard steps,
    in nanoseconds: the longest arm (``arm_ns``) and status read (``status_ns``), the least time left
    between an arm's end and its edge (``slack_ns``), the longest preparation of a step (``prep_ns``)
    and its checks alone (``check_ns``), and the least time between a hard step's status read and the
    next hard step's arm (``gap_ns``). None when the pod did not report one."""

    clk_hz: int = 24_000_000
    t0_ts: Optional[int] = None
    ppm: Optional[float] = None
    arm_ns: Optional[int] = None
    status_ns: Optional[int] = None
    slack_ns: Optional[int] = None
    prep_ns: Optional[int] = None
    check_ns: Optional[int] = None
    gap_ns: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "FpgaTiming":
        ppm = d.get("ppm")
        return cls(clk_hz=int(d.get("clk_hz", 24_000_000) or 24_000_000), t0_ts=_opt_int(d.get("t0_ts")),
                   ppm=None if ppm is None or isinstance(ppm, bool) else float(ppm),
                   arm_ns=_opt_int(d.get("arm_ns")), status_ns=_opt_int(d.get("status_ns")),
                   slack_ns=_opt_int(d.get("slack_ns")), prep_ns=_opt_int(d.get("prep_ns")),
                   check_ns=_opt_int(d.get("check_ns")), gap_ns=_opt_int(d.get("gap_ns")), raw=dict(d))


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
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceTiming":
        fpga = d.get("fpga")
        return cls(bounded_steps=int(d.get("bounded_steps", 0) or 0), hard_steps=int(d.get("hard_steps", 0) or 0),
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
    #: Measured runs: the capture the pod took during the run (traces with t0), None without ``capture=``.
    capture: Optional["SequenceCapture"] = None
    #: Why the verdict is ``inconclusive`` (empty otherwise).
    verdict_reason: str = ""
    #: Results of the checks run on this result (:meth:`assert_timing`, :meth:`stays_in`, ...).
    check_results: List["CheckResult"] = field(default_factory=list)
    #: True for a result read back with :meth:`load`: its checks are marked ``reevaluated``.
    reevaluated: bool = False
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

    def __post_init__(self) -> None:
        #: The fault policy of the run (kept so a later check applies it); not saved.
        self._resolver: Any = None

    @classmethod
    def from_json(cls, doc: Mapping[str, Any], *, source: str = "") -> "SequenceResult":
        timing, trig, mark = doc.get("timing"), doc.get("trigger_out"), doc.get("mark_steps")
        cap = doc.get("capture")
        return cls(capture=SequenceCapture.from_json(cap) if isinstance(cap, dict) else None,
                   timing=SequenceTiming.from_json(timing) if isinstance(timing, dict) else None,
                   trigger_out=TriggerOut.from_json(trig) if isinstance(trig, dict) else None,
                   mark_steps=_opt_int(mark.get("la")) if isinstance(mark, dict) else None,
                   status=str(doc.get("status", "done")), value=doc.get("value"),
                   steps=[SequenceStep.from_json(s) for s in doc.get("steps") or [] if isinstance(s, dict)],
                   faults=[SequenceFault.from_json(f) for f in doc.get("faults") or [] if isinstance(f, dict)],
                   checks=[SequenceCheck.from_json(c) for c in doc.get("checks") or [] if isinstance(c, dict)],
                   source=source, run_id=int(doc.get("run_id", 0) or 0), raw=dict(doc))

    @property
    def ok(self) -> bool:
        """True when the verdict is ``"passed"``."""
        return self.verdict == "passed"

    def timeline(self) -> str:
        """The steps as a text table: the timing level, planned, issued and end times and how late
        each started."""
        measured = any(s.measured is not None for s in self.steps)
        head = ("step", "line", "section", "command", "level", "planned", "issued", "late", "end", "ok")
        rows = [head + (("measured", "error") if measured else ())]
        for s in self.steps:
            row = (str(s.i), str(s.line), s.section, s.cmd, _level_text(s.level, s.unsplit),
                   _fmt_time(s.planned), _fmt_time(s.issued), _fmt_time(s.late), _fmt_time(s.end),
                   "yes" if s.ok else "NO")
            if measured:
                row += (_fmt_time(s.measured), _fmt_time(s.error))
            rows.append(row)
        return _table(rows, right=(0, 1, 5, 6, 7, 8) + ((10, 11) if measured else ()))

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


def _table(rows: List[Tuple[str, ...]], right: Tuple[int, ...] = (0, 1, 4, 5, 6, 7)) -> str:
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    out = []
    for n, r in enumerate(rows):
        out.append("  ".join(cell.rjust(widths[c]) if c in right else cell.ljust(widths[c])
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
    #: The timing level the step runs at by its command (``"bounded"`` or ``"best_effort"``); the pod
    #: can downgrade a bounded step when the state of its pin is unknown before the run. ``""`` for
    #: setup and ``finally`` steps.
    level: str = ""
    #: The pod resource the step uses (``"fpga"``, ``"stepper"``, ...).
    resource: str = ""
    #: Bounded steps: when the change reaches the pin, seconds since the start of the body.
    effect: Optional[float] = None
    #: With ``allow_overlap``: the step this one collides with.
    conflict_with: Optional[int] = None
    #: True when the step has no ``sleep`` or ``at`` before it and the pod moved it after the previous
    #: step on its resource (``planned`` is the moved time).
    chained: bool = False

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "PlannedStep":
        """``cmd`` is the call (``gpio.high``) when the engine names it, else the command's verb."""
        req = d.get("request")
        return cls(i=int(d.get("i", 0) or 0), line=int(d.get("line", 0) or 0),
                   cmd=str(d.get("builtin") or d.get("cmd", "")),
                   section=str(d.get("section") or d.get("sec") or "body"), planned=_sec(d.get("planned_us")),
                   refusal=str(d.get("refusal", "") or ""), request=dict(req) if isinstance(req, dict) else {},
                   level=str(d.get("level", "") or ""), resource=str(d.get("resource", "") or ""),
                   effect=_sec(d.get("effect_us")), conflict_with=_opt_int(d.get("conflict_with")),
                   chained=bool(d.get("chained", False)))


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
        rows = [("step", "line", "section", "command", "level", "resource", "planned", "effect")]
        for s in self.steps:
            rows.append((str(s.i), str(s.line), s.section, s.cmd, _level_text(s.level), s.resource or "-",
                         _fmt_time(s.planned), _fmt_effect(s.effect)))
        text = _table(rows, right=(0, 1, 6, 7))
        for r in self.refusals:
            text += f"\nrefused: line {r.get('line', '?')}: {r.get('message', '')}"
        return text
