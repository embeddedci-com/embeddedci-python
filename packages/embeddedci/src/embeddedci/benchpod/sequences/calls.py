"""Calling other functions from a sequence.

A timed sequence may call other functions of its source with the pod first (``pulse(bp, "A")``,
``v = settle(bp)``, ``return settle(bp)``); the pod's compiler copies the called function's body to each
call. The pod takes one source, so the SDK collects the functions a ``@on_pod`` function calls (called as
``f(bp, ...)``, and the functions they call) and sends them before the sequence, which is the last function.

Functions of the sequence's own file keep their file lines (the gaps between them are blank lines), so a line
the pod reports is a line of the file, and ``line_offset`` is still the first line's minus one; they must be
above the sequence. A helper imported from another file (``from rigs import pulse``) cannot keep its line:
then the text is laid out helpers first, the pod's lines are lines of that text and the returned line map
says which file and line each one is (``Program.linemap``, ``SequenceResult.where``).

:func:`inline_calls` is the same inlining as the pod's, on a syntax tree, for the simulation.
"""

from __future__ import annotations

import ast
import copy
import inspect
import os
import textwrap
import types
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

#: What the pod's compiler allows (firmware API.md, "Calling functions").
MAX_FUNCTIONS = 8
MAX_CALL_DEPTH = 3


class CallsError(ValueError):
    """The functions a sequence calls cannot be sent as one source. The message says what to change."""


@dataclass
class Part:
    """One function of the program: its text (dedented) and where it starts in its file."""

    name: str
    text: str
    first: int          # line in the file of the text's first line (a decorator, else the def)
    fn: Optional[Callable[..., Any]] = None
    file: str = ""      # the file it is defined in

    @property
    def nlines(self) -> int:
        return self.text.count("\n")


def called_names(tree: ast.AST, pod: str) -> List[str]:
    """Names called as ``name(pod, ...)`` anywhere in ``tree``, in source order, each once."""
    found: List[Tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args
                and isinstance(node.args[0], ast.Name) and node.args[0].id == pod):
            found.append((node.lineno, node.col_offset, node.func.id))
    out: List[str] = []
    for _, _, name in sorted(found):
        if name not in out:
            out.append(name)
    return out


def _pod_name(tree: ast.Module) -> str:
    fn = next((n for n in reversed(tree.body) if isinstance(n, ast.FunctionDef)), None)
    return fn.args.args[0].arg if fn is not None and fn.args.args else "bp"


def _lookup(fn: Callable[..., Any], name: str) -> Optional[Callable[..., Any]]:
    """The plain function ``name`` refers to in ``fn``'s module (or its closure); an ``@on_pod`` function
    gives the function it wraps."""
    try:
        nonlocal_vars = inspect.getclosurevars(fn).nonlocals
    except (TypeError, ValueError):
        nonlocal_vars = {}
    obj: Any = nonlocal_vars[name] if name in nonlocal_vars else getattr(fn, "__globals__", {}).get(name)
    inner = getattr(obj, "__wrapped__", None)
    if inner is not None and hasattr(obj, "_program"):
        obj = inner
    return obj if isinstance(obj, types.FunctionType) else None


def _source_of(fn: Callable[..., Any]) -> Tuple[str, int, str]:
    lines, first = inspect.getsourcelines(fn)
    filename = inspect.getsourcefile(fn) or inspect.getfile(fn)
    return textwrap.dedent("".join(lines)), first, filename


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.abspath(a) == os.path.abspath(b)


LineMap = Dict[int, Tuple[str, int]]


def collect(fn: Callable[..., Any], text: str, first: int,
            filename: str) -> Tuple[str, int, List[str], Optional[LineMap]]:
    """The program for ``fn`` (source ``text`` starting at file line ``first``):
    ``(text, line_offset, helpers, linemap)``. Without calls it is ``text`` and ``first - 1`` unchanged.
    ``linemap`` is None unless a helper comes from another file: then ``line_offset`` is 0 and ``linemap`` maps
    each line of the text to ``(file, line)``. Raises :class:`CallsError` for what the pod would refuse
    (recursion, too many functions, calls too deep) and for helpers that cannot go into one source."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text, first - 1, [], None       # the pod reports the syntax error
    seq_name = fn.__name__
    seq = Part(seq_name, text, first, fn, filename)
    parts: Dict[str, Part] = {}
    calls: Dict[str, List[str]] = {}

    def visit(part: Part, ptree: ast.AST, stack: List[str]) -> None:
        names: List[str] = []
        calls[part.name] = names
        for name in called_names(ptree, _pod_name(ptree)):          # type: ignore[arg-type]
            if name == part.name or name in stack:
                loop = (stack[stack.index(name):] if name in stack else []) + [part.name, name]
                raise CallsError(f"{name}() calls itself ({' -> '.join(loop)}): recursion is not supported in "
                                 "sequences; repeat with a for or while loop")
            target = _lookup(part.fn, name) if part.fn is not None else None
            if target is None:
                if _defined_in_file(part.file, name):
                    raise CallsError(f"{name}() is defined below {part.name}, so it does not exist yet when {part.name} is "
                                     f"decorated: define {name} above {part.name} in the file")
                continue                         # a word of the language (the pod checks it) or not a function
            names.append(name)
            if name in parts:
                continue
            try:
                htext, hfirst, hfile = _source_of(target)
            except (OSError, TypeError) as exc:
                raise CallsError(f"the source of {name}() is not available ({exc}); a function a sequence calls "
                                 "must be defined in a file") from None
            helper = Part(name, htext, hfirst, target, hfile)
            parts[name] = helper
            try:
                htree = ast.parse(htext)
            except SyntaxError:
                continue
            visit(helper, htree, stack + [part.name])

    visit(seq, tree, [])
    if not parts:
        return text, first - 1, [], None
    if len(parts) + 1 > MAX_FUNCTIONS:
        raise CallsError(f"{seq_name} reaches {len(parts)} other functions: a source holds at most {MAX_FUNCTIONS} "
                         "functions in all (the pod's limit); merge some of them")
    depth = _depth(seq_name, calls)
    if depth > MAX_CALL_DEPTH:
        raise CallsError(f"the calls under {seq_name} go {depth} deep: the pod takes at most {MAX_CALL_DEPTH} levels "
                         "of calls; write one of the functions where it is called")
    foreign = [p for p in parts.values() if not _same_file(p.file, filename)]
    own = sorted((p for p in parts.values() if _same_file(p.file, filename)), key=lambda p: p.first)
    for p in own:
        if p.first + p.nlines > seq.first:
            raise CallsError(f"{p.name}() is defined below {seq_name}: the pod takes the sequence as the last function, "
                             f"so define {p.name} above {seq_name} in the file")
    if not foreign:
        ordered = own + [seq]
        lines: List[str] = []
        cur = ordered[0].first
        for p in ordered:
            gap = p.first - cur
            if gap < 0:
                raise CallsError(f"{p.name}() overlaps the function above it in the file")
            lines.extend([""] * gap)
            lines.extend(p.text.splitlines())
            cur = p.first + p.nlines
        return "\n".join(lines) + "\n", ordered[0].first - 1, [p.name for p in ordered[:-1]], None
    # helpers from other files: no file line can be kept, so lay the text out helpers first (files in path order,
    # each in file order, then this file's) and keep a map from the text's lines to the files' lines
    foreign.sort(key=lambda p: (os.path.abspath(p.file), p.first))
    for group in (foreign, own):
        for a, b in zip(group, group[1:]):
            if _same_file(a.file, b.file) and b.first < a.first + a.nlines:
                raise CallsError(f"{b.name}() overlaps {a.name}() in {a.file}")
    ordered = foreign + own + [seq]
    out: List[str] = []
    linemap: LineMap = {}
    for p in ordered:
        if out:
            out.append("")
        for i, ln in enumerate(p.text.splitlines()):
            out.append(ln)
            linemap[len(out)] = (p.file, p.first + i)
    for k in range(1, len(out) + 1):
        if k not in linemap:                    # the blank line between two functions: the next one's first line
            linemap[k] = linemap.get(k + 1, (filename, first))
    return "\n".join(out) + "\n", 0, [p.name for p in ordered[:-1]], linemap


def _defined_in_file(filename: str, name: str) -> bool:
    """Whether ``filename`` has a function ``name`` at its top level (checked for a name that is not defined yet)."""
    import linecache

    try:
        tree = ast.parse("".join(linecache.getlines(filename)))
    except SyntaxError:
        return False
    return any(isinstance(n, ast.FunctionDef) and n.name == name for n in tree.body)


def _depth(name: str, calls: Dict[str, List[str]]) -> int:
    return max((1 + _depth(c, calls) for c in calls.get(name, [])), default=0)


def functions_of(source: str) -> List[ast.FunctionDef]:
    """The top-level functions of ``source`` (empty when it does not parse)."""
    try:
        return [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)]
    except SyntaxError:
        return []


def sequence_of(tree: ast.Module) -> Optional[ast.FunctionDef]:
    """The sequence of a program: its last function."""
    return next((n for n in reversed(tree.body) if isinstance(n, ast.FunctionDef)), None)


# -- inlining on the syntax tree (the simulation) ---------------------------------------------------------------

#: Names a called function may use that are not its own: the language's words and the time units.
_NOT_LOCAL = frozenset({"True", "False", "None", "check", "sleep", "at", "fail", "monitor", "setup", "safe_state",
                        "task", "deadline", "abs", "min", "max", "round", "range", "len", "int", "float",
                        "s", "ms", "us", "ns", "V", "mV", "A", "mA", "uA", "Hz", "kHz", "MHz"})


class _Rename(ast.NodeTransformer):
    def __init__(self, names: Dict[str, str]) -> None:
        self.names = names

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id in self.names:
            return ast.copy_location(ast.Name(id=self.names[node.id], ctx=node.ctx), node)
        return node


def _assigned(body: Sequence[ast.stmt]) -> Set[str]:
    out: Set[str] = set()
    for st in body:
        for node in ast.walk(st):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                out.add(node.id)
    return out


def _call_of(st: ast.stmt, funcs: Dict[str, ast.FunctionDef], pod: str) -> Optional[ast.Call]:
    value: Optional[ast.expr] = None
    if isinstance(st, (ast.Expr, ast.Return)):
        value = st.value
    elif isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
        value = st.value
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in funcs and value.args
            and isinstance(value.args[0], ast.Name) and value.args[0].id == pod):
        return value
    return None


class _Inliner:
    def __init__(self, funcs: Dict[str, ast.FunctionDef], pod: str) -> None:
        self.funcs = funcs
        self.pod = pod
        self.copies = 0
        self.nth: Dict[str, int] = {}     # copies made of each function so far: which copy a node belongs to

    def block(self, body: Sequence[ast.stmt]) -> List[ast.stmt]:
        out: List[ast.stmt] = []
        for st in body:
            call = _call_of(st, self.funcs, self.pod)
            if call is not None:
                out.extend(self.expand(st, call))
                continue
            for field_name in ("body", "orelse", "finalbody"):
                sub = getattr(st, field_name, None)
                if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt):
                    setattr(st, field_name, self.block(sub))
            out.append(st)
        return out

    def expand(self, st: ast.stmt, call: ast.Call) -> List[ast.stmt]:
        """The statements of the called function for this call, its names made unique, with the arguments
        assigned first and the return value assigned (or returned) at the end."""
        name = call.func.id                                          # type: ignore[union-attr]
        callee = copy.deepcopy(self.funcs[name])
        self.copies += 1
        nth = self.nth.get(name, 0)
        self.nth[name] = nth + 1
        for node in ast.walk(callee):
            node._nth = nth                                          # type: ignore[attr-defined]
        tag = f"__c{self.copies}_"
        params = [a.arg for a in callee.args.args]
        cpod = params[0] if params else self.pod
        body = list(callee.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            body = body[1:]                                        # the docstring
        ret: Optional[ast.expr] = None
        if body and isinstance(body[-1], ast.Return):
            ret = body[-1].value
            body = body[:-1]
        local = (set(params[1:]) | _assigned(body)) - _NOT_LOCAL - {cpod}
        names = {n: tag + n for n in local}
        names[cpod] = self.pod
        rename = _Rename(names)
        body = [rename.visit(s) for s in body]
        if ret is not None:
            ret = rename.visit(ret)
        # arguments, bound where the call is. The pod evaluates them in the order they are written (positional, then
        # keyword, a read in one is a step before the call), then binds them to the parameters and fills the
        # defaults (constants): assign in source order, then the defaults
        if len(call.args) - 1 > len(params) - 1:
            raise CallsError(f"line {call.lineno}: too many arguments for `{callee.name}`")
        given: Dict[str, ast.expr] = dict(zip(params[1:], call.args[1:]))
        in_order: List[str] = list(given)
        for kw in call.keywords:
            if kw.arg:
                # the pod's refusals, in its words
                if kw.arg not in params[1:]:
                    raise CallsError(f"line {call.lineno}: no parameter `{kw.arg}` in the called function")
                if kw.arg in given:
                    raise CallsError(f"line {call.lineno}: the argument `{kw.arg}` is given twice "
                                     "(by position and by name)")
                given[kw.arg] = kw.value
                in_order.append(kw.arg)
        first_default = len(params) - len(callee.args.defaults)
        out: List[ast.stmt] = []

        def assign_to(p: str, value: ast.expr) -> None:
            assign = ast.Assign(targets=[ast.Name(id=tag + p, ctx=ast.Store())], value=value, type_comment=None)
            out.append(ast.copy_location(assign, st))

        for p in in_order:
            if p in params[1:]:
                assign_to(p, given[p])
        for k, p in enumerate(params):
            if k == 0 or p in given:
                continue
            if k >= first_default:
                assign_to(p, copy.deepcopy(callee.args.defaults[k - first_default]))
            else:
                raise CallsError(f"line {call.lineno}: {callee.name}() is called without its argument {p!r}")
        out.extend(self.block(body))
        if ret is not None:
            # the return value goes through block(): `return other(bp)` in a helper is one more call to expand
            if isinstance(st, ast.Return):
                final: ast.stmt = ast.copy_location(ast.Return(value=ret), st)
            else:
                target = st.targets[0] if isinstance(st, ast.Assign) else ast.Name(id=tag + "ret", ctx=ast.Store())
                final = ast.copy_location(ast.Assign(targets=[target], value=ret, type_comment=None), st)
            out.extend(self.block([final]))
        elif isinstance(st, ast.Return):
            out.append(ast.copy_location(ast.Return(value=None), st))
        return out


def inline_calls(tree: ast.Module) -> ast.FunctionDef:
    """The program's sequence (its last function) with every call of another function of the source replaced
    by that function's statements, as the pod's compiler does. Lines stay the called function's own, so each
    copy of a call matches its own steps in the plan."""
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    seq = fns[-1]
    funcs = {f.name: f for f in fns[:-1]}
    if funcs:
        seq.body = _Inliner(funcs, seq.args.args[0].arg if seq.args.args else "bp").block(seq.body)
    return seq
