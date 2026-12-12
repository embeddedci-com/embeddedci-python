"""``fn.simulate(...)`` on the pod's own executor.

The sequence engine (``sequence_engine.wasm``, built from the firmware) exports ``seq_simulate``: it compiles the program,
prepares it with the run request's options and runs it with the same executor the pod runs (``seq_run.c``), on a
virtual clock, against a scripted world instead of the hardware. This module turns ``fn.simulate``'s ``inputs`` and
``replies`` into that world (one line per input, see the firmware's ``wasm/seq_sim.c``) and the call's options into the
run request, and turns the engine's answers into the SDK's exceptions.

The engine models: the clock (a counter read advances it a fraction of a microsecond, the wake timer jumps to its time,
an idle takes 1 ms, each command costs what the engine's table says), the FPGA's apply pulse and edge latch (so hard
steps and waits keep the executor's own arithmetic), the soft UART and the CAN ring, the pins the program drives (a read
of one gives its level), the ADC sources and the data of the commands that reply. It does not model refusals by a
command's handler, the capture, the ``trigger_out`` and ``mark_steps`` pins, the link and sensors: a program that needs
one of those is run by the SDK's own model (:mod:`.simulate`) instead.
"""

from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional

from .simulate import Inputs, SequenceSimulationError

_log = logging.getLogger(__name__)

#: Run options that act on the pod's hardware or its link and have nothing to run against in a simulation.
_NOT_SIMULATED = frozenset({"trigger_out", "mark_steps", "capture", "link_timeout_ms"})
DEFAULT_TIMEOUT_S = 60.0


def _num(v: float) -> str:
    """A number as the engine's parser reads it (plain decimals, no exponent)."""
    if v != v or v in (float("inf"), float("-inf")):
        raise SequenceSimulationError(f"an input value or time must be a finite number, not {v!r}")
    text = format(Decimal(repr(float(v))), "f")          # the shortest text that reads back as the same double
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def world_text(inputs: Inputs, replies: Mapping[str, Any]) -> str:
    """The scripted world as the engine reads it: ``P <la> t:v ...`` (a pin), ``A <name> t:v ...`` (an ADC source),
    ``U``/``u <t> <hex>`` (UART), ``C``/``c <t> <id> <ext> <hex>`` (CAN) and ``R <builtin> <json>`` (the data of one
    call of a command that replies). Times are seconds from t0."""
    lines: List[str] = []
    for key, (ts, vs) in inputs._series.items():
        points = " ".join(f"{_num(t)}:{_num(v)}" for t, v in zip(ts, vs))
        if key[0] == "la":
            lines.append(f"P {key[1]} {points}")
        else:
            if not key[1] or any(c in key[1] for c in " \t\r\n"):
                raise SequenceSimulationError(f"inputs: {key[1]!r} is not a pin or a source name")
            lines.append(f"A {key[1]} {points}")
    if inputs.uart is not None:
        lines.append("U")
        lines += [f"u {_num(t)} {data.hex() or '-'}" for t, data in inputs.uart]
    if inputs.can is not None:
        lines.append("C")
        lines += [f"c {_num(t)} {cid} {1 if ext else 0} {data.hex() or '-'}" for t, cid, data, ext in inputs.can]
    for builtin, reply in replies.items():
        for item in (reply if isinstance(reply, list) else [reply]):
            lines.append(f"R {builtin} {json.dumps(item, separators=(',', ':'), default=str)}")
    return "\n".join(lines) + ("\n" if lines else "")


def run_request(arguments: Mapping[str, Any], wiring: Mapping[str, str], options: Mapping[str, Any],
                timeout: Optional[float], source: str) -> Dict[str, Any]:
    """The run request the engine prepares: the arguments, the part of the wiring the program uses, the timeout and the
    run options that make sense without a pod."""
    from .wire import wiring_used

    opts = {k: v for k, v in options.items() if k not in _NOT_SIMULATED}
    req: Dict[str, Any] = {"args": dict(arguments),
                           "wiring": wiring_used(dict(wiring), source, json.dumps(dict(arguments), default=str),
                                                 json.dumps(opts, default=str)),
                           "timeout_s": float(timeout) if timeout else DEFAULT_TIMEOUT_S}
    req.update(opts)
    return req


def refuse_fault_sets(source: str, offset: int) -> None:
    """Refuse ``with fault_set(...)`` by name, as the model does: the simulated pod has no CAN fault rules."""
    import ast
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                ce = item.context_expr
                if isinstance(ce, ast.Call) and getattr(ce.func, "id", getattr(ce.func, "attr", "")) == "fault_set":
                    raise SequenceSimulationError(
                        f"line {node.lineno + offset}: with fault_set() is not something the simulation can run "
                        f"(fault sets are not modeled: simulate the program without them)")


def _tidy(result: Dict[str, Any]) -> Dict[str, Any]:
    """The executor's result as the SDK's ``simulate`` returns it: a failed ``check`` is reported once, as the ``expect``
    fault the SDK makes from the result's check list (the pod also writes a ``check`` fault of its own for it)."""
    failed = [f for f in result.get("faults") or []
              if isinstance(f, dict) and f.get("cat") == "check" and str(f.get("message", "")).startswith("check failed")]
    if failed:
        result["faults"] = [f for f in result["faults"] if not any(f is g for g in failed)]
    return result


def _pin_name(la: str, wiring: Mapping[str, str], source: str) -> str:
    """The name the program uses for an LA channel: a wiring name that is in its source, else the channel."""
    for name, value in wiring.items():
        if str(value).upper() == la.upper() and re.search(rf"\b{re.escape(name)}\b", source):
            return name
    return la


def _missing(doc: Mapping[str, Any], wiring: Mapping[str, str], source: str) -> SequenceSimulationError:
    what, name, line = doc.get("what"), str(doc.get("name") or ""), int(doc.get("line") or 0)
    where = f"line {line}: " if line else ""
    if what == "pin":
        return SequenceSimulationError(
            f"{where}the program reads the pin {name} but inputs has no entry for it: add inputs={{{name!r}: ...}} "
            f"(a number, or a list of (time, value) points)")
    if what == "source":
        return SequenceSimulationError(
            f"{where}the program reads the source {name} but inputs has no entry for it: add inputs={{{name!r}: ...}} "
            f"(a number, or a list of (time, value) points)")
    if what == "edge_pin":
        pin = _pin_name(name, wiring, source)
        return SequenceSimulationError(
            f"{where}the program waits for an edge on {pin!r} but inputs has no entry for it: add "
            f"inputs={{{pin!r}: [(time, level), ...]}} (a number for a pin that never changes)")
    if what == "uart":
        return SequenceSimulationError(
            f"{where}the program waits for UART bytes but inputs has no 'uart' entry: add "
            f"inputs={{'uart': [(time, b'...'), ...]}} (an empty list when nothing comes)")
    return SequenceSimulationError(
        f"{where}the program waits for a CAN frame but inputs has no 'can' entry: add "
        f"inputs={{'can': [(time, id, data), ...]}} (an empty list when nothing comes)")


def run(engine: Any, source: str, arguments: Mapping[str, Any], *, wiring: Mapping[str, str],
        inputs: Optional[Mapping[Any, Any]], replies: Optional[Mapping[str, Any]], options: Mapping[str, Any],
        timeout: Optional[float], line_offset: int) -> Optional[Dict[str, Any]]:
    """Run the program on the engine's executor and return the result document of the run, or None when the engine
    cannot run it (no ``seq_simulate`` in an older WASM file, or the executor's prepare needs something the simulated
    pod does not have: the caller then uses the SDK's model). Raises :class:`SequenceSimulationError` for an input
    the program needs and ``inputs`` lacks."""
    if not engine.can_simulate:
        return None
    world = world_text(Inputs(inputs, wiring), {str(k): v for k, v in (replies or {}).items()})
    req = run_request(arguments, wiring, options, timeout, source)
    doc = engine.simulate(source, req, world, line_offset)
    if doc.get("ok") is True and isinstance(doc.get("result"), dict):
        return _tidy(dict(doc["result"]))
    code = str(doc.get("code") or "")
    if code == "sim_missing_input":
        raise _missing(doc, wiring, source)
    if code == "sim_too_long":
        raise SequenceSimulationError("the simulated run never ended: a loop with no sleep or wait in it keeps the "
                                      "program running, give it one (or a deadline)")
    if code == "sim_bad_input":
        raise SequenceSimulationError(f"inputs: {doc.get('message') or 'the inputs cannot be simulated'}")
    _log.debug("simulate: the engine's executor refused (%s: %s); using the SDK's model", code, doc.get("message"))
    return None
