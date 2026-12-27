"""The ``sequence`` verb on the wire: every message the SDK sends or reads for a sequence.

This is the only module that knows the JSON of the verb (benchpod-firmware ``seq_cmd.c``). One verb,
five ops::

    compile  {offset, total, data_b64, line_offset, dry_run}   upload and compile the source (chunked)
    run      {args, wiring, timeout_s, async,                  run it: the first slice of the result, or
              trigger_out, mark_steps, require, allow_overlap}  {started, run_id} when async
    status   {run_id}                                          {program, running, done, step, status}
    result   {run_id, offset}                                  the result JSON in chunks {total, offset, data}
    abort    {run_id}                                          stop at the next step, run ``finally``

Timeline mode (:mod:`.timeline`, pod firmware 4.1.0 or later) adds four ops and one ``run``
option; :class:`TimelineWire` sends them::

    clock    {}                                                {now_us, run_id}: the pod's clock
    run      {..., async: true, timeline: {lead_us}}           {started, run_id, timeline: {epoch_us, now_us,
                                                                depth, batch_max}}: the body stays open
    tl_push  {run_id, items: [{n, t_ns, bi, req}]}             {acc, free, now_us, refused, state}
    tl_poll  {run_id, ack}                                     {now_us, done, out, faults, more, state}
    tl_close {run_id, drain}                                   {closing, done}: then ``finally``

Everything else in the package works with the Python objects this module returns, so a change in
the firmware's JSON stays inside this file.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

from ..errors import BenchPodError, FirmwareError, TransportError
from ..sensors.emulation import chunk_size

#: The verb.
VERB = "sequence"
#: The most source text the pod takes, in bytes.
MAX_SOURCE_BYTES = 16 * 1024
#: A sync run longer than this (seconds) is run async over the cloud ...
SYNC_LIMIT_CLOUD_S = 5.0
#: ... and on the LAN and USB.
SYNC_LIMIT_LOCAL_S = 2.0
#: The pod's own default body limit, seconds (``timeout_s`` up to 600).
DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 600.0

#: Status poll interval for async runs: first, and the most it grows to, seconds.
POLL_FIRST_S = 0.02
POLL_MAX_S = 0.5
#: Extra time an async run may take beyond its ``timeout_s`` before the SDK gives up, seconds.
POLL_GRACE_S = 15.0
#: After a lost link: how long the SDK keeps reconnecting to read the run's stored result, seconds, and the pause
#: between tries.
RECOVER_BUDGET_S = 10.0
RECOVER_PAUSE_S = 0.25
#: After an abort, how long to wait for the pod to finish (`finally` runs), seconds.
ABORT_WAIT_S = 3.0

#: Names of the pod's refusals (the error catalog's ``name``) the SDK acts on.
NO_PROGRAM = "seq_no_program"
RESULT_GONE = "seq_result_gone"
RUNNING = "seq_running"
#: The refusals that say the program itself is wrong (the pod's compiler and prepare step): each
#: carries the line, and most a message or detail, so they become a compile error at that line.
PROGRAM_ERRORS = frozenset({
    "seq_compile_error", "seq_unknown_builtin", "seq_not_supported_yet", "seq_bad_argument",
    "seq_step_not_timed", "seq_time_backwards", "seq_too_long", "seq_too_many_steps",
    "seq_schedule_conflict", "seq_level_not_met", "seq_resource_shared"})
#: The refusals of the schedule check and of ``require``, which the SDK raises as their own classes.
SCHEDULE_CONFLICT = "seq_schedule_conflict"
LEVEL_NOT_MET = "seq_level_not_met"
#: ``BP0114``: two cursors (the body and a task, or two tasks) use one resource while both run.
RESOURCE_SHARED = "seq_resource_shared"
#: ``BP0113``: a ``wait_for`` step or ``start_on`` cannot use the FPGA's edge latch (step -1 is ``start_on``).
WAIT_UNAVAILABLE = "seq_wait_unavailable"
#: The levels ``require`` takes (``"hard"``: every body step must run hard, pod firmware 4.1.0 or later).
REQUIRE_LEVELS = ("bounded", "hard")
#: How far from its plan a step of each level the pod knows lands, in seconds: a hard step within one FPGA clock
#: (84 ns), a bounded one within 2 us. ``require=<time>`` picks the loosest level whose bound fits the time.
LEVEL_BOUNDS = (("bounded", 2e-6), ("hard", 84e-9))


def require_level(value: Any) -> str:
    """The level a ``require`` value asks for. ``"hard"`` and ``"bounded"`` are themselves; a time in seconds
    (``require=1 * us``) is how far from its plan a step may land: it maps to the loosest level the pod knows
    whose bound is within it (``5 * us`` gives ``"bounded"``, ``1 * us`` gives ``"hard"``). Raises
    :class:`ValueError` when no level is that tight."""
    if isinstance(value, str):
        if value not in REQUIRE_LEVELS:
            raise ValueError(f"require is a tolerance (require=1 * us), 'bounded' (steps land within 2 us of "
                             f"their plan) or 'hard' (within 84 ns), got {value!r}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ValueError(f"require is a tolerance such as 1 * us (more than 0 seconds), 'bounded' or 'hard', "
                         f"got {value!r}")
    for level, bound in LEVEL_BOUNDS:
        if bound <= value:
            return level
    from .result import format_time

    raise ValueError(f"require={format_time(float(value))}: no timing level is that tight. The best the pod keeps "
                     f"is {format_time(LEVEL_BOUNDS[-1][1])} (hard); ask for that or more")

_log = logging.getLogger(__name__)
_sleep: Callable[[float], None] = time.sleep
_clock: Callable[[], float] = time.monotonic


class WireCompileError(BenchPodError):
    """The pod could not compile the source. Carries the position in the user's source (the
    ``line_offset`` already added) and the fix text."""

    def __init__(self, message: str, *, code: str = "", line: int = 0, col: int = 0, fix: str = "",
                 name: str = "", values: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.line = line
        self.col = col
        self.fix = fix
        #: The catalog name of the refusal (``"seq_schedule_conflict"``), "" for a compile error.
        self.name = name
        #: The refusal's values (``step``, ``other``, ``resource``, ``level``, ...).
        self.values: Dict[str, Any] = dict(values or {})


@dataclass
class CompileReply:
    """A finished compile: ``prog_bytes``, the function's ``params`` and the ``steps`` count."""

    prog_bytes: int = 0
    params: List[Dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    #: The program's identity on the pod (16 hex digits: the built-in table's hash and a CRC-32 of the program),
    #: which ``run`` can name as ``prog_hash``; "" for a pod that does not send one (it then compiles before
    #: every run, as the SDK always did).
    prog_hash: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


def error_name(exc: BaseException) -> str:
    """The catalog name of a pod refusal (``"seq_no_program"``), from its code; falls back to a
    ``name`` the pod sent as a value. Never reads message text."""
    if not isinstance(exc, FirmwareError):
        return ""
    from ..errors import error_catalog

    entry = error_catalog().get("codes", {}).get(exc.code or "")
    if entry:
        return str(entry.get("name", ""))
    name = exc.values.get("name") if isinstance(exc.values, dict) else ""
    return str(name or "")


_GATE_TEXT = re.compile(r"would be refused: (?P<why>.*?)\s*(?P<code>BP\d{4})?\s*$", re.S)


@dataclass
class GateRefusal:
    """A step the pod's gates would refuse (a lease, no analog board, a DAC limit ...): nothing ran."""

    code: str
    message: str
    step: Optional[int] = None
    line: Optional[int] = None


def gate_refusal(exc: BaseException) -> Optional[GateRefusal]:
    """The gate refusal inside a ``run`` refusal, else None. The pod reports it as ``BP0100`` with
    the step and line and the gate's own code in ``gate_code``. Firmware from before that field put
    the code at the end of the detail text; that is read as a fallback (the one place the SDK reads
    message text)."""
    if not isinstance(exc, FirmwareError) or error_name(exc) != "seq_bad_argument":
        return None
    v = exc.values if isinstance(exc.values, Mapping) else {}
    step, line = v.get("step"), v.get("line")
    gate = v.get("gate_code")
    if isinstance(gate, str) and re.fullmatch(r"BP\d{4}", gate.strip()):
        return GateRefusal(code=gate.strip(), message=str(v.get("detail") or ""),
                           step=int(step) if isinstance(step, int) else None,
                           line=int(line) if isinstance(line, int) else None)
    m = _GATE_TEXT.search(str(v.get("detail") or ""))
    if m is None:
        return None
    return GateRefusal(code=m.group("code") or exc.code or "", message=str(v.get("detail")),
                       step=int(step) if isinstance(step, int) else None,
                       line=int(line) if isinstance(line, int) else None)


def program_failure(exc: BaseException) -> Optional["WireCompileError"]:
    """A :class:`WireCompileError` for a refusal that blames the program (:data:`PROGRAM_ERRORS`:
    ``BP0097`` to ``BP0104``), else None. Works for a refusal of ``compile`` and of ``run``."""
    if not isinstance(exc, FirmwareError) or error_name(exc) not in PROGRAM_ERRORS or gate_refusal(exc):
        return None
    v = exc.values if isinstance(exc.values, Mapping) else {}
    try:
        line, col = int(v.get("line") or 0), int(v.get("col") or 0)
    except (TypeError, ValueError):
        line = col = 0
    name = error_name(exc)
    if name in (SCHEDULE_CONFLICT, LEVEL_NOT_MET):
        return timing_failure(name, v, line=line, code=exc.code or "")
    text = str(v.get("message") or v.get("detail") or exc)
    if exc.code != "BP0097" and v.get("name") and str(v["name"]) not in text:
        text = f"{v['name']}: {text}"
    return WireCompileError(text, code=exc.code or "", line=line, col=col, fix=str(v.get("fix") or ""),
                            name=name, values=v)


def _pin_option(name: str, value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or value == "":
        raise ValueError(f"{name} is a pin: an LA channel number, 'LA5' or a wiring name, got {value!r}")
    return f"LA{int(value)}" if isinstance(value, int) else value


#: The ``safe_state_on`` values of a run (pod firmware 4.1.0 or later).
SAFE_STATE_ON = ("emergency", "any_fault")
#: The run option ``link_timeout_ms``: off, or this many milliseconds at least and at most.
LINK_TIMEOUT_MIN_MS = 200
LINK_TIMEOUT_MAX_MS = 600000
#: The heartbeat an async run gets when ``link_timeout`` is left at its default, milliseconds: 4 status polls at the
#: poll interval's cap on the LAN and USB, longer over the cloud (a WebSocket drop is not a closed connection).
LINK_TIMEOUT_LOCAL_MS = 2000
LINK_TIMEOUT_CLOUD_MS = 10000
#: Run options only a pod with the ``sequence_safety`` feature takes.
SAFETY_OPTIONS = ("link_timeout_ms", "max_misses", "miss_ignore", "safe_state_on")
#: The edges ``start_on`` takes.
START_EDGES = ("rising", "falling", "edge")
#: Longest ``start_timeout``, seconds (the pod takes up to 600000 ms).
MAX_START_TIMEOUT_S = 600.0


def start_on_option(value: Any) -> Dict[str, Any]:
    """The ``start_on`` run option as the pod takes it (``{"la": "LA6", "edge": "rising"}``). ``value`` is
    ``rising("TRIG")`` (or ``falling``, ``edge``), a bare pin (rising edge) or a dict ``{"la": pin, "edge": ...}``;
    a pin is an LA channel number, ``"LA6"`` or a wiring name."""
    from ..pod import _Edge

    if isinstance(value, _Edge):
        raise ValueError(f"start_on is an edge on a pin: write {value}(\"TRIG\") (a wiring name, an LA channel "
                         f"number or 'LA6'), not the bare {value}")
    if isinstance(value, Mapping):
        pin, edge = value.get("la", value.get("pin")), value.get("edge", "rising")
    elif isinstance(value, tuple) and len(value) == 2:      # EdgeSpec
        pin, edge = value
    else:
        pin, edge = value, "rising"
    if edge not in START_EDGES:
        raise ValueError(f"start_on's edge is 'rising', 'falling' or 'edge', got {edge!r}")
    try:
        return {"la": _pin_option("start_on", pin), "edge": str(edge)}
    except ValueError:
        raise ValueError(f"start_on is an edge on a pin, such as rising('TRIG') or rising(6): a pin is an LA "
                         f"channel number, 'LA6' or a wiring name, got {value!r}") from None


def link_timeout_option(value: Any) -> Optional[int]:
    """``link_timeout`` (seconds, or None / 0 for off) as the pod's ``link_timeout_ms``: 0 or 200 to 600000."""
    if value is None or value == 0:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"link_timeout is a time in seconds (2 * s), 0 or None for off, got {value!r}")
    ms = int(round(value * 1000))
    if not LINK_TIMEOUT_MIN_MS <= ms <= LINK_TIMEOUT_MAX_MS:
        raise ValueError(f"link_timeout is 0.2 to 600 seconds (or 0 / None for off), got {value!r}")
    return ms


#: ``link_timeout``'s default: 2 s on the LAN and USB, 10 s over the cloud, async runs only.
AUTO = "auto"


def run_options(*, require: Union[str, float, None] = None, trigger_out: Any = None, mark_steps: Any = None,
                allow_overlap: Optional[bool] = None, start_on: Any = None,
                start_timeout: Optional[float] = None, safe_state_on: Optional[str] = None,
                link_timeout: Any = AUTO) -> Dict[str, Any]:
    """The timing options of a ``run`` as the pod takes them (``{"require": "bounded",
    "trigger_out": "LA9"}``); an option left out (None, or ``allow_overlap`` False) is not in the
    dict. ``start_on`` (an edge: ``rising("TRIG")``) and ``start_timeout`` (seconds) become ``start_on``
    and ``start_timeout_ms``. ``safe_state_on`` (``"emergency"`` or ``"any_fault"``) and ``link_timeout`` (seconds;
    0 or None for off; left at the default ``"auto"`` the run sends 2 s on the LAN and USB and 10 s over the cloud
    for an async run, see :meth:`SequenceWire.run`) need pod firmware 4.1.0 or later. Raises
    :class:`ValueError` for a value the pod would not take."""
    out: Dict[str, Any] = {}
    if safe_state_on is not None:
        if safe_state_on not in SAFE_STATE_ON:
            raise ValueError(f"safe_state_on is 'emergency' (safe_state runs on a monitor, a lost link, an abort, the "
                             f"timeout, max_duration or max_misses) or 'any_fault' (on every fault that stops the "
                             f"body), got {safe_state_on!r}")
        out["safe_state_on"] = safe_state_on
    if link_timeout != AUTO:
        out["link_timeout_ms"] = link_timeout_option(link_timeout)
    if require is not None:
        out["require"] = require_level(require)
    if trigger_out is not None:
        out["trigger_out"] = _pin_option("trigger_out", trigger_out)
    if mark_steps is not None:
        out["mark_steps"] = _pin_option("mark_steps", mark_steps)
    if allow_overlap is not None:
        if not isinstance(allow_overlap, bool):
            raise ValueError(f"allow_overlap is True or False, got {allow_overlap!r}")
        if allow_overlap:
            out["allow_overlap"] = True
    if start_on is not None:
        out["start_on"] = start_on_option(start_on)
    if start_timeout is not None:
        if start_on is None:
            raise ValueError("start_timeout is how long start_on waits for its edge: set start_on too")
        if (isinstance(start_timeout, bool) or not isinstance(start_timeout, (int, float))
                or not 0 < start_timeout <= MAX_START_TIMEOUT_S):
            raise ValueError(f"start_timeout is 0..{MAX_START_TIMEOUT_S:g} seconds (10 * s), got {start_timeout!r}")
        out["start_timeout_ms"] = max(1, int(round(start_timeout * 1000)))
    return out


def timing_failure(name: str, values: Mapping[str, Any], *, line: int = 0, code: str = "") -> "WireCompileError":
    """The error for a schedule conflict (``seq_schedule_conflict``, ``BP0110``) or a level the run
    requires and a step does not meet (``seq_level_not_met``, ``BP0111``), with the catalog's
    message and SDK fix filled from ``values`` (``step``, ``line``, ``other``, ``resource``,
    ``level``, ``required``, ``detail``). Both the pod's refusal and the offline plan make one."""
    from ..errors import error_catalog, _fill

    codes = error_catalog().get("codes", {})
    code = code or next((c for c, e in codes.items() if e.get("name") == name), "")
    entry = codes.get(code, {})
    v = dict(values)
    v.setdefault("line", line)
    # The values keep the level identifiers (``best_effort``); the text says "best effort".
    said = {**v, **{k: str(v[k]).replace("_", " ") for k in ("level", "required") if v.get(k)}}
    text = _fill(str(entry.get("message") or name), said)
    fix = _fill(str((entry.get("fix") or {}).get("sdk") or ""), said)
    return WireCompileError(text, code=code, line=line, col=0, fix=fix, name=name, values=v)


def wiring_map(wiring: Any) -> Dict[str, str]:
    """The names a sequence can use, as the pod's ``run`` takes them: ``{"WAKE": "LA5",
    "uart_rx": "LA3", "uart_baud": "115200", "supply": "3v3"}``. ``wiring`` is a
    :class:`~embeddedci.benchpod.Wiring`, its dict, or None. ``uart_baud`` (the default of
    ``bp.uart.wait_for``) is in it when the profile wires a UART pin or sets a baud."""
    if wiring is None:
        return {}
    from ..wiring import Wiring

    w = Wiring.coerce(wiring)
    out = {name: f"LA{la}" for name, la in w.assignments()}
    if w.supply:
        out["supply"] = str(w.supply)
    if w.uart_rx is not None or w.uart_tx is not None or w.uart_baud != 115200:
        out["uart_baud"] = str(int(w.uart_baud))
    return out


#: The pod copies the ``wiring`` and ``args`` objects of a ``run`` into buffers of this many bytes and refuses more.
MAX_OBJECT_BYTES = 511


def wiring_used(names: Mapping[str, str], *texts: str) -> Dict[str, str]:
    """The part of a wiring map a run needs: the roles and settings every builtin can default to
    (``uart_rx``, ``spi_sclk``, ``supply``, ``uart_baud`` ...) and each signal whose name appears in one of
    ``texts`` (the source, the arguments and options as JSON). The pod refuses a ``wiring`` object over
    :data:`MAX_OBJECT_BYTES`, so a profile with every channel named must not go whole."""
    from ..wiring import ROLE_KEYS

    always = set(ROLE_KEYS) | {"supply", "uart_baud"}
    hay = "\n".join(texts)
    return {k: v for k, v in names.items() if k in always or k in hay}


def _check_size(what: str, obj: Mapping[str, Any]) -> None:
    n = len(json.dumps(obj, separators=(",", ":")).encode("utf-8"))
    if n > MAX_OBJECT_BYTES:
        raise ValueError(f"the run's {what} is {n} bytes; the pod takes at most {MAX_OBJECT_BYTES} bytes "
                         + ("(use fewer or shorter signal names in the sequence)" if what == "wiring"
                            else "(pass less data, or fewer and shorter arguments)"))


def default_wiring(pod: Any) -> Dict[str, str]:
    """The wiring map of a pod connection's active profile (:func:`wiring_map`), empty when it has none.
    A run sends it so that names (and ``uart_rx``, ``uart_baud`` ...) resolve like the SDK's profile and
    not like the profile stored on the pod, which can differ."""
    w = getattr(pod, "_wiring", None)
    if w is None:
        try:
            w = pod.wiring
        except Exception as exc:              # no profile to read: the pod falls back to its own default
            _log.warning("sequence: could not read the connection's wiring profile (%s); the run sends none and "
                         "the pod resolves names with its stored default profile", exc)
            return {}
    try:
        return wiring_map(w)
    except (TypeError, ValueError) as exc:
        _log.warning("sequence: the connection's wiring profile is not usable (%s); the run sends none and the pod "
                     "resolves names with its stored default profile", exc)
        return {}


def _compile_failure(src: Any, code: str = "") -> Optional[WireCompileError]:
    """A WireCompileError from a mapping with ``line`` and ``message`` (the pod's compile error,
    whether it came as a refusal's values or an ``ok: false`` reply), else None."""
    if not isinstance(src, Mapping) or "line" not in src or not (src.get("message") or src.get("error")):
        return None
    try:
        line, col = int(src.get("line") or 0), int(src.get("col") or 0)
    except (TypeError, ValueError):
        return None
    return WireCompileError(str(src.get("message") or src.get("error")), code=code or str(src.get("code") or ""),
                            line=line, col=col,
                            fix=str(src.get("fix") or ""))


def _chunks(data: bytes, base: Dict[str, Any]) -> List[Dict[str, Any]]:
    size = chunk_size({**base, "offset": len(data), "total": len(data), "dry_run": True})
    out: List[Dict[str, Any]] = []
    offset = 0
    while True:
        piece = data[offset:offset + size]
        out.append({**base, "offset": offset, "total": len(data),
                    "data_b64": base64.b64encode(piece).decode("ascii")})
        offset += len(piece)
        if offset >= len(data):
            return out


class SequenceWire:
    """The ``sequence`` verb of one pod. ``pod`` is anything with ``command(req) -> reply data``
    (a :class:`~embeddedci.benchpod.BenchPod`)."""

    def __init__(self, pod: Any) -> None:
        self._pod = pod
        self._abort_sent = False

    # -- ops --------------------------------------------------------------------------

    def _send(self, op: str, **fields: Any) -> Any:
        return self._pod.command({"cmd": VERB, "op": op, **fields})

    def compile(self, source: str, *, line_offset: int = 0, dry_run: bool = False) -> CompileReply:
        """Upload ``source`` and compile it. Raises :class:`WireCompileError` for a source error and
        :class:`~embeddedci.benchpod.errors.FirmwareError` for any other refusal."""
        data = source.encode("utf-8")
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError(f"the sequence source is {len(data)} bytes; the pod takes at most "
                             f"{MAX_SOURCE_BYTES} (split it into smaller @on_pod functions)")
        base: Dict[str, Any] = {"line_offset": int(line_offset)}
        reqs = _chunks(data, base)
        if dry_run:
            reqs[-1]["dry_run"] = True
        reply: Any = {}
        for req in reqs:
            try:
                reply = self._send("compile", **{k: v for k, v in req.items()})
            except FirmwareError as exc:
                failure = program_failure(exc) or _compile_failure(exc.values, exc.code)
                if failure is not None:
                    raise failure from None
                raise
        failure = _compile_failure(reply) if isinstance(reply, Mapping) and reply.get("ok") is False else None
        if failure is not None:
            raise failure
        d = reply if isinstance(reply, dict) else {}
        return CompileReply(prog_bytes=int(d.get("prog_bytes") or 0),
                            params=[p for p in d.get("params") or [] if isinstance(p, dict)],
                            steps=int(d.get("steps") or 0), prog_hash=str(d.get("prog_hash") or ""), raw=d)

    def start(self, args: Mapping[str, Any], *, timeout_s: Optional[float], async_: bool,
              wiring: Optional[Mapping[str, str]] = None,
              options: Optional[Mapping[str, Any]] = None, prog_hash: str = "") -> Dict[str, Any]:
        """``run``: sync returns the first slice of the result, async ``{started, run_id}``.
        ``wiring`` is the :func:`wiring_map` the pod resolves names with, ``options`` the
        :func:`run_options` (``require``, ``trigger_out``, ``mark_steps``, ``allow_overlap``). Without
        ``wiring`` the run sends the connection's own profile (:func:`default_wiring`); pass ``{}`` to send none.
        ``prog_hash`` (from :attr:`CompileReply.prog_hash`) names the program this client compiled: a pod that holds
        another one answers ``BP0106`` (``seq_no_program``) instead of running it."""
        if wiring is None:
            wiring = default_wiring(self._pod)
        _check_size("arguments", args)
        _check_size("wiring", wiring)
        req: Dict[str, Any] = {"args": dict(args), "async": bool(async_)}
        if prog_hash:
            req["prog_hash"] = prog_hash
        if options:
            req.update(options)
        if wiring:
            req["wiring"] = dict(wiring)
        if timeout_s is not None:
            req["timeout_s"] = timeout_s
        reply = self._send("run", **req)
        return reply if isinstance(reply, dict) else {}

    def status(self, run_id: int) -> Dict[str, Any]:
        reply = self._send("status", run_id=run_id)
        return reply if isinstance(reply, dict) else {}

    def abort(self, run_id: int) -> None:
        self._send("abort", run_id=run_id)

    def _drop_link(self) -> None:
        """Close the pod connection, if its transport can (TCP): the next command dials a new one."""
        try:
            drop = getattr(self._pod, "_drop_link", None)
            if callable(drop):
                drop()
        except BaseException:
            pass

    def abort_and_settle(self, run_id: int, wait_s: float = ABORT_WAIT_S) -> None:
        """Stop run ``run_id`` and wait briefly until the pod is done with it (it runs ``finally``
        first). Never raises: this runs while another exception (Ctrl-C) is on its way up."""
        try:
            self.abort(run_id)
            deadline = _clock() + wait_s
            wait = POLL_FIRST_S
            while _clock() < deadline:
                if self.status(run_id).get("done"):
                    return
                _sleep(wait)
                wait = min(wait * 2, POLL_MAX_S)
        except BaseException:
            pass

    def result_chunk(self, run_id: int, offset: int) -> Dict[str, Any]:
        reply = self._send("result", run_id=run_id, offset=offset)
        return reply if isinstance(reply, dict) else {}

    # -- assembled ----------------------------------------------------------------------

    def read_result(self, run_id: int, first: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """The whole result JSON of ``run_id``: ``first`` (a chunk already in hand) then the chunks
        after it."""
        parts: List[bytes] = []
        got = 0
        total = None
        chunk: Optional[Mapping[str, Any]] = first
        while True:
            if chunk is None:
                chunk = self.result_chunk(run_id, got)
            data = chunk.get("data")
            if not isinstance(data, str):
                raise BenchPodError(f"sequence result chunk at offset {got} has no data: {dict(chunk)!r}")
            total = int(chunk.get("total") or 0)
            if not total:
                raise BenchPodError(f"the pod has no result text for sequence run {run_id} (it ran out of "
                                    "memory to write it): run the sequence again")
            # The pod cuts the text at a byte count, so a slice can end inside a character: count bytes, and
            # join the bytes before decoding (a split character arrives as escaped bytes, see parse_reply).
            piece = data.encode("utf-8", "surrogateescape")
            parts.append(piece)
            got += len(piece)
            chunk = None
            if got >= total or not data:
                break
        try:
            # errors="replace": the pod cuts text at a byte count and may split a character; one bad byte
            # must not lose the whole result.
            doc = json.loads(b"".join(parts).decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise BenchPodError(f"sequence result is not JSON ({exc})") from exc
        if not isinstance(doc, dict):
            raise BenchPodError("sequence result is not a JSON object")
        doc.setdefault("run_id", run_id)
        return doc

    def run(self, args: Mapping[str, Any], *, timeout_s: Optional[float] = None,
            async_: Optional[bool] = None, cloud: bool = False, wiring: Optional[Mapping[str, str]] = None,
            planned_s: Optional[float] = None, on_poll: Optional[Callable[[Dict[str, Any]], None]] = None,
            options: Optional[Mapping[str, Any]] = None, prog_hash: str = "",
            auto_link: bool = False) -> Dict[str, Any]:
        """Run the loaded program and return its result JSON.

        ``async_`` None decides: async when the body is planned (``planned_s``, from the offline
        engine) or, without a plan, limited (``timeout_s``) to more than :data:`SYNC_LIMIT_LOCAL_S`
        (:data:`SYNC_LIMIT_CLOUD_S` on the cloud, where an unset ``timeout_s`` counts as the pod's
        default, which is over). A sync run cannot be aborted on its own connection until it ends; an
        async run is polled until it is done and ``KeyboardInterrupt`` aborts it on the pod
        (``finally`` runs there).

        ``auto_link`` (a pod with ``sequence_safety``): an async run whose options do not set ``link_timeout_ms``
        gets the default heartbeat, 2 s (10 s over the cloud): the pod trips (``safe_state``, then ``finally``)
        when no command arrives on this connection for that long, and the status polls below are the commands that
        feed it. The poll interval stays under a quarter of the heartbeat."""
        if timeout_s is not None and not 0 < timeout_s <= MAX_TIMEOUT_S:
            raise ValueError(f"timeout must be 0..{MAX_TIMEOUT_S:g} s, got {timeout_s!r}")
        start_ms = (options or {}).get("start_timeout_ms")
        if start_ms is not None and start_ms / 1000.0 > (timeout_s if timeout_s is not None else DEFAULT_TIMEOUT_S):
            raise ValueError(f"start_timeout ({start_ms / 1000.0:g} s) is longer than the run's timeout "
                             f"({(timeout_s if timeout_s is not None else DEFAULT_TIMEOUT_S):g} s), which the pod counts "
                             f"from the start of the wait: raise timeout= to at least start_timeout plus the body's length")
        if async_ is None:
            limit = SYNC_LIMIT_CLOUD_S if cloud else SYNC_LIMIT_LOCAL_S
            if planned_s is not None:
                length = planned_s
            elif timeout_s is not None:
                length = timeout_s
            else:
                length = DEFAULT_TIMEOUT_S if cloud else 0.0
            async_ = bool((options or {}).get("link_timeout_ms")) or length > limit
        poll_max = POLL_MAX_S
        if auto_link and async_ and "link_timeout_ms" not in (options or {}):
            options = {**(options or {}), "link_timeout_ms": LINK_TIMEOUT_CLOUD_MS if cloud else LINK_TIMEOUT_LOCAL_MS}
        if not async_ and (options or {}).get("link_timeout_ms"):
            # A sync run sends no commands on its connection while it runs, so a heartbeat would only trip it:
            # a closed connection is what ends a sync run early (the pod sees it at once).
            raise ValueError("link_timeout needs heartbeat polls. Remove async_=False or disable link_timeout.")
        link_ms = (options or {}).get("link_timeout_ms")
        if async_ and isinstance(link_ms, int) and link_ms > 0:
            poll_max = min(POLL_MAX_S, max(POLL_FIRST_S, link_ms / 4000.0))
        # A pod that supports the safety feature trips a run whose link is lost and keeps the result: the SDK
        # reconnects and reads it. A sync run does not know its run_id, so the last one the pod reports before the
        # run is the baseline: a newer id after the loss is this run.
        baseline: Optional[int] = None
        if auto_link and not async_:
            try:
                baseline = int(self.status(0).get("run_id") or 0)
            except (TransportError, BenchPodError, ValueError):
                baseline = None
        try:
            reply = self.start(args, timeout_s=timeout_s, async_=async_, wiring=wiring, options=options,
                               prog_hash=prog_hash)
        except KeyboardInterrupt as kb:
            # A sync run is still going on the pod and holds its worker: an abort on this connection
            # would wait behind it. Close the connection (the pod sees the link go: firmware with link-loss
            # handling stops the run, runs `safe_state` and `finally`; older firmware ignores it), reconnect, abort
            # whatever still runs and read the result (kept on the exception as ``result_doc``).
            self._drop_link()
            self._abort_sent = False
            doc = self._recover(None, baseline, abort=True) if baseline is not None else None
            if doc is None and not self._abort_sent:
                self.abort_and_settle(0)
            kb.result_doc = doc  # type: ignore[attr-defined]
            raise
        except TransportError as exc:
            doc = self._recover(None, baseline) if baseline is not None else None
            if doc is not None:
                return doc
            if baseline is not None:
                exc.recovery_tried = True  # type: ignore[attr-defined]
            raise
        run_id = int(reply.get("run_id") or 0)
        if "data" in reply and "total" in reply:          # a sync result, first chunk
            try:
                return self.read_result(run_id, reply)
            except KeyboardInterrupt:
                self.abort_and_settle(run_id)
                raise
            except TransportError as exc:
                doc = self._recover(run_id, None)
                if doc is not None:
                    return doc
                exc.recovery_tried = True  # type: ignore[attr-defined]
                raise
        if "steps" in reply:
            reply.setdefault("run_id", run_id)
            return dict(reply)                            # a result in one piece
        if not run_id:
            raise BenchPodError(f"sequence run answered neither a result nor a run_id: {reply!r}")
        deadline = _clock() + (timeout_s or DEFAULT_TIMEOUT_S) + POLL_GRACE_S
        wait = POLL_FIRST_S
        # USB traffic during a dense capture can cost a 41 us GPIO step its
        # arm deadline. Keep the immediate status check, then let a short
        # capture finish before polling again. Allow one interval for setup.
        # Preserve callback cadence and the link heartbeat budget.
        if (on_poll is None and (options or {}).get("capture") and planned_s is not None
                and POLL_FIRST_S <= planned_s and planned_s + POLL_FIRST_S <= min(0.1, poll_max)):
            wait = planned_s + POLL_FIRST_S
        try:
            while True:
                st = self.status(run_id)
                if on_poll is not None:
                    on_poll(st)
                if st.get("done"):
                    break
                if _clock() > deadline:
                    raise BenchPodError(f"sequence run {run_id} did not finish within "
                                        f"{(timeout_s or DEFAULT_TIMEOUT_S) + POLL_GRACE_S:g} s")
                _sleep(wait)
                wait = min(wait * 2, poll_max)
        except TransportError as exc:
            # The link broke while polling: the pod tripped the run itself (safe_state, finally).
            doc = self._recover(run_id, None)
            if doc is not None:
                return doc
            exc.recovery_tried = True  # type: ignore[attr-defined]
            raise
        except BaseException:
            self.abort_and_settle(run_id)
            raise
        try:
            return self.read_result(run_id)
        except TransportError as exc:
            doc = self._recover(run_id, None)
            if doc is not None:
                return doc
            exc.recovery_tried = True  # type: ignore[attr-defined]
            raise

    def _recover(self, run_id: Optional[int], baseline: Optional[int], *, abort: bool = False,
                 budget: float = RECOVER_BUDGET_S) -> Optional[Dict[str, Any]]:
        """After a lost link: reconnect (the next command dials again; bounded retries, ``budget`` seconds in
        all), wait until the pod is done with the run and read its stored result. ``run_id`` None is a sync
        run: the pod's newest run counts when it is newer than ``baseline`` (the run that was there before
        ours); with none it never started and nothing is read. ``abort`` also sends ``abort`` first (Ctrl-C).
        Returns None when the result cannot be read: the caller then reports a connection fault. Never raises
        (it can run while an interrupt is on its way up)."""
        end = _clock() + budget
        self._drop_link()
        aborted = False
        try:
            while True:
                try:
                    st = self.status(run_id or 0)
                    rid = int(st.get("run_id") or 0)
                    if run_id is None:
                        if rid <= (baseline or 0):
                            return None                     # the run never reached the pod
                        run_id = rid
                    if abort and not aborted:
                        self.abort(run_id)
                        aborted = self._abort_sent = True
                    if st.get("done") and not st.get("running") and st.get("status") != "running":
                        return self.read_result(run_id)
                except FirmwareError as exc:
                    if error_name(exc) == RESULT_GONE:
                        pass                                # the pod stores the result a moment after the run ends
                    else:
                        return None
                except (TransportError, BenchPodError):
                    pass                                    # not reachable yet: try again
                if _clock() + RECOVER_PAUSE_S > end:
                    return None
                _sleep(RECOVER_PAUSE_S)
        except BaseException:
            return None


# -- timeline mode ----------------------------------------------------------------------------------

#: The run option that keeps the body open for stamped commands (pod firmware 4.1.0 or later).
TIMELINE_OPTION = "timeline"
#: The pod refuses a push for a timeline that has stopped (a fault in ``stop_on``, a trip, the timeout).
TL_STOPPED = "seq_timeline_stopped"
#: The pod refuses a push whose ``n`` is not the next one (a lost or repeated batch).
TL_GAP = "seq_timeline_gap"
#: The pod refuses a push with more new commands than its queue has room for.
TL_FULL = "seq_timeline_full"
#: A push larger than this many bytes of JSON is split (the pod's command buffer is 1536 bytes, and the
#: cloud relay's frame 1280).
TL_PUSH_BYTES = 1100


@dataclass
class TimedReply:
    """A reply plus when it was asked and answered on this computer's monotonic clock (seconds), so the
    reply's ``now_us`` is a clock sample."""

    data: Dict[str, Any]
    sent: float
    recv: float

    @property
    def now_us(self) -> Optional[int]:
        v = self.data.get("now_us")
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class TimelineWire:
    """The timeline ops of the ``sequence`` verb (the module docstring lists them). Each op returns a
    :class:`TimedReply`; ``clock`` is the op to sample the pod's clock with."""

    def __init__(self, pod: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self._pod = pod
        self._clock = clock

    def _send(self, op: str, **fields: Any) -> TimedReply:
        sent = self._clock()
        reply = self._pod.command({"cmd": VERB, "op": op, **fields})
        recv = self._clock()
        return TimedReply(reply if isinstance(reply, dict) else {}, sent, recv)

    def clock(self) -> TimedReply:
        """The pod's clock (``now_us``, microseconds since it started)."""
        return self._send("clock")

    def push(self, run_id: int, items: List[Dict[str, Any]]) -> TimedReply:
        """Queue stamped commands: each ``{"n", "t_ns", "bi", "req"}`` (``n`` counts up from 1 without gaps,
        ``t_ns`` is nanoseconds after the timeline's ``epoch_us``, never earlier than the item before)."""
        return self._send("tl_push", run_id=run_id, items=items)

    def poll(self, run_id: int, ack: int) -> TimedReply:
        """What ran since the last poll: ``done`` (the last ``n`` that ran), ``out`` (the outcomes the pod
        keeps: reads and failed commands, or every command with ``report: "all"``), ``faults``; ``ack`` is
        the last outcome number (``o``) already read, which the pod may then drop."""
        return self._send("tl_poll", run_id=run_id, ack=ack)

    def close(self, run_id: int, *, drain: bool = True) -> TimedReply:
        """End the timeline: after its last queued command (``drain``), or now, dropping the rest. The pod
        then runs ``finally`` and the run ends like any other (``status``, ``result``)."""
        return self._send("tl_close", run_id=run_id, drain=bool(drain))


def push_items_bytes(items: List[Dict[str, Any]]) -> int:
    """The size of the ``items`` of a push as JSON, bytes."""
    return len(json.dumps(items, separators=(",", ":")))
