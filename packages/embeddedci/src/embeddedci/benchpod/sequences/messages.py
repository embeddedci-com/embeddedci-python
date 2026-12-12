"""Messages in the test's words: the user's pin names, natural time units, no executor bookkeeping.

The pod and the sequence engine write ``LA4`` and ``10000 us``; the test wrote ``READY`` and ``10 * ms``.
:func:`polish` rewrites a message from the pod where the SDK shows it.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, Mapping, Optional, Tuple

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


_BAD_ARG = re.compile(r"has no argument `(?P<arg>\w+)`")
_ARG_LIST = re.compile(r"^its arguments: (?P<args>[\w, ]+)$")


def keyword_hint(message: str, fix: str) -> str:
    """The fix for ``bp.gpio.pulse has no argument `widht_us` ``. The pod's compiler (firmware 4.1.0 or later) says
    ``did you mean `width`?`` for a name a few edits away, else lists the command's arguments
    (``its arguments: pin, width, count``); for the list, this adds the closest one by :func:`difflib.get_close_matches`
    (``did you mean `width`? its arguments: ...``). Any other fix comes back as it is."""
    m, args = _BAD_ARG.search(message), _ARG_LIST.match(fix.strip())
    if not m or not args:
        return fix
    import difflib

    names = [a.strip() for a in args.group("args").split(",") if a.strip() and a.strip() != m.group("arg")]
    close = difflib.get_close_matches(m.group("arg"), names, n=1, cutoff=0.6)
    return f"did you mean `{close[0]}`? {fix.strip()}" if close else fix


_LINES = re.compile(r"\b(lines?) (\d+)(?: and (\d+))?\b")


def file_lines(text: str, line_of: Callable[[int], int]) -> str:
    """``lines 3 and 5`` / ``line 3`` in a message, each number through ``line_of`` (the pod's line to the user's)."""
    def one(m: "re.Match[str]") -> str:
        out = f"{m.group(1)} {line_of(int(m.group(2)))}"
        return out + (f" and {line_of(int(m.group(3)))}" if m.group(3) else "")

    return _LINES.sub(one, text)


def schedule_message(values: Mapping[str, object], wiring_names: Optional[Mapping[str, str]] = None,
                     line_of: Optional[Callable[[int], int]] = None) -> Tuple[str, str]:
    """The message and fix for a schedule conflict (``BP0110``), in the test's words. The pod's text for pin writes on
    the FPGA link names the lines and the time to leave (firmware 4.1.0 or later): it is kept, with its fix. The texts
    that still lead with step numbers (the step train, trigger_out, a long masked window) get a sentence in front."""
    resource = str(values.get("resource") or "")
    detail = str(values.get("detail") or "")
    pod_fix = str(values.get("fix") or "")
    if detail and not detail.startswith("step "):
        text = polish(file_lines(detail, line_of) if line_of else detail, wiring_names)
        return text, (polish(pod_fix) if pod_fix else
                      "leave more time between the two steps, or pass allow_overlap=True to run them anyway")
    return (f"two steps on {resource or 'the same resource'} come too close: {polish(detail, wiring_names)}",
            "leave more time between the two steps, or pass allow_overlap=True to run them anyway")


def level_fix(required: str) -> str:
    """The fix for a step that cannot keep the level a run requires (``BP0111``), when the pod gave none."""
    if required == "hard":
        return ("use a command that can run hard (see 'Timing levels' in the docs), or require=\"bounded\", "
                "or drop require")
    return "use a command that runs bounded (see 'Timing levels' in the docs), or drop require"
