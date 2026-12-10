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
                    _task(call, span, edits)
        elif isinstance(node, ast.Assert):
            _assert(node, source, span, edits)
    for a, b, text in sorted(edits, reverse=True):
        source = source[:a] + text + source[b:]
    return source


def _task(call: ast.Call, span, edits: List[Tuple[int, int, str]]) -> None:
    """Tasks wait for the body by default; the compiler's ``join=`` is the other way round."""
    for kw in call.keywords:
        if kw.arg == "join":
            raise SequenceWordError("task() has no join= keyword: a task waits for the body's end by default",
                             kw.value.lineno, kw.col_offset + 1 if hasattr(kw, "col_offset") else 1,
                             fix="write cancel_at_end=True to stop the task when the body ends")
        if kw.arg == "cancel_at_end":
            v = kw.value
            if not (isinstance(v, ast.Constant) and isinstance(v.value, bool)):
                raise SequenceWordError("cancel_at_end= must be True or False", v.lineno, v.col_offset + 1)
            a = span(kw.value)[0] - len("cancel_at_end=")
            b = span(kw.value)[1]
            new = "join=" + ("False" if v.value else "True")
            edits.append((a, b, new))
            return
    end = span(call)[1] - 1                                                  # the closing parenthesis
    edits.append((end, end, ("" if not call.args and not call.keywords else ", ") + "join=True"))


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
