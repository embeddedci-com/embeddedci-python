"""The guard of a timeline: monitors, tasks and a safe state that the pod runs next to the open body.

::

    from embeddedci.benchpod import on_pod
    from embeddedci.benchpod.pod import monitor, safe_state, sleep, task, ms, us

    @on_pod
    def charger_guard(bp):
        with safe_state():
            bp.gpio("CHG_EN").low()
        monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state", name="estop")
        with task(name="watchdog"):
            for _ in range(1000):
                bp.gpio("WDI").high()
                sleep(1 * ms)
                bp.gpio("WDI").low()
                sleep(9 * ms)

    with benchpod.timeline(alongside=charger_guard) as tl:
        benchpod.gpio("CHG_EN").high()
        ...

The guard is an ``@on_pod`` function whose body holds only what runs next to the timeline: ``with
setup():``, ``with safe_state():``, ``monitor(...)`` statements (they watch the whole timeline), ``with
task(...):`` blocks, and optionally a ``try:`` around the monitors and tasks with a ``finally:``. The
timed commands are the Python code in the ``with benchpod.timeline()`` block, which the pod runs as the
body's open end, after its own statements. Needs pod firmware with ``sequence_timeline_guard``
(and ``sequence_tasks`` for a task).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = ["GUARD_FEATURE", "TASKS_FEATURE", "Guard", "parse_guard"]

#: The pod feature a guard needs.
GUARD_FEATURE = "sequence_timeline_guard"
#: The pod feature a guard with a ``task`` needs.
TASKS_FEATURE = "sequence_tasks"

_WORDS = "setup, safe_state, monitor and task"


class GuardError(ValueError):
    """A guard that cannot be one (raised as a ``TimelineError`` by the timeline)."""


@dataclass
class _Segment:
    """Lines of the guard's source (1-based program lines ``first`` to ``last``)."""

    first: int
    last: int


@dataclass
class Guard:
    """A parsed guard: its source split into the parts the timeline's program is built from."""

    name: str
    filename: str
    line_offset: int
    lines: List[str]
    header: _Segment
    indent: str
    setup: List[_Segment] = field(default_factory=list)
    safe_state: Optional[_Segment] = None
    watch: List[_Segment] = field(default_factory=list)
    #: The guard's own ``try: ... finally:`` around monitors and tasks (the whole statement).
    try_finally: Optional[_Segment] = None
    monitors: int = 0
    tasks: int = 0

    def site(self, line: int) -> Tuple[str, int]:
        """The user's ``(file, line)`` for a line of the guard's source."""
        return self.filename, line + self.line_offset

    def build(self, safe: Sequence[Tuple[str, Tuple[str, int]]], final: Sequence[Tuple[str, Tuple[str, int]]]
              ) -> Tuple[str, Dict[int, Tuple[str, int]]]:
        """The timeline's program: the guard, with the ``tl.safe_state()`` and ``tl.cleanup()`` calls (rendered
        lines and their call sites) put where the pod expects them. Returns the source and, for every line of
        it, the user's ``(file, line)``."""
        if safe and self.safe_state is not None:
            raise GuardError(f"the alongside function {self.name} has a `with safe_state():` and the timeline declares "
                             f"tl.safe_state() too: put all of it in its safe_state")
        if final and self.try_finally is not None:
            raise GuardError(f"the alongside function {self.name} has a `try: ... finally:` and the timeline declares "
                             f"tl.cleanup() too: put all of it in its finally")
        out: List[str] = []
        sites: Dict[int, Tuple[str, int]] = {}

        def copy(seg: _Segment, extra: str = "") -> None:
            for ln in range(seg.first, seg.last + 1):
                text = self.lines[ln - 1]
                out.append(extra + text if text.strip() else text)
                sites[len(out)] = self.site(ln)

        def emit(text: str, site: Tuple[str, int]) -> None:
            out.append(text)
            sites[len(out)] = site

        copy(self.header)
        for seg in self.setup:
            copy(seg)
        if self.safe_state is not None:
            copy(self.safe_state)
        elif safe:
            emit(self.indent + "with safe_state():", safe[0][1])
            for text, site in safe:
                emit(self.indent * 2 + text, site)
        if final:
            emit(self.indent + "try:", final[0][1])
            for seg in self.watch:
                copy(seg, self.indent)
            if not self.watch:
                emit(self.indent * 2 + "pass", final[0][1])
            emit(self.indent + "finally:", final[0][1])
            for text, site in final:
                emit(self.indent * 2 + text, site)
        else:
            for seg in self.watch:
                copy(seg)
            if self.try_finally is not None:
                copy(self.try_finally)
        if len(out) == self.header.last - self.header.first + 1:
            emit(self.indent + "pass", self.site(self.header.last))
        return "\n".join(out) + "\n", sites


def _call_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _with_word(node: ast.With) -> Optional[str]:
    return _call_name(node.items[0].context_expr) if len(node.items) == 1 else None


def parse_guard(fn: Any) -> Guard:
    """Check ``fn`` is a guard (an ``@on_pod`` function holding only setup, safe_state, monitors and tasks)
    and split its source. Raises :class:`GuardError` with what to change."""
    from .core import OnPodFunction

    if not isinstance(fn, OnPodFunction):
        raise GuardError(f"alongside= takes an @on_pod function (its monitors, tasks and safe_state run next to the "
                         f"timeline), got {fn!r}")
    program = fn._program
    params = list(program.signature.parameters)
    if len(params) != 1:
        raise GuardError(f"the alongside function {program.name} takes only the pod (def {program.name}(bp):): the timeline "
                         f"gives it no arguments")
    lines = program.source.splitlines()
    try:
        tree = ast.parse(program.source)
    except SyntaxError as exc:
        raise GuardError(f"the alongside function {program.name} is not valid Python: {exc}") from None
    fdef = next((n for n in tree.body if isinstance(n, ast.FunctionDef)), None)
    if fdef is None:
        raise GuardError(f"the alongside function {program.name} has no function definition")
    body = list(fdef.body)
    first = body[0]
    indent = lines[first.lineno - 1][:first.col_offset] or "    "
    g = Guard(name=program.name, filename=program.filename, line_offset=program.line_offset, lines=lines,
              header=_Segment(1, first.lineno - 1), indent=indent)

    def where(node: ast.AST) -> str:
        return f"{program.filename}:{getattr(node, 'lineno', 1) + program.line_offset}"

    def bad(node: ast.AST, what: str) -> GuardError:
        return GuardError(f"{where(node)}: {what}. An alongside function holds only `with prepare():`, `with safe_state():`, "
                          f"`monitor(...)` statements and `with task(...):` blocks (and a `try:` around the "
                          f"monitors and tasks with a `finally:`); the timed commands go in the "
                          f"`with benchpod.timeline()` block")

    def watch_item(node: ast.stmt) -> Optional[str]:
        """'monitor' or 'task' for a statement that runs next to the timeline, else None."""
        if isinstance(node, ast.Expr) and _call_name(node.value) == "monitor":
            return "monitor"
        if isinstance(node, ast.With):
            word = _with_word(node)
            if word == "monitor":
                raise bad(node, "`with monitor(...):` watches a block; in a guard write `monitor(...)` as a "
                                "statement, which watches the whole timeline")
            if word == "task":
                return "task"
        return None

    def count(kind: str) -> None:
        if kind == "monitor":
            g.monitors += 1
        else:
            g.tasks += 1

    for i, node in enumerate(body):
        seg = _Segment(node.lineno, node.end_lineno or node.lineno)
        if i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            continue                                    # the docstring
        if isinstance(node, ast.Pass):
            continue
        kind = watch_item(node)
        if kind is not None:
            if g.try_finally is not None:
                raise bad(node, f"a {kind} after the `try: ... finally:`")
            count(kind)
            g.watch.append(seg)
            continue
        if isinstance(node, ast.With) and _with_word(node) == "setup":
            g.setup.append(seg)
            continue
        if isinstance(node, ast.With) and _with_word(node) == "safe_state":
            if g.safe_state is not None:
                raise bad(node, "a second `with safe_state():`")
            g.safe_state = seg
            continue
        if isinstance(node, ast.Try) and node.finalbody and not node.handlers and not node.orelse:
            if g.try_finally is not None:
                raise bad(node, "a second `try: ... finally:`")
            for inner in node.body:
                if isinstance(inner, ast.Pass):
                    continue
                kind = watch_item(inner)
                if kind is None:
                    raise bad(inner, "a timed command in the `try:`")
                count(kind)
            g.try_finally = seg
            continue
        raise bad(node, "a statement that is not part of an alongside function")
    if not (g.monitors or g.tasks or g.safe_state is not None):
        raise GuardError(f"the alongside function {program.name} has no monitor, task or safe_state: leave alongside= out")
    return g
