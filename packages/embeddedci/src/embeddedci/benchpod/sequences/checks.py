"""Checks on a measured run's capture: ``assert_timing``, ``stays_in``, ``settles_within``,
``responds_within`` and ``cycle_time``.

They are methods of :class:`~embeddedci.benchpod.SequenceResult` and run on the host, after the run,
on the capture the pod took (or the one stored in a saved run). Each returns a :class:`CheckResult`.
A failing check adds a fault (``expect``, owner DUT, for the signal checks; ``timing``, owner bench,
for ``assert_timing``) and the fault policy decides what it means, like every fault: by default the
check raises. A check that needs data the capture does not have (no capture, the capture failed, the
window lies outside it) is ``inconclusive``: it adds a ``capture`` fault and the run's verdict
becomes ``inconclusive``; it does not pass by accident.

Times are seconds since t0 (the start of the sequence's body). ``after=`` takes a time, or a step
reference: ``step(4)`` (the step's index), ``step("power_on")`` (the first step of that call) or
``line(12)`` (the first step on that line of the function's file).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .measure import clock_uncertainty
from ..pod import falling, rising  # the strings "rising" and "falling", callable with a pin inside a sequence

__all__ = ["CheckResult", "StepRef", "step", "line", "rising", "falling"]


@dataclass(frozen=True)
class StepRef:
    """A reference to a step of the run, for ``after=``. Make one with :func:`step` or :func:`line`."""

    by: str
    ref: Union[int, str]
    #: Control flow: the occurrence of the step, by its iteration numbers (``(2,)`` is the third pass of the
    #: loop around it); None is the first one.
    iteration: Optional[Tuple[int, ...]] = None


def _iteration(iter: Any) -> Optional[Tuple[int, ...]]:
    if iter is None:
        return None
    if isinstance(iter, int) and not isinstance(iter, bool):
        return (iter,)
    if isinstance(iter, (tuple, list)) and all(isinstance(x, int) and not isinstance(x, bool) for x in iter):
        return tuple(iter)
    raise ValueError(f"iter is an iteration number (2) or one per loop around the step ((1, 0)), got {iter!r}")


def step(ref: Union[int, str], *, iter: Any = None) -> StepRef:
    """The step with this index (``step(4)``), or the first step of this call (``step("power_on")``). A step
    in a loop has one occurrence per pass: the first one, or with ``iter=2`` (``iter=(1, 0)`` in nested
    loops, outermost first) the one in that pass."""
    if isinstance(ref, bool) or not isinstance(ref, (int, str)):
        raise ValueError(f"step() takes a step index or a call name, got {ref!r}")
    return StepRef("index" if isinstance(ref, int) else "name", ref, _iteration(iter))


def line(n: int, *, iter: Any = None) -> StepRef:
    """The first step on line ``n`` of the function's file: ``after=line(12)`` (``iter=`` as for :func:`step`)."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise ValueError(f"line() takes a line number, got {n!r}")
    return StepRef("line", n, _iteration(iter))


@dataclass
class CheckResult:
    """The outcome of one check. ``status`` is ``"passed"``, ``"failed"`` or ``"inconclusive"``
    (the capture did not hold what the check needed). A result is true when it passed, so
    ``assert r.stays_in(...)`` works."""

    name: str
    status: str = "passed"
    #: The measured number (a fraction in the window, a settling or response time in seconds, the
    #: worst period error, the worst step's deviation), or None.
    measured: Optional[float] = None
    #: What was asked, as text, and why it failed.
    expected: str = ""
    message: str = ""
    #: Where it failed, seconds since t0 (None when it passed or the check has no single place).
    at: Optional[float] = None
    signal: str = ""
    #: True when the check ran on a result read back with ``SequenceResult.load``.
    reevaluated: bool = False
    #: The category of the fault a failure adds, and that fault once added.
    category: str = "expect"
    tol: Optional[float] = None
    fault: Any = field(default=None, repr=False, compare=False)

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    @property
    def inconclusive(self) -> bool:
        return self.status == "inconclusive"

    def __bool__(self) -> bool:
        return self.passed

    def __str__(self) -> str:
        head = f"{self.name}({self.signal}) {self.status}" if self.signal else f"{self.name} {self.status}"
        return head + (f": {self.message}" if self.message else "")


def _fmt(t: Optional[float]) -> str:
    if t is None:
        return "-"
    us = t * 1e6
    if abs(us) >= 1000:
        return f"{us / 1000:.3f} ms"
    return f"{us:.0f} us" if abs(us - round(us)) < 1e-9 else f"{us:.1f} us"


class _Inconclusive(Exception):
    pass


# -- signals and times ---------------------------------------------------------------------------

def _la_number(signal: Any, names: Dict[str, str]) -> Optional[int]:
    if isinstance(signal, bool):
        return None
    if isinstance(signal, int):
        return signal if 1 <= signal <= 14 else None
    if isinstance(signal, str):
        v = names.get(signal)
        if v is None:
            for k, val in names.items():
                if k.lower() == signal.lower():
                    v = val
                    break
        v = v if v is not None else signal
        t = v[2:] if v[:2].upper() == "LA" else v
        if t.isdigit() and 1 <= int(t) <= 14:
            return int(t)
    return None


def _trace(result: Any, signal: Any) -> Tuple[str, List[float], List[float], str]:
    """``(kind, times, values, label)`` of a signal: digital from the LA, analog from the ADC."""
    cap = result.capture
    label = str(signal)
    if cap is None:
        raise _Inconclusive("the run has no capture: run it with capture=")
    if isinstance(signal, str) and (signal.lower() in ("adc", "analog") or signal == cap.adc_source
                                    or signal in ("ext", "cal1", "cal2", "current_in")):
        if not cap.has_adc:
            raise _Inconclusive(f"the run's capture has no ADC trace ({_why_missing(cap, 'adc')})")
        t, v = cap.adc_trace()
        return "analog", t, v, label
    ch = _la_number(signal, result.wiring_names)
    if ch is None:
        raise ValueError(f"unknown signal {signal!r}: use a wiring name, an LA number (3 or 'LA3'), or the "
                         f"ADC source ('ext')")
    if not cap.has_la:
        raise _Inconclusive(f"the run's capture has no LA trace ({_why_missing(cap, 'la')})")
    t, bits = cap.la_trace(ch)
    return "digital", t, [float(b) for b in bits], f"{label} (LA{ch})"


def _why_missing(cap: Any, what: str) -> str:
    if cap.read_error:
        return cap.read_error
    if cap.error:
        return f"{cap.error.get('reason')}: {cap.error.get('message')}"
    return "it was not captured" if (what == "adc" and not cap.adc_rate_hz) or (what == "la" and not cap.la_rate_hz) \
        else "no samples"


def _time(result: Any, ref: Any) -> float:
    """A time or step reference as seconds since t0."""
    if ref is None:
        return 0.0
    if isinstance(ref, (int, float)) and not isinstance(ref, bool):
        return float(ref)
    if not isinstance(ref, StepRef):
        raise ValueError(f"after= takes a time in seconds or step(...) / line(...), got {ref!r}")
    found = None
    for s in result.steps:
        if s.section != "body":
            continue
        if ref.iteration is not None and tuple(getattr(s, "iter", ()) or ()) != ref.iteration:
            continue
        if ref.by == "index" and s.i == ref.ref:
            found = s
        elif ref.by == "line" and s.line == ref.ref:
            found = s
        elif ref.by == "name":
            if ref.ref in (s.call, s.cmd):
                found = s
        if found is not None:
            break
    if found is None:
        at = f" in iteration {ref.iteration}" if ref.iteration is not None else ""
        raise ValueError(f"no step matches {ref.by} {ref.ref!r}{at}")
    for v in (found.measured, found.effect, found.started, found.planned):
        if v is not None:
            return float(v)
    raise _Inconclusive(f"step {found.i} has no time")


def _window(result: Any, kind: str, times: Sequence[float], during: Optional[Tuple[float, float]],
            need_to: Optional[float] = None) -> Tuple[float, float]:
    """The check window clipped to nothing: it must lie inside the captured span, else inconclusive."""
    first, last = times[0], times[-1]
    step_s = (times[1] - times[0]) if len(times) > 1 else 0.0
    lo, hi = during if during is not None else (first, last)
    if need_to is not None:
        hi = max(hi, need_to)
    if lo < first - step_s or hi > last + step_s:
        raise _Inconclusive(f"the window {_fmt(lo)} to {_fmt(hi)} is not inside the capture "
                            f"({_fmt(first)} to {_fmt(last)})")
    return lo, hi


# -- the checks ----------------------------------------------------------------------------------

def stays_in(result: Any, signal: Any, lo: float, hi: float, during: Optional[Tuple[float, float]] = None,
             strictness: float = 1.0) -> CheckResult:
    """Fraction of the samples of ``signal`` inside ``[lo, hi]`` during the window at least ``strictness``."""
    if not 0 < strictness <= 1:
        raise ValueError(f"strictness is a fraction 0..1, got {strictness!r}")
    out = CheckResult("stays_in", signal=str(signal),
                      expected=f"{lo:g} to {hi:g} for {strictness:.0%} of {'the capture' if during is None else _span(during)}")
    try:
        kind, t, v, label = _trace(result, signal)
        out.signal = label
        w0, w1 = _window(result, kind, t, during)
    except _Inconclusive as exc:
        return _inc(out, exc)
    inside = [(tt, lo <= x <= hi) for tt, x in zip(t, v) if w0 <= tt <= w1]
    if not inside:
        return _inc(out, _Inconclusive("no samples in the window"))
    frac = sum(1 for _, ok in inside if ok) / len(inside)
    out.measured = frac
    if frac >= strictness:
        return out
    bad = next(tt for tt, ok in inside if not ok)
    out.status, out.at = "failed", bad
    out.message = (f"{out.signal} was inside {lo:g} to {hi:g} for {frac:.1%} of the window (needed "
                   f"{strictness:.1%}); first outside at {_fmt(bad)}")
    return out


def settles_within(result: Any, signal: Any, target: float, tol: float, within: float,
                   after: Any = None) -> CheckResult:
    """``signal`` is inside ``target +- tol`` within ``within`` seconds of ``after`` and stays there to the
    end of the capture."""
    out = CheckResult("settles_within", signal=str(signal),
                      expected=f"{target:g} +- {tol:g} within {_fmt(within)} of {_ref_text(after)}")
    try:
        kind, t, v, label = _trace(result, signal)
        out.signal = label
        r0 = _time(result, after)
        _window(result, kind, t, (r0, r0 + within))
    except _Inconclusive as exc:
        return _inc(out, exc)
    pairs = [(tt, x) for tt, x in zip(t, v) if tt >= r0]
    if not pairs:
        return _inc(out, _Inconclusive("no samples after the reference time"))
    last_out = None
    for tt, x in pairs:
        if abs(x - target) > tol:
            last_out = tt
    if last_out is not None and abs(pairs[-1][1] - target) > tol:
        out.status, out.at = "failed", last_out
        out.message = (f"{out.signal} did not settle to {target:g} +- {tol:g}: it was still "
                       f"{pairs[-1][1]:g} at the end of the capture ({_fmt(pairs[-1][0])})")
        return out
    step_s = (t[1] - t[0]) if len(t) > 1 else 0.0
    settle = 0.0 if last_out is None else last_out + step_s - r0
    out.measured = settle
    if settle <= within:
        return out
    out.status, out.at = "failed", last_out
    out.message = (f"{out.signal} settled to {target:g} +- {tol:g} after {_fmt(settle)}, not within "
                   f"{_fmt(within)} of {_ref_text(after)}")
    return out


def responds_within(result: Any, signal: Any, edge: str, within: float, after: Any = None) -> CheckResult:
    """``signal`` has an ``edge`` (``rising`` or ``falling``) at most ``within`` seconds after ``after``."""
    if edge not in (rising, falling):
        raise ValueError(f"edge is rising or falling, got {edge!r}")
    out = CheckResult("responds_within", signal=str(signal),
                      expected=f"{edge} edge within {_fmt(within)} of {_ref_text(after)}")
    try:
        kind, t, v, label = _trace(result, signal)
        out.signal = label
        if kind != "digital":
            raise ValueError("responds_within looks at a digital signal (an LA channel)")
        r0 = _time(result, after)
        _window(result, kind, t, (r0, r0), need_to=None)
    except _Inconclusive as exc:
        return _inc(out, exc)
    ch = _la_number(signal, result.wiring_names)
    edges = [tt for tt, lv in result.capture.la_edges(ch, edge) if tt >= r0]
    if edges:
        d = edges[0] - r0
        out.measured = d
        if d <= within:
            return out
        out.status, out.at = "failed", edges[0]
        out.message = f"{out.signal} had its {edge} edge {_fmt(d)} after {_ref_text(after)}, not within {_fmt(within)}"
        return out
    if t[-1] < r0 + within:
        return _inc(out, _Inconclusive(f"the capture ends at {_fmt(t[-1])}, before {_fmt(r0 + within)}"))
    out.status, out.at = "failed", r0 + within
    out.message = f"{out.signal} had no {edge} edge within {_fmt(within)} of {_ref_text(after)}"
    return out


def cycle_time(result: Any, signal: Any, period: float, tol: float,
               during: Optional[Tuple[float, float]] = None) -> CheckResult:
    """Every period between rising edges of ``signal`` in the window is ``period +- tol``."""
    out = CheckResult("cycle_time", signal=str(signal),
                      expected=f"period {_fmt(period)} +- {_fmt(tol)} in {'the capture' if during is None else _span(during)}")
    try:
        kind, t, v, label = _trace(result, signal)
        out.signal = label
        if kind != "digital":
            raise ValueError("cycle_time looks at a digital signal (an LA channel)")
        w0, w1 = _window(result, kind, t, during)
    except _Inconclusive as exc:
        return _inc(out, exc)
    ch = _la_number(signal, result.wiring_names)
    rises = [tt for tt, _ in result.capture.la_edges(ch, "rising") if w0 <= tt <= w1]
    if len(rises) < 2:
        out.status = "failed"
        out.message = f"{out.signal} had {len(rises)} rising edge(s) in the window: no cycle to measure"
        return out
    devs = [(b - a - period, b) for a, b in zip(rises, rises[1:])]
    worst = max(devs, key=lambda d: abs(d[0]))
    out.measured = abs(worst[0])
    if abs(worst[0]) <= tol:
        return out
    bad = next(b for d, b in devs if abs(d) > tol)
    out.status, out.at = "failed", bad
    out.message = (f"{out.signal} had a period {_fmt(period + worst[0])} (planned {_fmt(period)} +- "
                   f"{_fmt(tol)}); the worst one ended at {_fmt(worst[1])}")
    return out


class _StatRow:
    """A step known only from the pod's per-step counts (``steps_truncated``): its worst lateness."""

    def __init__(self, i: int, line: Any, cmd: str, planned: Any, late: float, count: int) -> None:
        self.i, self.line, self.cmd, self.planned, self.late, self.count = i, line, cmd, planned, late, count


def timing(result: Any, tol: float, steps: Optional[Sequence[Any]] = None) -> CheckResult:
    """Every step with a time is within ``tol`` of its plan: by the capture when the step was measured,
    else by how late the pod started it."""
    if isinstance(tol, bool) or not isinstance(tol, (int, float)) or tol < 0:
        raise ValueError(f"tol is a time in seconds (2 * us), got {tol!r}")
    out = CheckResult("assert_timing", category="timing", tol=float(tol), expected=f"every step within {_fmt(tol)} of plan")
    cap = getattr(result, "capture", None)
    rows: List[Tuple[float, float, Any, str]] = []      # (deviation, lowest it can be, step, basis)
    unsure: List[str] = []
    n_meas = 0
    for s in (steps if steps is not None else result.steps):
        if s.section != "body":
            continue
        if s.measured is not None and s.measured_offset is not None:
            u = clock_uncertainty(cap, s.planned)
            rows.append((abs(s.measured_offset), max(0.0, abs(s.measured_offset) - u), s, "measured"))
            n_meas += 1
            if abs(s.measured_offset) + u > tol >= abs(s.measured_offset) - u:
                unsure.append(f"step {s.i} (line {s.line}) is {_fmt(abs(s.measured_offset))} from its plan in the capture, "
                              f"but the pod sent no clock correction and the capture's clock may be off by up to "
                              f"{_fmt(u)} at that time")
        elif getattr(s, "capture_missed", False):
            unsure.append(f"step {s.i} (line {s.line}) {s.cmd} is not in the capture, so only the pod's own "
                          f"lateness is known")
        elif s.late is not None:
            rows.append((abs(s.late), abs(s.late), s, "late"))
    trunc = getattr(result, "steps_truncated", None)
    if steps is None and trunc is not None:
        # Occurrences the pod counted but did not list: its per-step lateness covers all of them.
        by_i = {s.i: s for s in result.steps}
        for st in trunc.per_step:
            vals = [abs(v) for v in (st.late_min, st.late_max) if v is not None]
            if not vals:
                continue
            listed = by_i.get(st.i)
            if listed is not None and listed.section != "body":
                continue
            worst = max(vals)
            rows.append((worst, worst, _StatRow(st.i, getattr(listed, "line", None), getattr(listed, "cmd", "step"),
                                                getattr(listed, "planned", None), worst, st.count), "stats"))
    bad = sorted((r for r in rows if r[1] > tol), key=lambda r: r[0], reverse=True)
    if rows:
        out.measured = max(r[0] for r in rows)
    if not bad:
        if unsure:
            return _inc(out, _Inconclusive(unsure[0] + (f" (and {len(unsure) - 1} more)" if len(unsure) > 1 else "")))
        return out
    out.status = "failed"
    what = "late" if n_meas == 0 else "from plan"
    lines = [f"{len(bad)} of {len(rows)} steps started more than {_fmt(tol)} {what} (worst first):"]
    for dev, _, s, basis in bad[:5]:
        if basis == "stats":
            lines.append(f"  step {s.i} line {s.line} {s.cmd}: up to {_fmt(s.late)} late in {s.count} runs "
                         f"(the pod counted them but did not list each one)")
            continue
        extra = (f"measured {_fmt(s.measured)}, error {_fmt(s.measured_offset)}" if basis == "measured"
                 else f"started {_fmt(s.started)}, late {_fmt(s.late)}")
        lines.append(f"  step {s.i} line {s.line} {s.cmd}: planned {_fmt(s.planned)}, {extra}")
    if len(bad) > 5:
        lines.append(f"  ... and {len(bad) - 5} more")
    out.message = "\n".join(lines)
    out.at = bad[0][2].planned
    return out


def _inc(out: CheckResult, exc: Exception) -> CheckResult:
    out.status = "inconclusive"
    out.message = f"cannot tell: {exc}"
    return out


def _span(during: Tuple[float, float]) -> str:
    return f"{_fmt(during[0])} to {_fmt(during[1])}"


def _ref_text(after: Any) -> str:
    if after is None:
        return "t0"
    if isinstance(after, StepRef):
        return f"{after.by} {after.ref}" + (f" (iteration {after.iteration})" if after.iteration is not None else "")
    return _fmt(float(after))
