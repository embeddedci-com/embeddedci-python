"""The fault policy: the test writer decides what fails a test.

The pod reports every fault of a run; the SDK applies the policy. A fault has a **category**
(``step_error``, ``expect``, ``bus``, ``power``, ``connection``, ``timing``, ``unsplit``,
``wait_timeout``, ``deadline``, ``start_timeout``, ``capture``, ``capture_timeout``), an owner (the **bench**:
the pod or SDK side, or the **dut**) and sometimes a BP code. A policy maps them to an action:

* ``"fail"``: the test fails (verdict ``failed`` for a DUT fault, ``error`` for a bench fault,
  which pytest reports as ERROR)
* ``"warn"``: a :class:`BenchPodFaultWarning`, the test goes on
* ``"ignore"``: nothing shown (the fault stays in ``result.faults``)
* ``"retry(n)"`` or ``retry(n)``: run the whole sequence again, up to ``n`` more times. Bench
  faults only. Every attempt stays in ``result.attempts``.

Keys of a policy: a category, ``"bench"`` or ``"dut"`` (every category with that owner), or a BP
code (``"BP0042"``, the finest level). Where it is set, most specific first:

1. the step: ``bp.can.write(0x1, b"", faults={"bus": "ignore"})`` (inside an ``@on_pod`` function)
2. the function: ``@on_pod(faults={"bus": "warn"})`` or ``benchpod.timeline(faults=...)``
3. the test: ``@pytest.mark.benchpod_faults(bus="warn")``
4. the session: ``bp.faults.set(bus="warn")``
5. the project: ``--benchpod-faults bench=retry(2),dut=fail`` or ``[tool.benchpod.faults]`` in
   ``pyproject.toml`` (the command line wins)
6. the defaults (:data:`DEFAULTS`)

``bench=`` and ``dut=`` do not reach ``unsplit`` (a note that a step ran its whole command at its
deadline, true of every best-effort step): name it to change it.

A ``wait_timeout``, ``start_timeout`` or ``deadline`` fault always stops the body on the pod (``finally`` still
runs): ``"warn"`` or ``"ignore"`` only keep the test from failing, and the verdict is ``inconclusive``, with a reason
that names the fault (``result.verdict_reason``).

``deadline`` is a ``with deadline(T, fault=True)`` block that ran out. It is the test's own limit on the
device under test, so it is DUT-owned like ``wait_timeout`` and fails by default (the pod reports it only
when the test wrote ``fault=True``; a deadline without it just ends the loop). ``wait_timeout`` also covers
a polled ``bp.wait_for(condition, ...)``, ``bp.uart.wait_for`` and ``bp.can.wait_for`` that ran out.

Safety (pod firmware 4.1.0 or later): ``monitor`` is a ``monitor(...)`` whose condition failed
(``on_fail="fault"``; DUT-owned, fails by default); ``max_duration`` is an output held past its
``max_duration=`` (DUT-owned, fails by default); ``safe_state`` is a step of the safe state that failed (bench,
fails by default); ``connection`` is also reported by the pod when the run's link was lost. A run that tripped
``safe_state`` for a lost link, an abort or a timeout with no failing fault is ``inconclusive``.

``timing`` is a bounded step that started more than 2 us after its planned time. It is a bench
fault whose default action is ``warn`` (the step ran; the run's status does not change): set
``timing="fail"`` to make a late bounded step fail the test. A ``timing`` fault with
``guarantee_broken`` (a hard step that landed off its plan by more than one FPGA clock, was deferred,
collided, replaced, not applied, or ran bounded) fails by default, with or without a tolerance;
name ``timing="warn"`` (or ``timing(max_misses=N)``) at the step, function, test, session or project level
to allow it.

Whatever the action, every fault and every attempt is kept in the result: ``ignore`` only means
"not shown", and a retried pass keeps its failed attempts, so flakiness stays visible.
"""

from __future__ import annotations

import contextvars
import re
import warnings
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ..errors import BenchPodError, BenchPodWarning
from .checks import CheckResult
from .result import FAULT_OWNERS, SequenceFault, SequenceResult, SequenceTimingError

__all__ = ["BenchPodFaultWarning", "SequenceFaultError", "SequenceBenchError", "FaultPolicy", "Action",
           "retry", "timing", "DEFAULTS", "CATEGORIES", "parse_faults", "parse_faults_option"]


class BenchPodFaultWarning(BenchPodWarning):
    """A fault whose action is ``warn``, or a retried attempt, or an inconclusive run. Raised
    through :func:`warnings.warn`, so pytest lists it; ``-W error::BenchPodFaultWarning`` makes
    every one an error."""


def _where(result: SequenceResult, path: Optional[str] = None) -> str:
    """``test_x.py:`` for the first part of a fault line: the file the sequence is in, relative to the
    working directory when it is under it (so the editor and CI annotations jump to it)."""
    import os

    path = result.filename if path is None else path
    if not path:
        return ""
    try:
        rel = os.path.relpath(path)
        path = rel if not rel.startswith("..") else path
    except ValueError:
        pass
    return path


def _why(f: SequenceFault, bench: bool) -> str:
    """The second line of a fault: whose it is and what the policy did."""
    who = "bench fault (the pod, the link or the SDK); reported as an ERROR" if f.owner == "bench" \
        else "device fault"
    if "(" in f.action:
        what = f.action
    elif f.level == "default":
        what = f"fails the test by default (faults={{\"{f.category}\": \"warn\"}} to allow it)"
    elif f.action.startswith("fail"):
        what = f"fails the test (set at the {f.level} level)"
    else:
        what = f"{f.action} (set at the {f.level} level)"
    return f"{who}; {what}" if f.owner == "dut" else f"{who}; {what}"


class SequenceFaultError(BenchPodError, AssertionError):
    """The fault policy failed the run because of the device under test. ``result`` is the
    :class:`~embeddedci.benchpod.SequenceResult`, ``faults`` the faults that failed it."""

    def __init__(self, message: str, result: SequenceResult, faults: List[SequenceFault]) -> None:
        super().__init__(message)
        self.result = result
        self.faults = faults


class SequenceBenchError(SequenceFaultError):
    """The fault policy failed the run because of the bench (the pod, the link or the SDK), not
    the device under test. pytest reports it as ERROR instead of FAILED."""


# pytest's one-line summary prints the class by its module path: keep that short.
for _cls in (SequenceFaultError, SequenceBenchError):
    _cls.__module__ = "embeddedci.benchpod"


#: Categories reported in this release, with their default action.
DEFAULTS: Dict[str, str] = {
    "step_error": "fail", "expect": "fail", "bus": "fail", "power": "fail", "connection": "fail",
    "wait_timeout": "fail", "deadline": "fail", "start_timeout": "fail", "timing": "warn", "unsplit": "ignore", "capture": "warn",
    "monitor": "fail", "safe_state": "fail", "max_duration": "fail", "capture_timeout": "fail",
}
#: The categories you can set, in the order the docs list them.
CATEGORIES: Tuple[str, ...] = tuple(DEFAULTS)
#: Categories that exist but are not reported yet: setting one is an error, not a silent no-op.
_LATER: Dict[str, str] = {}
_OWNERS = ("bench", "dut")
_CODE = re.compile(r"^BP\d{4}$")
_RETRY = re.compile(r"^retry\(\s*(\d+)\s*\)$")
_MISSES = re.compile(r"^timing\(\s*max_misses\s*=\s*(\d+)\s*\)$")


@dataclass(frozen=True)
class Action:
    """What to do with a fault: ``kind`` is ``fail``, ``warn``, ``ignore`` or ``retry`` (with
    ``retries`` more runs)."""

    kind: str
    retries: int = 0
    #: ``timing(max_misses=N)``: the first N faults of the category are warnings, the rest fail.
    max_misses: Optional[int] = None

    def __str__(self) -> str:
        if self.max_misses is not None:
            return f"timing(max_misses={self.max_misses})"
        return f"retry({self.retries})" if self.kind == "retry" else self.kind


def timing(max_misses: int) -> Action:
    """The action ``timing(max_misses=N)`` for the ``timing`` category: up to ``N`` timing faults in a
    run are warnings, the rest fail the test (``faults={"timing": timing(max_misses=2)}``)."""
    if isinstance(max_misses, bool) or not isinstance(max_misses, int) or max_misses < 0:
        raise ValueError(f"timing(max_misses=N) takes a count of 0 or more, got {max_misses!r}")
    return Action("fail", 0, max_misses)


def retry(n: int) -> Action:
    """The action ``retry(n)``: run the whole sequence again, up to ``n`` more times, when a bench
    fault happens. ``faults={"bench": retry(2)}`` or the string ``"retry(2)"``."""
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 10:
        raise ValueError(f"retry(n) takes 1..10 retries, got {n!r}")
    return Action("retry", n)


def parse_action(value: Any) -> Action:
    if isinstance(value, Action):
        return value
    text = str(value).strip().lower()
    if text in ("fail", "warn", "ignore"):
        return Action(text)
    m = _RETRY.match(text)
    if m:
        return retry(int(m.group(1)))
    m = _MISSES.match(text)
    if m:
        return timing(int(m.group(1)))
    raise ValueError(f"unknown fault action {value!r}: use 'fail', 'warn', 'ignore' or 'retry(n)'")


def _check_key(key: str) -> str:
    k = str(key).strip()
    if k in _OWNERS or k in DEFAULTS or _CODE.match(k.upper()):
        return k.upper() if _CODE.match(k.upper()) else k
    if k in _LATER:
        raise ValueError(f"fault category {k!r}: {_LATER[k]}")
    raise ValueError(f"unknown fault key {key!r}: use a category ({', '.join(CATEGORIES)}), "
                     f"'bench' or 'dut', or a BP code like 'BP0042'")


def parse_faults(mapping: Optional[Mapping[str, Any]]) -> Dict[str, Action]:
    """Validate a ``{key: action}`` mapping (see the module docstring) into actions."""
    out: Dict[str, Action] = {}
    for key, value in (mapping or {}).items():
        k = _check_key(key)
        action = parse_action(value)
        if action.kind == "retry" and (k == "dut" or FAULT_OWNERS.get(k) == "dut"):
            raise ValueError(f"{k}={action}: only bench faults can be retried (a DUT fault is a "
                             "result, not flakiness); use 'fail', 'warn' or 'ignore'")
        if action.max_misses is not None and k != "timing":
            raise ValueError(f"{k}={action}: timing(max_misses=N) is an action of the 'timing' category only")
        out[k] = action
    return out


def parse_faults_option(text: str) -> Dict[str, Action]:
    """The command line form: ``"bench=retry(2),dut=fail,bus=warn"``."""
    mapping: Dict[str, str] = {}
    for part in (p.strip() for p in text.split(",") if p.strip()):
        if "=" not in part:
            raise ValueError(f"--benchpod-faults wants key=action pairs, got {part!r}")
        k, _, v = part.partition("=")
        mapping[k.strip()] = v.strip()
    return parse_faults(mapping)


class _Layer:
    """One level of the policy: a named set of actions."""

    def __init__(self, level: str, actions: Optional[Mapping[str, Action]] = None) -> None:
        self.level = level
        self.actions: Dict[str, Action] = dict(actions or {})

    def lookup(self, f: SequenceFault) -> Optional[Action]:
        """The action for ``f``: its BP code, else its category, else its owner."""
        if f.code and f.code.upper() in self.actions:
            return self.actions[f.code.upper()]
        if f.category in self.actions:
            return self.actions[f.category]
        if f.category == "unsplit":      # informational: only named explicitly, never by bench=/dut=
            return None
        return self.actions.get(f.owner)


class FaultPolicy:
    """The session level of the policy, ``benchpod.faults``: ``benchpod.faults.set(bus="warn")``."""

    def __init__(self) -> None:
        self._layer = _Layer("session")

    def set(self, **faults: Any) -> None:
        """Set actions for this connection (keyword: category, ``bench``, ``dut``; a BP code goes
        in :meth:`set_code`). Replaces earlier values of the same key."""
        self._layer.actions.update(parse_faults(faults))

    def set_code(self, code: str, action: Any) -> None:
        """Set the action for one BP code: ``benchpod.faults.set_code("BP0042", "ignore")``."""
        self._layer.actions.update(parse_faults({code: action}))

    def clear(self) -> None:
        """Forget everything set on this level."""
        self._layer.actions.clear()

    def get(self) -> Dict[str, str]:
        """What is set on this level, as text."""
        return {k: str(v) for k, v in self._layer.actions.items()}


# -- ambient levels: set by the pytest plugin -------------------------------------------------

#: The test's ``benchpod_faults`` marker (set by the plugin around each test).
_marker: contextvars.ContextVar[Optional[_Layer]] = contextvars.ContextVar("benchpod_marker_faults", default=None)
#: The project level: ``pyproject.toml``, then the command line on top of it.
_project: List[_Layer] = []


def set_marker_faults(actions: Optional[Mapping[str, Any]]) -> "contextvars.Token[Optional[_Layer]]":
    return _marker.set(_Layer("test marker", parse_faults(actions)) if actions is not None else None)


def reset_marker_faults(token: "contextvars.Token[Optional[_Layer]]") -> None:
    _marker.reset(token)


def project_faults() -> List[_Layer]:
    """A copy of the project level, for :func:`restore_project_faults`."""
    return list(_project)


def restore_project_faults(layers: List[_Layer]) -> None:
    """Put back the project level that :func:`project_faults` returned: a pytest session run inside another
    (pytester) must not leave its ``--benchpod-faults`` to the outer session's later tests."""
    _project[:] = layers


def set_project_faults(pyproject: Optional[Mapping[str, Any]], cli: Optional[Mapping[str, Any]]) -> None:
    """The project level (the plugin calls this at start): ``[tool.benchpod.faults]`` and
    ``--benchpod-faults``; the command line wins."""
    _project.clear()
    if cli:
        _project.append(_Layer("command line", parse_faults(cli)))
    if pyproject:
        _project.append(_Layer("pyproject.toml", parse_faults(pyproject)))


class Resolver:
    """Decides the action of each fault of a run. ``step`` is ``{line: {key: action}}`` from the
    function's source, ``function`` the ``@on_pod(faults=)`` mapping."""

    def __init__(self, pod: Any, *, function: Optional[Mapping[str, Any]] = None,
                 step: Optional[Mapping[int, Mapping[str, Any]]] = None) -> None:
        self._step = {int(line): _Layer("step", parse_faults(m)) for line, m in (step or {}).items()}
        self._function = _Layer("function", parse_faults(function)) if function else None
        policy = getattr(pod, "faults", None)
        self._session = policy._layer if isinstance(policy, FaultPolicy) else None
        self._defaults = _Layer("default", {k: Action(v) for k, v in DEFAULTS.items()})

    def _layers_for(self, f: SequenceFault) -> Iterable[_Layer]:
        if f.line is not None and f.line in self._step:
            yield self._step[f.line]
        if self._function is not None:
            yield self._function
        marker = _marker.get()
        if marker is not None:
            yield marker
        if self._session is not None:
            yield self._session
        yield from _project
        if f.category == "timing" and f.tol is not None:      # a tolerance the test gave: it fails by default
            yield _Layer("tolerance", {"timing": Action("fail")})
        if f.category == "timing" and f.guarantee_broken:     # a hard step missed its guarantee: fails by default
            yield _Layer("guarantee", {"timing": Action("fail")})
        yield self._defaults

    def timing_budget(self) -> Optional[int]:
        """The N of a ``timing(max_misses=N)`` action that governs the ``timing`` category at the function, test,
        session or project level (the first level that names ``timing``, ``bench`` or a timing BP code), else
        None. The run sends it to the pod as ``max_misses``."""
        probe = SequenceFault(category="timing")
        layers: List[_Layer] = []
        if self._function is not None:
            layers.append(self._function)
        marker = _marker.get()
        if marker is not None:
            layers.append(marker)
        if self._session is not None:
            layers.append(self._session)
        layers.extend(_project)
        for layer in layers:
            action = layer.lookup(probe)
            if action is not None:
                return action.max_misses
        return None

    def own_timing_lines(self) -> List[int]:
        """The source lines whose call has its own step-level policy for ``timing``: the pod does not count
        their misses against ``max_misses``."""
        probe = SequenceFault(category="timing")
        return sorted(line for line, layer in self._step.items() if layer.lookup(probe) is not None)

    def resolve(self, f: SequenceFault) -> Action:
        for layer in self._layers_for(f):
            action = layer.lookup(f)
            if action is not None:
                f.level = layer.level
                f.action = str(action)
                return action
        f.action, f.level = "warn", "default"      # a category this SDK does not know yet
        return Action("warn")


def collect_faults(result: SequenceResult) -> None:
    """Add the faults the SDK derives from the result: a failed ``check`` without an ``expect``
    fault of its own."""
    have = {(f.line, f.message) for f in result.faults if f.category == "expect"}
    for c in result.checks:
        if not c.ok and (c.line, c.message) not in have:
            result.faults.append(SequenceFault(category="expect", message=c.message or "check failed",
                                               line=c.line))


def add_unsplit(result: SequenceResult, resolver: Resolver) -> None:
    """One ``unsplit`` fault per step that ran its whole command at the deadline, but only when
    the policy would show it (``warn`` or stronger): the default ``ignore`` keeps ``faults``
    empty for a clean run."""
    if any(f.category == "unsplit" for f in result.faults):
        return
    for s in result.steps:
        if not s.unsplit:
            continue
        f = SequenceFault(category="unsplit", step=s.i, line=s.line,
                          message=f"{s.cmd} ran its whole command at the step's deadline")
        if str(resolver.resolve(f)) != "ignore":
            result.faults.append(f)


@dataclass
class Outcome:
    """The policy applied to one attempt."""

    failing: List[SequenceFault]
    retry: int            # the most retries asked for by a fault in this attempt (0: none)
    warnings: List[SequenceFault]


def apply(result: SequenceResult, resolver: Resolver) -> Outcome:
    """Resolve every fault's action; returns the failing and warned faults and the retries asked
    for. Sets ``result.faults[i].action``/``level``."""
    collect_faults(result)
    add_unsplit(result, resolver)
    failing: List[SequenceFault] = []
    warned: List[SequenceFault] = []
    retries = 0
    misses = 0
    for f in result.faults:
        a = resolver.resolve(f)
        if a.max_misses is not None:
            misses += 1
            if misses <= a.max_misses:
                f.action = f"warn ({misses} of {a.max_misses} allowed timing misses)"
                warned.append(f)
                continue
            f.action = f"fail (more than {a.max_misses} timing misses)"
        if a.kind == "fail":
            failing.append(f)
        elif a.kind == "warn":
            warned.append(f)
        elif a.kind == "retry":
            retries = max(retries, a.retries)
            failing.append(f)           # still failing when the retries run out
    return Outcome(failing=failing, retry=retries, warnings=warned)


#: Faults that stop the body on the pod whatever the policy says: the policy only decides whether the test fails.
STOPPING = ("wait_timeout", "start_timeout", "deadline")


def stop_reason(result: SequenceResult) -> str:
    """Why a run that no fault failed still stopped early, from the first ``wait_timeout``, ``start_timeout`` or
    ``deadline`` fault whose action is ``warn`` or ``ignore``: ``"the wait_for at line 12 timed out (wait_timeout:
    warn) and stopped the body; the steps after it did not run"``. ``""`` when there is none."""
    for f in result.faults:
        kind = (f.action or "").split(" ")[0]
        if f.category not in STOPPING or kind not in ("warn", "ignore"):
            continue
        at = f" at line {f.line}" if f.line else ""
        policy = f"({f.category}: {kind})"
        if f.category == "start_timeout":
            return f"the start_on edge did not come in time {policy}, so the body did not run"
        if f.category == "deadline":
            return f"the deadline{at} ran out {policy} and stopped the body; the steps after it did not run"
        cmd = next((s.cmd for s in result.steps if f.step is not None and s.i == f.step and s.cmd), "wait_for")
        return f"the {cmd}{at} timed out {policy} and stopped the body; the steps after it did not run"
    return ""


def finish(result: SequenceResult, outcome: Outcome, *, stacklevel: int = 3) -> Optional[SequenceFaultError]:
    """Set the verdict, emit the warnings and return the error to raise (None when none)."""
    for f in outcome.warnings:
        warnings.warn(BenchPodFaultWarning(f"sequence fault (warn): {f}"), stacklevel=stacklevel)
    for prev in result.attempts:
        bad = ", ".join(str(f) for f in prev.faults if f.action.startswith("retry")) or "a fault"
        warnings.warn(BenchPodFaultWarning(f"sequence attempt {prev.attempt} failed and was retried: {bad}"),
                      stacklevel=stacklevel)
    if outcome.failing:
        bench = any(f.owner == "bench" for f in outcome.failing)
        result.verdict = "error" if bench else "failed"
        lines: List[str] = []
        where = _where(result)
        for f in outcome.failing:
            lines.append(f.describe(result.wiring_names, where,
                                    None if result.linemap is None else
                                    (lambda n: (_where(result, result.where(n)[0]), result.where(n)[1]))))
            lines.append(f"  {_why(f, bench)}")
        if result.attempt > 1:
            lines.append(f"  after {result.attempt} attempts")
        err = (SequenceBenchError if bench else SequenceFaultError)("\n".join(lines), result, outcome.failing)
        return err
    if result.status != "done":
        result.verdict = "inconclusive"
        result.verdict_reason = stop_reason(result) or (f"it ended {result.status} with no failing fault; the steps "
                                                        f"after the stop did not run")
        warnings.warn(BenchPodFaultWarning(f"sequence inconclusive: {result.verdict_reason}"),
                      stacklevel=stacklevel)
        return None
    if result.verdict_reason:
        result.verdict = "inconclusive"
        warnings.warn(BenchPodFaultWarning(f"sequence inconclusive: {result.verdict_reason}"),
                      stacklevel=stacklevel)
        return None
    result.verdict = "passed"
    return None


class SequenceTimingFault(SequenceBenchError, SequenceTimingError):
    """``assert_timing`` failed: steps were off their plan by more than the tolerance. A bench fault
    (pytest reports ERROR) and a :class:`SequenceTimingError`."""


def apply_check(result: SequenceResult, cr: CheckResult, *, stacklevel: int = 3) -> CheckResult:
    """Record a check's result on ``result`` and apply the fault policy to a failure: the fault is added
    to ``result.faults``; ``fail`` raises (:class:`SequenceFaultError`, a DUT fault, or
    :class:`SequenceBenchError`), ``warn`` warns, ``ignore`` keeps the fault quietly. An inconclusive check
    adds a ``capture`` fault and makes the verdict ``inconclusive``."""
    __tracebackhide__ = True
    cr.reevaluated = result.reevaluated
    result.capture_checks.append(cr)
    if cr.status == "passed":
        return cr
    resolver = result._resolver or Resolver(None)
    if cr.status == "inconclusive":
        f = SequenceFault(category="capture", message=f"{cr.name}({cr.signal}): {cr.message}" if cr.signal
                          else f"{cr.name}: {cr.message}")
        reason = f.message
    else:
        f = SequenceFault(category=cr.category, message=cr.message, tol=cr.tol)
        reason = ""
    cr.fault = f
    result.faults.append(f)
    action = resolver.resolve(f)
    if cr.status == "inconclusive":
        if result.verdict not in ("failed", "error"):
            result.verdict = "inconclusive"
            result.verdict_reason = result.verdict_reason or reason
        warnings.warn(BenchPodFaultWarning(f"sequence inconclusive: {reason}"), stacklevel=stacklevel)
        if action.kind != "fail":
            return cr
    elif action.kind == "warn":
        warnings.warn(BenchPodFaultWarning(f"sequence fault (warn): {f}"), stacklevel=stacklevel)
        return cr
    elif action.kind == "ignore":
        return cr
    bench = f.owner == "bench"
    result.verdict = "error" if bench else "failed"
    text = (f"sequence {result.verdict}: {f}  [{f.owner}, {f.action} from {f.level}]")
    cls = SequenceTimingFault if cr.category == "timing" else (SequenceBenchError if bench else SequenceFaultError)
    raise cls(text, result, [f])
