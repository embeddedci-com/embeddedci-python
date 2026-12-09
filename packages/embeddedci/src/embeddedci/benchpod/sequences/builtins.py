"""The built-in table: which language call makes which pod request.

``builtins.json`` is generated in benchpod-firmware from one table (``seq/builtins.toml``) shared
by the pod's compiler, the WASM engine, the SDK, the MCP server and the docs. The SDK uses it for
one thing: the recorder (``with bp.sequence()``) turns each request an SDK method sends back into
the call that makes it, so ``seq.source`` shows the language text.

One entry::

    {"name": "gpio.pulse", "verb": "la_step",
     "args": [{"name": "pin", "kind": "pin"}, {"name": "width", "kind": "seconds"},
              {"name": "count", "kind": "int", "default": 1}],
     "request": {"la": "$pin", "steps": "$count", "delay_us": "$width|us"},
     "class": "F", "returns": "none", "sdk": "BenchPod.gpio(pin).pulse"}

A request value ``"$name"`` is an argument; ``"$name|us"`` is the argument in seconds sent as whole
microseconds (units: ``us``, ``ms``, ``mv``, ``ua``); anything else is a constant the request must
carry. An argument is written positionally when it is required or has ``"pos": true`` (the SDK
method takes it positionally), else as ``name=value``. ``returns`` is ``none``, ``value`` or ``reply``. ``"reverse": false`` keeps an entry out of
the recorder (it has no request of its own).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, List, Mapping, Optional, Tuple

#: Unit suffix of ``"$arg|unit"``: how many wire units one base unit (seconds, volts, amps) is.
_UNITS = {"us": 1e6, "ms": 1e3, "mv": 1e3, "ua": 1e6}


@dataclass(frozen=True)
class Builtin:
    name: str
    verb: str
    args: Tuple[Dict[str, Any], ...]
    request: Dict[str, Any]
    cls: str = "F"
    returns: str = "none"
    sdk: str = ""
    reverse: bool = True

    @property
    def arg_names(self) -> List[str]:
        return [a["name"] for a in self.args]


@dataclass
class Table:
    builtins: List[Builtin] = field(default_factory=list)
    table_hash: str = ""
    placeholder: bool = False

    def get(self, name: str) -> Optional[Builtin]:
        return next((b for b in self.builtins if b.name == name), None)


@lru_cache(maxsize=1)
def table() -> Table:
    """The bundled table (``placeholder`` is True for the hand-written stand-in until the firmware's
    generated file is synced: ``scripts/sync-seq-builtins.sh``)."""
    text = resources.files(__package__).joinpath("builtins.json").read_text("utf-8")
    return parse_table(json.loads(text))


def parse_table(doc: Mapping[str, Any]) -> Table:
    out = []
    for e in doc.get("builtins") or []:
        out.append(Builtin(name=e["name"], verb=e["verb"], args=tuple(dict(a) for a in e.get("args") or []),
                           request=dict(e.get("request") or {}), cls=e.get("class", "F"),
                           returns=e.get("returns", "none"), sdk=e.get("sdk", ""),
                           reverse=e.get("reverse", True) is not False))
    return Table(builtins=out, table_hash=str(doc.get("table_hash", "")), placeholder=bool(doc.get("placeholder")))


def _split(template: Any) -> Optional[Tuple[str, str]]:
    """``("name", "unit")`` for an argument reference (unit ``""`` for none), None for a constant."""
    if isinstance(template, str) and template.startswith("$"):
        name, _, unit = template[1:].partition("|")
        return name, unit
    return None


def _inverse(value: Any, unit: str) -> Any:
    if not unit:
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value / _UNITS[unit]


@dataclass
class Match:
    builtin: Builtin
    #: Argument name -> value in base units, for the arguments the request carried.
    args: Dict[str, Any]


def match(req: Mapping[str, Any], tbl: Optional[Table] = None) -> Optional[Match]:
    """The built-in whose request is ``req``, or None. The entry with the most constants matched
    wins (``gpio.high`` over a plain ``gpio`` entry)."""
    t = tbl or table()
    best: Optional[Tuple[int, Match]] = None
    for b in t.builtins:
        if b.verb != req.get("cmd") or not b.reverse:
            continue
        m = _try(b, req)
        if m is None:
            continue
        score = sum(1 for v in b.request.values() if _split(v) is None)
        if best is None or score > best[0]:
            best = (score, m)
    return best[1] if best else None


def _try(b: Builtin, req: Mapping[str, Any]) -> Optional[Match]:
    keys = {k for k in req if k != "cmd"}
    if not keys <= set(b.request):
        return None
    bound: Dict[str, Any] = {}
    for key, tmpl in b.request.items():
        ref = _split(tmpl)
        if ref is None:
            if key not in req or req[key] != tmpl or type(req[key]) is not type(tmpl):
                return None
            continue
        if key not in req:
            continue
        name, unit = ref
        v = _inverse(req[key], unit)
        if v is None and unit:
            return None
        bound[name] = v
    for a in b.args:
        if a.get("wire") is False:
            continue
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
    if kind == "seconds" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return _seconds(float(value))
    if kind == "bytes" and isinstance(value, list) and all(isinstance(x, int) and 0 <= x < 256 for x in value):
        return _bytes_literal(value)
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(render_value(v, "") for v in value) + "]"
    return repr(value)


def render(m: Match) -> str:
    """The call text for ``m``: ``bp.gpio(3).pulse(1 * ms)``, ``bp.can.write(291, b"\\x01")``."""
    b = m.builtin
    args = [a for a in b.args if a.get("wire") is not False]
    first = args[0] if args else None
    handle = first is not None and first.get("kind") == "pin" and "." in b.name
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
        if (required or a.get("pos")) and not seen_kw:
            parts.append(text)
        else:
            seen_kw = True
            parts.append(f"{name}={text}")
    if handle:
        ns, _, method = b.name.partition(".")
        pin = render_value(m.args.get(first["name"]), "pin")
        return f"bp.{ns}({pin}).{method}({', '.join(parts)})"
    return f"bp.{b.name}({', '.join(parts)})"
