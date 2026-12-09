"""The fault policy: the test writer decides what fails a test.

The pod reports every fault of a run; the SDK applies the policy. A fault has a **category**
(``step_error``, ``expect``, ``bus``, ``power``, ``connection``, ``timing``, ``unsplit``,
``wait_timeout``, ``start_timeout``; ``capture`` comes in a later release), an owner (the **bench**:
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
2. the function: ``@on_pod(faults={"bus": "warn"})`` or ``bp.sequence(faults=...)``
3. the test: ``@pytest.mark.benchpod_faults(bus="warn")``
4. the session: ``bp.faults.set(bus="warn")``
5. the project: ``--benchpod-faults bench=retry(2),dut=fail`` or ``[tool.benchpod.faults]`` in
   ``pyproject.toml`` (the command line wins)
6. the defaults (:data:`DEFAULTS`)

``bench=`` and ``dut=`` do not reach ``unsplit`` (a note that a step ran its whole command at its
deadline, true of every best-effort step): name it to change it.

``timing`` is a bounded step that started more than 2 us after its planned time. It is a bench
fault whose default action is ``warn`` (the step ran; the run's status does not change): set
``timing="fail"`` to make a late bounded step fail the test.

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
from .result import FAULT_OWNERS, SequenceFault, SequenceResult

__all__ = ["BenchPodFaultWarning", "SequenceFaultError", "SequenceBenchError", "FaultPolicy", "Action",
           "retry", "DEFAULTS", "CATEGORIES", "parse_faults", "parse_faults_option"]


class BenchPodFaultWarning(BenchPodWarning):
    """A fault whose action is ``warn``, or a retried attempt, or an inconclusive run. Raised
    through :func:`warnings.warn`, so pytest lists it; ``-W error::BenchPodFaultWarning`` makes
    every one an error."""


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


#: Categories reported in this release, with their default action.
DEFAULTS: Dict[str, str] = {
    "step_error": "fail", "expect": "fail", "bus": "fail", "power": "fail", "connection": "fail",
    "wait_timeout": "fail", "start_timeout": "fail", "timing": "warn", "unsplit": "ignore",
}
#: The categories you can set, in the order the docs list them.
CATEGORIES: Tuple[str, ...] = tuple(DEFAULTS)
#: Categories that exist but are not reported yet: setting one is an error, not a silent no-op.
_LATER = {"capture": "capture faults arrive with captures"}
_OWNERS = ("bench", "dut")
_CODE = re.compile(r"^BP\d{4}$")
_RETRY = re.compile(r"^retry\(\s*(\d+)\s*\)$")


@dataclass(frozen=True)
class Action:
    """What to do with a fault: ``kind`` is ``fail``, ``warn``, ``ignore`` or ``retry`` (with
    ``retries`` more runs)."""

    kind: str
    retries: int = 0

    def __str__(self) -> str:
        return f"retry({self.retries})" if self.kind == "retry" else self.kind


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
        if f.cat in self.actions:
            return self.actions[f.cat]
        if f.cat == "unsplit":      # informational: only named explicitly, never by bench=/dut=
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
        yield self._defaults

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
    have = {(f.line, f.message) for f in result.faults if f.cat == "expect"}
    for c in result.checks:
        if not c.ok and (c.line, c.message) not in have:
            result.faults.append(SequenceFault(cat="expect", message=c.message or "check failed",
                                               line=c.line))


def add_unsplit(result: SequenceResult, resolver: Resolver) -> None:
    """One ``unsplit`` fault per step that ran its whole command at the deadline, but only when
    the policy would show it (``warn`` or stronger): the default ``ignore`` keeps ``faults``
    empty for a clean run."""
    if any(f.cat == "unsplit" for f in result.faults):
        return
    for s in result.steps:
        if not s.unsplit:
            continue
        f = SequenceFault(cat="unsplit", step=s.i, line=s.line,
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
    for f in result.faults:
        a = resolver.resolve(f)
        if a.kind == "fail":
            failing.append(f)
        elif a.kind == "warn":
            warned.append(f)
        elif a.kind == "retry":
            retries = max(retries, a.retries)
            failing.append(f)           # still failing when the retries run out
    return Outcome(failing=failing, retry=retries, warnings=warned)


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
        lines = [f"sequence {result.verdict}: " + ("a bench fault" if bench else "the device under test")
                 + f" ({len(outcome.failing)} fault{'s' if len(outcome.failing) != 1 else ''})"]
        for f in outcome.failing:
            lines.append(f"  {f}  [{f.owner}, {f.action} from {f.level}]")
        if result.attempt > 1:
            lines.append(f"  after {result.attempt} attempts")
        err = (SequenceBenchError if bench else SequenceFaultError)("\n".join(lines), result, outcome.failing)
        return err
    if result.status != "done":
        result.verdict = "inconclusive"
        warnings.warn(BenchPodFaultWarning(
            f"sequence inconclusive: it ended {result.status} with no failing fault; the steps after the "
            f"stop did not run"), stacklevel=stacklevel)
        return None
    result.verdict = "passed"
    return None
