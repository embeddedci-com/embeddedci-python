"""Messages in the test's words: the user's pin names, natural time units, no executor bookkeeping.

The pod and the sequence engine write ``LA4`` and ``10000 us``; the test wrote ``READY`` and ``10 * ms``.
:func:`polish` rewrites a message from the pod where the SDK shows it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional, Tuple

from .result import format_time

__all__ = ["keyword_hint", "polish", "pin_names", "schedule_message", "level_fix", "times", "pins"]

_TIME = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?) ?(us|ms)\b(?! ?\*)")
_PIN = re.compile(r"\bLA(\d+)\b(?! \()")
#: Wiring entries that are not a pin the test names.
_ROLES = frozenset({"uart_rx", "uart_tx", "uart_baud", "supply"})


def pin_names(wiring_names: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """``{"LA4": "READY"}`` from the wiring names of a run (``{"READY": "LA4", ...}``)."""
    out: Dict[str, str] = {}
    for name, pin in (wiring_names or {}).items():
        if name not in _ROLES and isinstance(pin, str) and re.fullmatch(r"LA\d+", pin):
            out.setdefault(pin, name)
    return out


def times(text: str) -> str:
    """``10000 us`` becomes ``10 ms``, ``5000.000 ms`` becomes ``5 s``."""
    def one(m: "re.Match[str]") -> str:
        value = float(m.group(1)) * (1e-6 if m.group(2) == "us" else 1e-3)
        return format_time(value)

    return _TIME.sub(one, text)


def pins(text: str, names: Mapping[str, str]) -> str:
    """``LA4`` becomes ``READY (LA4)`` for a pin the wiring names."""
    return _PIN.sub(lambda m: f"{names[m.group(0)]} ({m.group(0)})" if m.group(0) in names else m.group(0), text)


def polish(text: str, wiring_names: Optional[Mapping[str, str]] = None) -> str:
    """A pod message in the test's words."""
    text = times(text)
    text = pins(text, pin_names(wiring_names))
    return (text.replace("pre_us", "pre").replace("post_us", "post").replace("with setup()", "with prepare()")
            .replace("in setup()", "in prepare()").replace("setup()", "prepare()")
            .replace("see the sequence commands list for its arguments",
                      "the arguments are in the command table of docs/sequences-reference.md")
            .replace("`rail`", "`supply`").replace("rail must be", "supply must be"))


#: Keyword names the commands take, tried against the compiler when a keyword is misspelled. The compiler
#: knows the real list; this is the vocabulary of the SDK's own calls.
_KEYWORDS = ("width", "count", "level", "mode", "supply", "rail", "delay", "timeout", "every", "range", "source",
             "pin", "pull", "id", "data", "address", "register", "value", "baud", "edge", "fault", "name",
             "confirm", "on_fail", "extended", "dlc", "frequency", "freq", "duty", "period", "invert", "efuse",
             "voltage", "current", "mv", "ma", "ms", "us", "gap", "length", "pattern", "bytes", "cs", "speed")
_BAD_ARG = re.compile(r"^(?P<call>[\w.]+) has no argument `(?P<arg>\w+)`")


def keyword_hint(message: str, source: str, line: int, col: int, compile_fn: Any) -> Tuple[str, str]:
    """For ``bp.gpio.pulse has no argument `widht` ``: ``("", fix)`` with the spelling the compiler accepts
    (``did you mean `width`?``) and the other arguments it takes, found by trying names from the SDK's
    vocabulary on the compiler. ``compile_fn(source)`` returns the compiler's answer. ``("", "")`` when
    nothing is known."""
    m = _BAD_ARG.match(message)
    lines = source.split("\n")
    if not m or not 1 <= line <= len(lines) or col < 1:
        return "", ""
    bad = m.group("arg")
    text = lines[line - 1]
    if text[col - 1: col - 1 + len(bad)] != bad:
        return "", ""

    def accepted(name: str) -> bool:
        lines[line - 1] = text[: col - 1] + name + text[col - 1 + len(bad):]
        try:
            doc = compile_fn("\n".join(lines))
        except Exception:
            return False
        lines[line - 1] = text
        if doc.get("ok"):
            return True
        return not (doc.get("line") == line and "has no argument" in str(doc.get("message") or ""))

    import difflib
    valid = [k for k in _KEYWORDS if k != bad and accepted(k)]
    close = [k for k in difflib.get_close_matches(bad, valid, n=1, cutoff=0.6)]
    parts = []
    if close:
        parts.append(f"did you mean `{close[0]}`?")
    if valid:
        parts.append(f"{m.group('call')} takes: " + ", ".join(valid[:8]))
    return "", " ".join(parts)


_RESOURCES = {"fpga": "pin writes on the FPGA link", "stepper": "the step train", "power_i2c": "the power controller",
              "can1": "the CAN controller", "adc": "the ADC", "bus": "the bus"}
_GAP = re.compile(r"step (\d+) comes ([\d.]+) us after step (\d+); the masked writes need ([\d.]+) us")


def schedule_message(values: Mapping[str, Any], wiring_names: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    """The message and fix for a schedule conflict (``BP0110``): what is too close to what, in the test's words."""
    resource = str(values.get("resource") or "")
    what = _RESOURCES.get(resource, f"steps on {resource}" if resource else "two steps")
    detail = str(values.get("detail") or "")
    m = _GAP.search(detail)
    if m:
        gap, need = format_time(float(m.group(2)) * 1e-6), format_time(float(m.group(4)) * 1e-6)
        return (f"two {what} come {gap} apart, and they need {need} between them",
                f"sleep at least {need} between them, or pass allow_overlap=True to run them anyway")
    return (f"two steps on {resource or 'the same resource'} come too close: {polish(detail, wiring_names)}",
            "leave more time between the two steps, or pass allow_overlap=True to run them anyway")


def level_fix(required: str) -> str:
    """The fix for a step that cannot keep the level a run requires (``BP0111``)."""
    if required == "hard":
        return ("use a command that can run hard (see 'Timing levels' in the docs), or require=\"bounded\", "
                "or drop require")
    return "use a command that runs bounded (see 'Timing levels' in the docs), or drop require"
