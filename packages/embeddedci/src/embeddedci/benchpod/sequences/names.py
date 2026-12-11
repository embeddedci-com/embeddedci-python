"""The words of the sequence language the SDK offers on top of what the pod's compiler reads.

The compiler in the pod (and the engine built from it) knows ``with setup():``, ``task(join=)`` and
``check()``. The SDK's words are plainer: ``with prepare():``, tasks that wait by default
(``cancel_at_end=True`` to stop one at the end of the body) and ``assert``. :func:`translate` rewrites
the source text before it is sent, without moving a line, so errors still point at the user's line (only
columns after the word on the same line move).
"""

from __future__ import annotations

import ast
import json
from typing import List, Optional, Tuple

__all__ = ["translate", "SequenceWordError", "pod_words"]


class SequenceWordError(ValueError):
    """A sequence word used the wrong way; ``line`` and ``col`` (1-based) say where, ``fix`` how to write it."""

    def __init__(self, message: str, line: int, col: int, fix: str = "") -> None:
        super().__init__(message)
        self.message, self.line, self.col, self.fix = message, line, col, fix


def _starts(text: str) -> List[int]:
    out = [0]
    for i, ch in enumerate(text):
        if ch == "\n":
            out.append(i + 1)
    return out


def translate(source: str) -> str:
    """The text the pod's compiler reads for ``source``. A source Python cannot parse comes back unchanged
    (the pod reports the syntax error)."""
    for step in (_words, _reads, _keywords, _augmented, _chained):
        try:
            ast.parse(source)
        except SyntaxError:
            return source
        source = step(source)
    return source


class _Text:
    """Source text with positions in the AST's terms, and the edits to make to it."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.starts = _starts(source)
        self.lines = source.split("\n")
        self.edits: List[Tuple[int, int, str]] = []

    def off(self, lineno: int, col: int) -> int:
        return self.starts[lineno - 1] + len(self.lines[lineno - 1].encode("utf-8")[:col].decode("utf-8", "ignore"))

    def span(self, node: ast.AST) -> Tuple[int, int]:
        return (self.off(node.lineno, node.col_offset),                    # type: ignore[attr-defined]
                self.off(node.end_lineno, node.end_col_offset))            # type: ignore[attr-defined]

    def text(self, node: ast.AST) -> str:
        a, b = self.span(node)
        return self.source[a:b]

    def done(self) -> str:
        source = self.source
        for a, b, text in sorted(self.edits, reverse=True):
            source = source[:a] + text + source[b:]
        return source


def _reads(source: str) -> str:
    """``v.voltage`` and ``v.value`` of an ADC read are the number itself inside a sequence (the SDK's
    ``adc_read`` returns an object with ``.voltage``; in a sequence the read is the number)."""
    t = _Text(source)
    tree = ast.parse(source)
    reads = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_read(node.value):
            reads.update(x.id for x in node.targets if isinstance(x, ast.Name))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in ("voltage", "value"):
            v = node.value
            if (isinstance(v, ast.Name) and v.id in reads) or _is_read(v):
                a, b = t.span(node)
                inner = t.text(v)
                t.edits.append((a, b, inner))
    return _drop_nested(t)


def _is_read(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "adc_read"


def _drop_nested(t: "_Text") -> str:
    """Apply the outermost edits only (an edit inside another is redone by the next pass over the new text)."""
    edits = sorted(t.edits)
    keep: List[Tuple[int, int, str]] = []
    for e in edits:
        if keep and e[0] < keep[-1][1]:
            continue
        keep.append(e)
    t.edits = keep
    return t.done()


def _keywords(source: str) -> str:
    """The SDK's ``power_on(supply=...)`` is the compiler's ``rail=``."""
    t = _Text(source)
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("power_on", "power_off")):
            for kw in node.keywords:
                if kw.arg == "supply":
                    a = t.off(kw.value.lineno, kw.value.col_offset) - 1
                    while source[a] in " \t\n":
                        a -= 1
                    # a is now at the '='; the keyword name ends just before it
                    end = a
                    t.edits.append((end - len("supply"), end, "rail"))
    return t.done()


_ARITH = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}


def _augmented(source: str) -> str:
    """``n += 1`` is ``n = n + 1`` (the pod's language has plain assignments only)."""
    t = _Text(source)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and type(node.op) in _ARITH:
            a, b = t.span(node)
            name = node.target.id
            value = t.text(node.value)
            if not isinstance(node.value, (ast.Constant, ast.Name)):
                value = f"({value})"
            t.edits.append((a, b, f"{name} = {name} {_ARITH[type(node.op)]} {value}"))
    return _drop_nested(t)


_CMP = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}


def _chained(source: str) -> str:
    """``3.2 < v < 3.4`` is ``(3.2 < v and v < 3.4)``: each operand in the middle is read twice, so it must be
    a name, a number or an attribute, not a call."""
    t = _Text(source)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Compare) and len(node.ops) > 1:
            if not all(type(op) in _CMP for op in node.ops):
                continue
            operands = [node.left] + list(node.comparators)
            for mid in operands[1:-1]:
                if not isinstance(mid, (ast.Name, ast.Constant, ast.Attribute, ast.UnaryOp)):
                    raise SequenceWordError(
                        "a chained comparison needs a name or a number in the middle", mid.lineno,
                        mid.col_offset + 1, fix="assign the value to a variable first, then compare it")
            parts = [f"{t.text(operands[i])} {_CMP[type(op)]} {t.text(operands[i + 1])}"
                     for i, op in enumerate(node.ops)]
            a, b = t.span(node)
            t.edits.append((a, b, "(" + " and ".join(parts) + ")"))
    return _drop_nested(t)


def _words(source: str) -> str:
    """``prepare()``, waiting tasks and ``assert`` (see the module text)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    starts = _starts(source)
    lines = source.split("\n")

    def off(lineno: int, col: int) -> int:
        return starts[lineno - 1] + len(lines[lineno - 1].encode("utf-8")[:col].decode("utf-8", "ignore"))

    edits: List[Tuple[int, int, str]] = []          # (start, end, replacement)

    def span(node: ast.AST) -> Tuple[int, int]:
        return (off(node.lineno, node.col_offset),                         # type: ignore[attr-defined]
                off(node.end_lineno, node.end_col_offset))                 # type: ignore[attr-defined]

    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                call = item.context_expr
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
                    continue
                if call.func.id == "prepare":
                    a, b = span(call.func)
                    edits.append((a, b, "setup"))
                elif call.func.id == "task":
                    _task(call, span, edits, source)
        elif isinstance(node, ast.Assert):
            _assert(node, source, span, edits)
    for a, b, text in sorted(edits, reverse=True):
        source = source[:a] + text + source[b:]
    return source


def _task(call: ast.Call, span, edits: List[Tuple[int, int, str]], source: str) -> None:
    """Tasks wait for the body by default (``join=True`` on the pod); ``cancel_at_end=True`` is ``join=False``.
    ``join=`` itself is the pod compiler's keyword and is passed on as written."""
    for kw in call.keywords:
        if kw.arg == "join":
            v = kw.value
            if not (isinstance(v, ast.Constant) and isinstance(v.value, bool)):
                raise SequenceWordError("join= must be True or False", v.lineno, v.col_offset + 1)
            return
        if kw.arg == "cancel_at_end":
            v = kw.value
            if not (isinstance(v, ast.Constant) and isinstance(v.value, bool)):
                raise SequenceWordError("cancel_at_end= must be True or False", v.lineno, v.col_offset + 1)
            a, b = span(kw)                                   # the whole keyword, whatever its spacing
            edits.append((a, b, "join=" + ("False" if v.value else "True")))
            return
    end = span(call)[1] - 1                                                  # the closing parenthesis
    before = source[:end].rstrip()
    if not call.args and not call.keywords:
        prefix = ""
    elif before.endswith(","):
        prefix = " "                                                         # a trailing comma is there already
    else:
        prefix = ", "
    edits.append((end, end, prefix + "join=True"))


def _assert(node: ast.Assert, source: str, span, edits: List[Tuple[int, int, str]]) -> None:
    """``assert cond, "message"`` is ``check(cond, "message")``; without a message the condition's own text
    is the message, so a failure says which condition failed."""
    a, b = span(node)
    cond = ast.get_source_segment(source, node.test) or "condition"
    if node.msg is not None:
        if not (isinstance(node.msg, ast.Constant) and isinstance(node.msg.value, str)):
            raise SequenceWordError("the message of an assert in a sequence must be a plain string", node.msg.lineno,
                             node.msg.col_offset + 1, fix='write assert cond, "what went wrong"')
        text = source[a:b]
        text = "check( " + text[len("assert "):] + ")" if text.startswith("assert ") else text
        edits.append((a, b, text))
        return
    text = source[a:b]
    text = "check( " + text[len("assert "):] + ", " + json.dumps(" ".join(cond.split())) + ")"
    edits.append((a, b, text))


def pod_words(text: str) -> str:
    """Pod messages in the SDK's words: ``with setup()`` is ``with prepare()``."""
    return text.replace("`with setup():`", "`with prepare():`").replace("with setup()", "with prepare()") \
        .replace("setup()", "prepare()")
