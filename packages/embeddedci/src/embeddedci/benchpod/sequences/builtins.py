"""The built-in table: which language call makes which pod request.

``builtins.json`` is generated in benchpod-firmware from one table (``seq/builtins.toml``) shared
by the pod's compiler, the WASM engine, the SDK, the MCP server and the docs
(``scripts/sync-seq-builtins.sh`` copies it here). The SDK uses it for one thing: the recorder
(``with bp.sequence()``) turns each request an SDK method sends back into the call that makes it,
so ``seq.source`` shows the language text.

One entry::

    {"name": "gpio.pulse", "verb": "la_step",
     "args": [{"name": "pin", "kind": "pin"}, {"name": "width", "kind": "seconds"},
              {"name": "count", "kind": "int", "default": 1}],
     "request": {"la": "$pin", "steps": "$count", "delay_us": "$width|us"},
     "class": "F", "returns": "none", "sdk": "BenchPod.gpio(pin).pulse"}

A request value ``"$name"`` is an argument; ``"$name|us"`` is a number of seconds sent as whole
microseconds (``us``, ``ms``); anything else is a constant the request must carry. An argument
with ``"scale"`` is sent as ``round(value * scale)`` (volts as millivolts: 1000). A bytes argument
is a list of numbers, or base64url text with ``"enc": "b64url"``. An argument without a
``default`` is required unless ``"optional"`` is set (then it is left out of the request when the
call omits it). ``returns`` is ``none``, ``value`` (a number read from the reply's ``value_key``)
or ``reply``.

A request maps back to the entry whose constants it carries and whose arguments it binds. An entry
whose required argument is in no request member (``gpio.read``: the pin only picks the reply bit)
cannot be recovered from a request, so the recorder does not offer it.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, List, Mapping, Optional, Tuple

#: Unit suffix of ``"$arg|unit"``: how many wire units one base unit (seconds) is.
_UNITS = {"us": 1e6, "ms": 1e3}


@dataclass(frozen=True)
class Builtin:
    name: str
    verb: str
    args: Tuple[Dict[str, Any], ...]
    request: Dict[str, Any]
    cls: str = "F"
    returns: str = "none"
    sdk: str = ""
    #: ``returns == "value"``: the reply key the number is read from, its scale, and (for a bit
    #: mask) the argument that names the bit.
    value_key: str = ""
    value_scale: float = 1.0
    value_bit: str = ""

    @property
    def arg_names(self) -> List[str]:
        return [a["name"] for a in self.args]


@dataclass
class Table:
    builtins: List[Builtin] = field(default_factory=list)
    table_hash: str = ""
    #: SDK methods that have no sequence call, with the reason: ``{"name": ..., "reason": ...}``.
    not_available: List[Dict[str, str]] = field(default_factory=list)

    def get(self, name: str) -> Optional[Builtin]:
        return next((b for b in self.builtins if b.name == name), None)


@lru_cache(maxsize=1)
def table() -> Table:
    """The bundled table (``scripts/sync-seq-builtins.sh`` copies the firmware's)."""
    text = resources.files(__package__).joinpath("builtins.json").read_text("utf-8")
    return parse_table(json.loads(text))


def parse_table(doc: Mapping[str, Any]) -> Table:
    out = []
    for e in doc.get("builtins") or []:
        out.append(Builtin(name=e["name"], verb=e["verb"], args=tuple(dict(a) for a in e.get("args") or []),
                           request=dict(e.get("request") or {}), cls=e.get("class", "F"),
                           returns=e.get("returns", "none"), sdk=e.get("sdk", ""),
                           value_key=str(e.get("value_key", "")),
                           value_scale=float(e.get("value_scale", 1.0)), value_bit=str(e.get("value_bit", ""))))
    na = [{"name": str(x.get("name", "")), "reason": str(x.get("reason", ""))}
          for x in doc.get("not_available") or [] if isinstance(x, Mapping)]
    return Table(builtins=out, table_hash=str(doc.get("table_hash", "")), not_available=na)


def _split(template: Any) -> Optional[Tuple[str, str]]:
    """``("name", "unit")`` for an argument reference (unit ``""`` for none), None for a constant."""
    if isinstance(template, str) and template.startswith("$"):
        name, _, unit = template[1:].partition("|")
        return name, unit
    return None


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _from_wire(value: Any, arg: Mapping[str, Any], unit: str) -> Tuple[bool, Any]:
    """The argument value (base units) a request member carries: ``(ok, value)``."""
    kind = arg.get("kind")
    if kind == "int":
        if _is_num(value) and float(value) == int(value):
            value = int(value)
        else:
            return False, None
    elif kind in ("number", "seconds"):
        if not _is_num(value):
            return False, None
    elif kind == "bool":
        if not (isinstance(value, bool) or (arg.get("bool01") and value in (0, 1))):
            return False, None
    elif kind == "string":
        if not isinstance(value, str) or (arg.get("values") and value not in arg["values"]):
            return False, None
    elif kind == "pin":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return False, None
    if kind == "bytes":
        if isinstance(value, str):
            try:
                raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            except ValueError:
                return False, None
            return True, list(raw)
        if isinstance(value, list) and all(isinstance(x, int) and not isinstance(x, bool) for x in value):
            return True, list(value)
        return False, None
    if unit:
        return (True, value / _UNITS[unit]) if _is_num(value) else (False, None)
    scale = arg.get("scale")
    if scale:
        return (True, value / float(scale)) if _is_num(value) else (False, None)
    if kind == "bool" and not isinstance(value, bool):
        return True, bool(value)
    return True, value


@dataclass
class Match:
    builtin: Builtin
    #: Argument name -> value in base units, for the arguments the request carried.
    args: Dict[str, Any]


def match(req: Mapping[str, Any], tbl: Optional[Table] = None) -> Optional[Match]:
    """The built-in whose request is ``req``, or None. The entry with the most constants matched
    wins (``gpio.high`` over ``gpio.set``); a tie goes to the entry listed first."""
    t = tbl or table()
    best: Optional[Tuple[int, Match]] = None
    for b in t.builtins:
        if b.verb != req.get("cmd"):
            continue
        m = _try(b, req)
        if m is None:
            continue
        score = sum(1 for v in b.request.values() if _split(v) is None)
        if best is None or score > best[0]:
            best = (score, m)
    return best[1] if best else None


def _try(b: Builtin, req: Mapping[str, Any]) -> Optional[Match]:
    given = {k: v for k, v in req.items() if k != "cmd" and v is not None}
    if not set(given) <= set(b.request):
        return None
    by_name = {a["name"]: a for a in b.args}
    bound: Dict[str, Any] = {}
    for key, tmpl in b.request.items():
        ref = _split(tmpl)
        if ref is None:
            if key not in given or given[key] != tmpl or type(given[key]) is not type(tmpl):
                return None
            continue
        if key not in given:
            continue
        name, unit = ref
        ok, v = _from_wire(given[key], by_name.get(name, {}), unit)
        if not ok:
            return None
        bound[name] = v
    for a in b.args:
        if a["name"] not in bound and not (a.get("optional") or "default" in a):
            return None
    return Match(b, bound)


# -- rendering a match as language text ------------------------------------------------------

def _seconds(v: float) -> str:
    """Seconds as ``2 * ms`` when that is exact, else the plain number."""
    for scale, unit in ((1.0, "s"), (1e-3, "ms"), (1e-6, "us")):
        n = v / scale
        if round(n) != 0 and abs(n - round(n)) < 1e-9:
            return f"{int(round(n))} * {unit}"
    return repr(float(v))


def _bytes_literal(values: List[int]) -> str:
    return 'b"' + "".join(f"\\x{b:02x}" for b in values) + '"'


def render_value(value: Any, kind: str) -> str:
    """One argument as source text."""
    if kind == "seconds" and _is_num(value):
        return _seconds(float(value))
    if kind == "bytes" and isinstance(value, list) and all(isinstance(x, int) and 0 <= x < 256 for x in value):
        return _bytes_literal(value)
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float) and value == int(value) and abs(value) < 1e15:
        return repr(int(value)) if kind in ("int", "pin") else repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(render_value(v, "") for v in value) + "]"
    return repr(value)


def render(m: Match) -> str:
    """The call text for ``m``: ``bp.gpio(3).pulse(1 * ms)``, ``bp.can.write(291, b"\\x01")``.

    ``gpio`` calls are a handle on a pin (``bp.gpio(pin).method(...)``); every other call takes its
    arguments directly. A required argument is positional; an optional one, or one with a default,
    is left out when it equals its default; it is written positionally until one is left out (or for
    a flag), then as ``name=value``: ``bp.can.write(291, b"\\x01", ext=True)``."""
    b = m.builtin
    args = list(b.args)
    handle = b.name.startswith("gpio.") and bool(args) and args[0].get("kind") == "pin"
    rest = args[1:] if handle else args
    parts: List[str] = []
    seen_kw = False
    for a in rest:
        name = a["name"]
        if name not in m.args or m.args[name] is None:
            seen_kw = True
            continue
        v = m.args[name]
        if "default" in a and v == a["default"]:
            seen_kw = True
            continue
        text = render_value(v, a.get("kind", ""))
        required = not (a.get("optional") or "default" in a)
        if (required or a.get("kind") != "bool") and not seen_kw:
            parts.append(text)
        else:
            seen_kw = True
            parts.append(f"{name}={text}")
    if handle:
        ns, _, method = b.name.partition(".")
        pin = render_value(m.args.get(args[0]["name"]), "pin")
        return f"bp.{ns}({pin}).{method}({', '.join(parts)})"
    return f"bp.{b.name}({', '.join(parts)})"
