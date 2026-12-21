"""Timeline mode: timed commands in ordinary test code.

::

    with benchpod.timeline(lead=50 * ms) as tl:
        benchpod.gpio("WAKE").high()
        benchpod.sleep(1 * ms)              # moves the timeline; does not sleep on this computer
        benchpod.gpio("WAKE").low()
        v = benchpod.adc_read("ext")        # a read waits for its value: a sync point
        assert v.voltage > 3.0              # plain Python
        benchpod.can_write(0x123, b"\\x01")  # the timeline goes on from the read, plus the lead

Inside the block every SDK call that is one pod command is stamped with a time on the pod's clock and
queued on the pod, which runs it at that time with the same executor as an ``@on_pod`` sequence. The SDK
keeps a virtual clock: it starts at the pod's clock plus ``lead`` and moves only with ``sleep``/``at``.
A read is a sync point: the SDK waits for its value, reports the faults so far, and the timeline goes on
from the pod's clock plus the lead. So the time between a read and the next command is not timed: for
decisions on the pod use an ``@on_pod`` function.

The pod's clock is modelled from clock reads (:mod:`.clocksync`). Commands are sent in small batches, by
a heartbeat thread when the Python code is busy with something else; the heartbeat also keeps the run's
link check fed. A command that reaches the pod after its time runs at once and is a ``timing`` fault with
``late_arrival``. Errors are raised at the next sync point (a read, :meth:`TimelineSession.sync` or the end of the
block) with the file and line of the command.

``alongside=`` (an ``@on_pod`` function with monitors, tasks and a safe state, :mod:`.guard`) runs next to the
timeline on the pod: its monitors watch the whole timeline and its tasks run beside it.

Needs pod firmware 4.1.0 or later (and ``sequence_timeline_guard`` for ``alongside=``);
on any other pod :meth:`BenchPod.timeline` raises :class:`~embeddedci.benchpod.errors.UnsupportedFeatureError`
before anything is sent.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import math
import threading
import time
import warnings
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from ..errors import BenchPodError, FirmwareError
from . import builtins as _builtins
from .clocksync import ClockModel, ClockSync
from .guard import GUARD_FEATURE, TASKS_FEATURE, Guard, GuardError, parse_guard
from .faults import (CATEGORIES, BenchPodFaultWarning, Resolver, SequenceBenchError, SequenceFaultError,
                     parse_faults)
from .pinclaims import PinClaims, TimelineError, _call_site
from .result import SequenceFault, SequenceResult, SequenceStep
from .wire import (AUTO, LINK_TIMEOUT_CLOUD_MS, LINK_TIMEOUT_LOCAL_MS, TIMELINE_OPTION, TL_GAP, TL_PUSH_BYTES, TL_STOPPED,
                   SequenceWire, TimelineWire, TimedReply, error_name, push_items_bytes, run_options)

__all__ = ["TimelineSession", "TimelineError", "TimelineResult", "TimelineItem", "FEATURE", "pod_has_timeline", "current"]

#: The pod feature (features table) timeline mode needs.
FEATURE = "sequence_timeline"
#: ``lead`` when left at ``"auto"``: on the LAN and USB, and over the cloud, seconds.
LEAD_LOCAL_S = 0.050
LEAD_CLOUD_S = 0.500
#: The least and most ``lead``, seconds.
LEAD_MIN_S = 0.002
LEAD_MAX_S = 10.0
#: Clock reads before the timeline starts (back to back).
SYNC_BURST_LOCAL = 8
SYNC_BURST_CLOUD = 4
#: Commands in one push when the pod does not say (its ``batch_max``), and queued on the pod (``depth``).
BATCH_MAX = 8
DEPTH = 32
#: Pushes on the wire at once over a connection that answers requests in order (TCP: LAN, USB network).
#: The next push goes out while the pod plans the one before; the cloud relay takes one at a time.
PIPELINE = 2
#: Reserve enough lead to ride out a slow USB push and still refill the queue.
USB_REFILL_RESERVE_US = 13000
USB_LONG_DEPTH = 256
USB_LONG_LEAD_S = 0.250
#: How often the heartbeat thread looks at the pending batch, at most, seconds; it polls the pod when
#: nothing was sent for a quarter of the link timeout (at most 0.5 s).
HEARTBEAT_TICK_S = 0.002
HEARTBEAT_MAX_S = 0.5
#: Waiting for a read's value: the pause between polls on the LAN/USB and the cloud, seconds, and the most
#: the SDK waits past the read's time before it gives up.
READ_POLL_LOCAL_S = 0.001
READ_POLL_CLOUD_S = 0.050
READ_GRACE_S = 5.0
#: After ``close``, how long the SDK waits for ``finally`` to finish, at least, seconds.
CLOSE_GRACE_S = 5.0
#: The pod's executor ticks: 4 ns (TIM5 at 250 MHz). Stamps are rounded to them.
TICK_NS = 4

#: The heartbeat thread runs unless this is False (the unit tests drive a simulated clock without it).
_HEARTBEAT = True
_clock: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep
_local = threading.local()


def pod_has_timeline(bp: Any, feature: str = FEATURE) -> bool:
    """True when the pod's features table says its firmware has ``feature`` (:data:`FEATURE` by default)."""
    try:
        caps = bp.capabilities
    except AttributeError:
        return False
    return bool(getattr(caps, "features_rev", 0)) and bool(caps.has(feature))


def _pipelined(pod: Any) -> bool:
    """Whether the pod's connection answers requests from several threads in order (TCP: LAN, USB network; not
    the cloud, whose transport is a TCP transport too but whose relay takes one command at a time)."""
    from ..transport.cloud import CloudTransport
    from ..transport.tcp import TcpTransport

    t = getattr(pod, "_transport", None)
    return PIPELINE > 1 and isinstance(t, TcpTransport) and not isinstance(t, CloudTransport)


def current() -> Optional["TimelineSession"]:
    """The timeline open on this thread, else None (``pod.sleep`` and ``pod.at`` move it)."""
    return getattr(_local, "timeline", None)


@dataclass
class TimelineItem:
    """One stamped command: its number on the pod (``n``), its time (seconds from the timeline's start),
    the built-in it is, where it was called, and what the pod reported for it."""

    n: int
    t: float
    builtin: str
    req: Dict[str, Any]
    site: Tuple[str, int]
    read: bool = False
    tol: Optional[float] = None
    reply: Optional[Dict[str, Any]] = None
    outcome: Optional[Dict[str, Any]] = None
    t_ns: int = 0

    def wire(self) -> Dict[str, Any]:
        return {"n": self.n, "t_ns": self.t_ns, "bi": self.builtin, "req": self.req}


@dataclass
class TimelineResult(SequenceResult):
    """A timeline's result: a :class:`SequenceResult` whose ``steps`` are the commands the pod reported
    (reads and failed commands; every command with ``report="all"``) and the ``finally`` steps, and whose
    ``faults`` carry the file and line of each command. Also: ``items`` (commands sent), ``late_arrivals``,
    ``lead`` (seconds) and ``clock`` (a :class:`ClockModel`: ``min_rtt``, ``drift_ppm``, ``margin`` ... in seconds)."""

    items: int = 0
    late_arrivals: int = 0
    lead: float = 0.0
    clock: ClockModel = field(default_factory=ClockModel)
    sites: Dict[int, Tuple[str, int]] = field(default_factory=dict, repr=False)
    #: Records the pod dropped because they were not polled in time (step records and faults in its outbox).
    #: 0 normally; a timing fault says so when it is not.
    records_lost: int = 0


class _Direct:
    """The pod as the timeline's own messages see it: they go out as they are, not stamped."""

    def __init__(self, tl: "TimelineSession") -> None:
        self._tl = tl

    def command(self, req: Dict[str, Any]) -> Any:
        if threading.get_ident() != self._tl._owner:
            return self._tl._pod.command(req)   # a pusher thread: never recording, and the owner may be
        self._tl._direct += 1
        try:
            return self._tl._pod.command(req)
        finally:
            self._tl._direct -= 1


class _Transport:
    """The pod's transport itself, for pipelined pushes: past BenchPod's one-command-at-a-time lock (the TCP
    transport sends each thread's request at once and hands it its own reply)."""

    def __init__(self, pod: Any) -> None:
        self._t = pod._transport

    def command(self, req: Dict[str, Any]) -> Any:
        from ..client import _classified_errors

        with _classified_errors():
            return self._t.command(req)


class TimelineSession(PinClaims):
    """The context manager :meth:`BenchPod.timeline` returns. See the module docstring."""

    def __init__(self, pod: Any, *, lead: Any = AUTO, faults: Optional[Mapping[str, Any]] = None,
                 timeout: Optional[float] = None, link_timeout: Any = AUTO, safe_state_on: Optional[str] = None,
                 report: str = "faults", heartbeat: Optional[bool] = None, alongside: Any = None) -> None:
        from .core import _is_cloud

        self._pod = pod
        self._cloud = _is_cloud(pod)
        if lead == AUTO:
            lead = LEAD_CLOUD_S if self._cloud else LEAD_LOCAL_S
        if isinstance(lead, bool) or not isinstance(lead, (int, float)) or not LEAD_MIN_S <= lead <= LEAD_MAX_S:
            raise ValueError(f"lead is how far ahead of the pod's clock commands are stamped, {LEAD_MIN_S * 1e3:g} ms "
                             f"to {LEAD_MAX_S:g} s (50 * ms), got {lead!r}")
        if report not in ("faults", "all"):
            raise ValueError(f"report is 'faults' (the pod reports reads and failed commands) or 'all' (every "
                             f"command's times), got {report!r}")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not 0 < timeout <= 600):
            raise ValueError(f"timeout is the longest the timeline may stay open, up to 600 s, got {timeout!r}")
        self.lead = float(lead)
        try:
            self._guard: Optional[Guard] = parse_guard(alongside) if alongside is not None else None
        except GuardError as exc:
            raise TimelineError(str(exc)) from None
        self.report = report
        self._faults = dict(faults or {})
        parse_faults(self._faults)
        if link_timeout == AUTO:
            link_timeout = (LINK_TIMEOUT_CLOUD_MS if self._cloud else LINK_TIMEOUT_LOCAL_MS) / 1000.0
        if not link_timeout:
            raise ValueError("a timeline always has a link_timeout: the pod stops it (safe_state, finally) when this "
                             "computer goes quiet; give 0.2 to 600 seconds")
        self.options = run_options(safe_state_on=safe_state_on, link_timeout=link_timeout)
        self._timeout = timeout
        self._heartbeat_on = _HEARTBEAT if heartbeat is None else heartbeat
        self._resolver = Resolver(pod, function=self._faults)
        self._claims: Dict[int, str] = {}
        self._modes: Dict[int, str] = {}
        self._modes_loaded = False
        self._owner: Optional[int] = None
        self._active = False
        self._section = "body"
        self._finally: List[Tuple[str, Tuple[str, int]]] = []
        self._safe: List[Tuple[str, Tuple[str, int]]] = []
        self.clock = ClockSync()
        self._direct = 0
        # The session owns this wire. A strong back-reference would keep all
        # its stamped requests alive until a cyclic collection, potentially
        # pausing the writer in the middle of the next timeline.
        self._wire = TimelineWire(_Direct(weakref.proxy(self)), clock=lambda: _clock())
        self._lock = threading.RLock()
        # Set when the timeline opens.
        self.run_id = 0
        self._epoch_us = 0
        self._t0_ns = 0
        self._depth = DEPTH
        self._batch_max = BATCH_MAX
        self._source = ""
        self._wrapper_sites: Dict[int, Tuple[str, int]] = {}
        self._doc: Dict[str, Any] = {}
        self._v = 0.0                       # the virtual clock, seconds from t0
        self._next_tol: Optional[float] = None
        self._n = 0
        self._items: Dict[int, TimelineItem] = {}
        self._pending: List[TimelineItem] = []
        # Pushes sent and not answered yet (pipelined), oldest first: (reply, its items).
        self._inflight: List[Tuple["concurrent.futures.Future[TimedReply]", List[TimelineItem]]] = []
        self._usb_net = False
        self._order_send = None
        self._last_send: Optional[threading.Event] = None
        self._pusher: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._slots = 1                   # pushes on the wire at once (with a pusher)
        self._push_wire = self._wire
        self._gaps = 0                      # gap refusals in a row (pipelined pushes out of order)
        self._sent_upto = 0                 # the last n the pod accepted
        self._room_until = 0               # highest item number known to fit, from a push reply
        self._polled_at = 0                 # accepted through here at the last outbox drain
        self._done = 0                      # the last n the pod ran
        self._ack = 0
        self._lost = 0                      # the pod's count of records dropped from its outbox
        self._state = "new"                 # new, open, stopped, closed
        self._stop_reason = ""
        self._new_faults: List[SequenceFault] = []
        self._all_faults: List[SequenceFault] = []
        self._last_contact = 0.0
        self._bg: Optional[threading.Thread] = None
        self._bg_stop = threading.Event()
        self._bg_error: Optional[BaseException] = None
        self._link_s = float(link_timeout)
        self.result: Optional[TimelineResult] = None

    # -- the block ----------------------------------------------------------------------------

    def __enter__(self) -> "TimelineSession":
        from ..errors import UnsupportedFeatureError

        if not pod_has_timeline(self._pod):
            fw = getattr(getattr(self._pod, "capabilities", None), "firmware_version", "") or "unknown"
            raise UnsupportedFeatureError(
                f"benchpod.timeline() needs pod firmware 4.1.0 or later (this pod runs {fw}): "
                f"update it with `benchpod flash-self`", cmd="sequence", feature=FEATURE,
                firmware_version=fw)
        if self._guard is not None:
            need = [GUARD_FEATURE] + ([TASKS_FEATURE] if self._guard.tasks else [])
            missing = [f for f in need if not pod_has_timeline(self._pod, f)]
            if missing:
                fw = getattr(getattr(self._pod, "capabilities", None), "firmware_version", "") or "unknown"
                raise UnsupportedFeatureError(
                    f"benchpod.timeline(alongside=...) needs pod firmware 4.1.0 or later "
                    f"(this pod runs {fw}): update it with `benchpod flash-self`", cmd="sequence", feature=missing[0], firmware_version=fw)
        if getattr(self._pod, "_recorder", None) is not None:
            raise TimelineError("a benchpod.timeline() block is already open on this pod")
        if current() is not None:
            raise TimelineError("a timeline is already open on this thread")
        # Timed commands are queued, not sent through BenchPod.command's I/O voltage check, and the
        # pod's sequence code takes a missing voltage from its default profile. Check it before the
        # block records anything, while commands still go straight to the pod.
        ensure = getattr(self._pod, "_ensure_la_voltage", None)
        if ensure is not None:
            ensure()
        self._owner = threading.get_ident()
        self._pod._recorder = self
        self._active = True
        _local.timeline = self
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        __tracebackhide__ = True
        try:
            if self._state in ("open", "stopped"):
                if exc_type is not None:
                    self._abandon()
                    return False
                try:
                    self._finish()
                except BaseException:
                    if self._state in ("open", "stopped"):
                        self._abandon()         # the pod's timeline must not stay open when the end failed
                    raise
            elif exc_type is None and self._state == "new":
                self.result = TimelineResult(status="done", source="", lead=self.lead)
        finally:
            self._stop_heartbeat()
            self._active = False
            self._pod._recorder = None
            _local.timeline = None
        return False

    # -- BenchPod.command's hook --------------------------------------------------------------

    def recording(self) -> bool:
        """True for the thread that opened the block, while it is open."""
        return self._active and not self._direct and threading.get_ident() == self._owner

    def record(self, req: Mapping[str, Any]) -> Any:
        """Called by ``BenchPod.command`` with the request an SDK method wants to send: stamp it."""
        __tracebackhide__ = True
        cmd = req.get("cmd")
        if cmd in ("status", "ping"):
            return None                                  # the pod answers these during a run
        if cmd == "la_pins" and self._state == "new":
            return None                                  # the pin mode question, before the run
        if cmd == "gpio":
            req = self._without_known_claims(req)
            if req is None:
                return {}                                # every pin is already in that mode: nothing to time
        reqs = self._gpio_requests(req) if cmd == "gpio" else [dict(req)]
        site = _call_site()
        reply: Any = {}
        for one in reqs:
            m = _builtins.match(one)
            if m is None:
                raise self._not_a_command(one)
            if m.builtin.cls == "S":
                raise TimelineError(f"{m.builtin.name} is a setup command (it runs for a long time or changes the "
                                    f"pod's setup), so it cannot be on a timeline: call it before the "
                                    f"`with benchpod.timeline()` block")
            if self._section != "body":
                self._declare(m, site)
                continue
            reply = self._submit(m, one, site)
        return reply if reply is not None else {}

    def _without_known_claims(self, req: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """``benchpod.gpio("EN")`` claims the pin each time it is called: a request with a ``mode`` and no
        ``level``. On a pin already in that mode (claimed before the block, or earlier in it) the claim
        changes nothing, but as an item it would drive the pin to its idle level at the same time as the
        next command and push that command past its bound. Drop those pins; None when none is left."""
        mode, las = req.get("mode"), req.get("la")
        if mode not in ("output", "open_drain") or req.get("level") is not None or las is None:
            return dict(req)
        pins = list(las) if isinstance(las, (list, tuple)) else [las]
        if self._state == "new":
            self._load_modes()
        left = [la for la in pins
                if not (isinstance(la, int) and self._claims.get(la, self._modes.get(la)) == mode)]
        if not left:
            return None
        out = dict(req)
        out["la"] = left if isinstance(las, (list, tuple)) else left[0]
        return out

    def _not_a_command(self, req: Mapping[str, Any]) -> TimelineError:
        tbl = _builtins.table()
        hint = ""
        for item in tbl.not_available:
            if item["name"] == req.get("cmd"):
                hint = f" {item['name']}: {item['reason']}."
        return TimelineError(
            f"the command {req.get('cmd')!r} is not a timed command, so it cannot be on a timeline: the pod runs only "
            f"its timed commands while a timeline is open.{hint} Call it before or after the "
            f"`with benchpod.timeline()` block. Timed commands: {', '.join(sorted(b.name for b in tbl.builtins if b.cls != 'S'))}.")

    def _pin_mode(self, la: int) -> str:
        if la in self._claims:
            return self._claims[la]
        if la in self._modes:
            return self._modes[la]
        if self._state != "new":
            raise TimelineError(f"cannot tell whether LA{la} is a push-pull or an open-drain output (the pod does not "
                                f"answer pin questions while a timeline runs): claim it before the block, or inside "
                                f"it with benchpod.gpio({la}, 'output')")
        return super()._pin_mode(la)

    # -- the virtual clock --------------------------------------------------------------------

    @property
    def now(self) -> float:
        """The timeline's time: seconds since its start (where the next command goes)."""
        return self._v

    def sleep(self, seconds: float, tol: Optional[float] = None) -> None:
        """Move the timeline ``seconds`` on (nothing sleeps on this computer). ``tol`` is the tolerance of the
        next command's time: a ``timing`` fault on it (it ran late, or arrived late) fails the test by
        default."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds >= 0 or math.isinf(seconds):
            raise ValueError(f"sleep takes a time in seconds, 0 or more (1 * ms), got {seconds!r}")
        self._set_tol(tol)
        self._v += float(seconds)

    def at(self, seconds: float, tol: Optional[float] = None) -> None:
        """Put the next command ``seconds`` after the timeline's start. Times never go backwards."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or math.isnan(seconds) or math.isinf(seconds):
            raise ValueError(f"at takes a time in seconds (5 * ms), got {seconds!r}")
        if seconds < self._v:
            raise ValueError(f"at({seconds:g}) is before the timeline's time now ({self._v:g} s): times never go "
                             f"backwards (after a read the timeline goes on from the pod's clock plus the lead)")
        self._set_tol(tol)
        self._v = float(seconds)

    def _set_tol(self, tol: Optional[float]) -> None:
        if tol is not None and (isinstance(tol, bool) or not isinstance(tol, (int, float)) or tol < 0):
            raise ValueError(f"tol is a time in seconds (50 * us), got {tol!r}")
        if tol is not None:
            self._next_tol = float(tol)

    # -- finally and safe_state ---------------------------------------------------------------

    @contextlib.contextmanager
    def cleanup(self) -> Iterator[None]:
        """Commands called inside run on the pod when the timeline ends, also after a fault or a lost link
        (power off, release pins). Declare them before the first timed command."""
        with self._declaring("finally"):
            yield

    @contextlib.contextmanager
    def safe_state(self) -> Iterator[None]:
        """Commands called inside run on the pod when the timeline trips (a lost link, the timeout, an
        abort), before ``finally``: as ``with safe_state():`` in an ``@on_pod`` function (pod firmware with
        ``sequence_safety``). Declare them before the first timed command."""
        with self._declaring("safe_state"):
            yield

    @contextlib.contextmanager
    def _declaring(self, section: str) -> Iterator[None]:
        if self._state != "new":
            raise TimelineError(f"declare {section} before the first timed command: the pod gets it when the "
                                f"timeline starts")
        prev, self._section = self._section, section
        try:
            yield
        finally:
            self._section = prev

    def _declare(self, m: Any, site: Tuple[str, int]) -> None:
        if m.builtin.returns != "none":
            raise TimelineError(f"{m.builtin.name} is a read: {self._section} holds outputs only")
        (self._finally if self._section == "finally" else self._safe).append((_builtins.render(m), site))

    def _wrapper(self) -> Tuple[str, Dict[int, Tuple[str, int]]]:
        """The program the timeline runs in: its safe_state and finally around an open body (with a guard: the
        guard, with them added)."""
        if self._guard is not None:
            try:
                return self._guard.build(self._safe, self._finally)
            except GuardError as exc:
                raise TimelineError(str(exc)) from None
        lines = ["@on_pod", "def timeline_block(bp):"]
        sites: Dict[int, Tuple[str, int]] = {}
        if self._safe:
            lines.append("    with safe_state():")
            for text, site in self._safe:
                lines.append("        " + text)
                sites[len(lines)] = site
        if self._finally:
            lines += ["    try:", "        pass", "    finally:"]
            for text, site in self._finally:
                lines.append("        " + text)
                sites[len(lines)] = site
        else:
            lines.append("    pass")
        return "\n".join(lines) + "\n", sites

    # -- opening ------------------------------------------------------------------------------

    def _stop_on(self) -> List[str]:
        """The categories the pod stops the timeline on at once: those the fault policy fails."""
        out = []
        for cat in CATEGORIES:
            if self._resolver.resolve(SequenceFault(category=cat)).kind in ("fail", "retry"):
                out.append(cat)
        return out

    def _load_modes(self) -> None:
        """Pin modes for level-only calls and repeated claims on pins claimed before the block: asked once,
        before the run (the pod will not answer later)."""
        if self._modes_loaded:
            return
        try:
            reply = self._pod.command({"cmd": "la_pins", "la": list(range(1, 15))})
            for p in (reply.get("pins") if isinstance(reply, Mapping) else None) or []:
                if isinstance(p, Mapping) and isinstance(p.get("la"), int) and p.get("gpio") in ("output", "open_drain"):
                    self._modes[int(p["la"])] = str(p["gpio"])
            self._modes_loaded = True                   # a failed question is asked again when the run opens
        except (BenchPodError, OSError):
            pass

    def _open(self) -> None:
        self._load_modes()
        self._source, self._wrapper_sites = self._wrapper()
        seq = SequenceWire(_Direct(self))
        compiled = seq.compile(self._source)
        burst = SYNC_BURST_CLOUD if self._cloud else SYNC_BURST_LOCAL
        for _ in range(burst):
            self._sample(self._wire.clock())
        options = dict(self.options)
        options["stop_on"] = self._stop_on()
        options[TIMELINE_OPTION] = {"lead_us": int(round(self.lead * 1e6)), "report": self.report}
        # A longer lead only covers a dense stream if it fits on the pod.
        # Ask for extra slots only on USB and only at an explicit long lead.
        # Older pods ignore the hint. Always honor the actual depth below.
        if (self.report == "faults" and self.lead >= USB_LONG_LEAD_S and not self._cloud
                and getattr(self._pod._transport, "usb_net", False)):
            options[TIMELINE_OPTION]["depth"] = USB_LONG_DEPTH
        timeout = self._timeout if self._timeout is not None else 600.0
        sent = _clock()
        reply = seq.start({}, timeout_s=timeout, async_=True, wiring={}, options=options, prog_hash=compiled.prog_hash)
        recv = _clock()
        tl = reply.get(TIMELINE_OPTION)
        if not isinstance(tl, Mapping) or not reply.get("run_id"):
            raise TimelineError(f"the pod did not open a timeline (it answered {reply!r}): update its firmware")
        self.run_id = int(reply["run_id"])
        self._epoch_us = int(tl["epoch_us"])
        if isinstance(tl.get("now_us"), (int, float)):
            self._sample(TimedReply({"now_us": tl["now_us"]}, sent, recv))
        self._depth = int(tl.get("depth") or DEPTH)
        self._batch_max = max(1, int(tl.get("batch_max") or BATCH_MAX))
        if self._cloud:
            # The pod's batch_max is what fits between its queued commands; over the cloud one push a round trip
            # (about 100 ms) is the limit, so send the most a push may carry (the pod takes up to 8).
            self._batch_max = max(self._batch_max, BATCH_MAX)
        if _pipelined(self._pod):
            self._usb_net = bool(getattr(self._pod._transport, "usb_net", False))
            self._order_send = getattr(self._pod._transport, "_ordered_send", None)
            self._pusher = concurrent.futures.ThreadPoolExecutor(max_workers=PIPELINE, thread_name_prefix="benchpod-tl-push")
            self._push_wire = TimelineWire(_Transport(self._pod), clock=lambda: _clock())
            self._slots = PIPELINE
        elif self._cloud:
            # One push at a time (the relay takes one command at a time; through BenchPod's lock, so polls wait
            # their turn), but from a thread of its own: the commands recorded while a push is out (a round trip
            # of about 170 ms) go together in the next one. Pushed from the recording thread, a host that fell
            # behind sent one command a round trip and never caught up (bench #357 round 4: 86 pushes for 100).
            self._pusher = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="benchpod-tl-push")
            self._push_wire = self._wire
            self._slots = 1
        self._state = "open"
        self._restart()
        self._start_heartbeat()

    def _restart(self) -> None:
        """Put the timeline's start at the pod's clock (its upper bound) plus the lead, from now on."""
        host = _clock()
        start_ns = int(math.ceil((self.clock.pod_hi(host) - self._epoch_us + self.lead * 1e6) * 1000))
        if self._n == 0:
            self._t0_ns = start_ns
            self._v = 0.0
        else:
            self._v = max(self._v, (start_ns - self._t0_ns) / 1e9)

    # -- sending ------------------------------------------------------------------------------

    def _stamp(self) -> int:
        ns = self._t0_ns + int(round(self._v * 1e9))
        return (ns + TICK_NS - 1) // TICK_NS * TICK_NS

    def _submit(self, m: Any, req: Dict[str, Any], site: Tuple[str, int]) -> Optional[Dict[str, Any]]:
        __tracebackhide__ = True
        self._raise_background()
        if self._state == "new":
            self._open()
        if self._state != "open":
            self._settle()
            raise TimelineError(f"the timeline has stopped ({self._stop_reason or 'see the faults'}): no more commands")
        read = m.builtin.returns != "none"
        with self._lock:
            self._n += 1
            item = TimelineItem(n=self._n, t=self._v, builtin=m.builtin.name, req=dict(req), site=site, read=read,
                                tol=self._next_tol)
            item.t_ns = self._stamp()
            self._next_tol = None
            self._items[item.n] = item
            self._pending.append(item)
            if read:
                self._push_all()          # the read waits for its value anyway: everything before it is in
            elif self._due(recording=True):
                self._flush()
        if not read:
            return None
        self._wait_for(item)
        self._settle()
        self._restart()
        return dict(item.reply or {})

    def _due(self, *, recording: bool = False) -> bool:
        """Whether the pending batch must go now: full, or its first command is close to the pod's clock."""
        if not self._pending:
            return False
        if len(self._pending) >= self._batch_max or push_items_bytes([i.wire() for i in self._pending]) > TL_PUSH_BYTES:
            return True
        ahead_us = self._epoch_us + self._pending[0].t_ns / 1000 - self.clock.pod_hi(_clock())
        rtt = self.clock.stats().get("accept_rtt_ms", 0.0) / 1000
        horizon = self.lead / 2
        if self._slots > 1 and self._bg is not None:
            # A 32-item ring at 1 kHz often has less than half the default
            # lead left. Sending each new item alone then burns the remaining
            # lead in USB round trips. Allow two heartbeat ticks for a partial
            # batch, in addition to the normal two round trips.
            horizon = min(horizon, 2 * HEARTBEAT_TICK_S + 2 * rtt)
            # Once a dense stream falls inside that horizon, flushing on
            # each append turns every remaining item into a USB round trip.
            # Let the heartbeat send a partial batch if recording pauses.
            # Reads and close force a flush. Keep short leads and sparse
            # commands on the immediate path.
            if recording and self.lead >= 4 * HEARTBEAT_TICK_S:
                first = self._pending[0]
                previous = self._items.get(first.n - 1)
                if (previous is not None and not previous.read and first.n > self._batch_max
                        and first.t_ns - previous.t_ns <= HEARTBEAT_TICK_S * 1e9):
                    return False
        return ahead_us / 1e6 < max(horizon, 2 * rtt)

    def _next_batch(self) -> List[TimelineItem]:
        batch: List[TimelineItem] = []
        for it in self._pending:
            if len(batch) >= self._batch_max:
                break
            if batch and push_items_bytes([i.wire() for i in batch + [it]]) > TL_PUSH_BYTES:
                break
            batch.append(it)
        return batch

    def _flush(self, force: bool = False) -> None:
        """Send what is pending. Over a pipelined connection up to :data:`PIPELINE` pushes are on the wire at
        once (the cloud: one), and the last ones may still be in flight on return (:meth:`_drain` waits for them). With every
        slot taken, a batch that is not full stays pending unless ``force``: the commands recorded meanwhile
        join it, and the heartbeat or the next command sends it when a reply frees a slot. Waiting for a slot
        for each command (bench #357) sent one command a push, a round trip for two commands, and a host behind
        the pod's clock never caught up."""
        with self._lock:
            while self._pending and self._state == "open":
                self._reap_done()
                batch = self._next_batch()
                if self._pusher is not None and len(self._inflight) >= self._slots:
                    if not force and len(batch) < self._batch_max:
                        return
                    self._reap_one()      # a full batch waits for a slot: the recording thread waits with it
                    continue
                self._make_room(len(batch))
                if self._state != "open":
                    break
                if self._pending[:len(batch)] != batch:
                    continue              # a reply in flight sent items back to pending: batch again
                del self._pending[:len(batch)]
                if self._pusher is None:
                    self._absorb_result(self._send_push(batch), batch)
                    continue
                # The pool takes work FIFO, but its threads can reach sendall in either order.
                if self._order_send is not None:
                    sent = threading.Event()
                    future = self._pusher.submit(self._ordered_push, batch, self._last_send, sent)
                    self._last_send = sent
                else:
                    future = self._pusher.submit(self._send_push, batch)
                self._inflight.append((future, batch))
                # A queued USB push blocks the next interactive request behind
                # the pod's planner. Apply backpressure at a full batch while
                # comfortably ahead. When catching up, keep both slots active.
                if self._usb_net and len(batch) == self._batch_max:
                    ahead_us = self._epoch_us + batch[0].t_ns / 1000 - self.clock.pod_hi(_clock())
                    if ahead_us > USB_REFILL_RESERVE_US:
                        self._drain()
            if self._state != "open":
                self._pending.clear()     # the pod stopped the timeline: nothing more goes out

    def _ordered_push(self, batch: List[TimelineItem], previous: Optional[threading.Event],
                      sent: threading.Event) -> Any:
        assert self._order_send is not None
        with self._order_send(previous, sent):
            return self._send_push(batch)

    def _send_push(self, batch: List[TimelineItem]) -> Any:
        """One push: its reply, or the firmware error it got (handled by :meth:`_absorb_result`)."""
        try:
            wire = self._push_wire if self._pusher is not None else self._wire
            return wire.push(self.run_id, [i.wire() for i in batch])
        except FirmwareError as exc:
            return exc

    def _reap_one(self) -> None:
        fut, batch = self._inflight.pop(0)
        self._absorb_result(fut.result(), batch)

    def _reap_done(self) -> None:
        """Take in the replies that are in, in order, without waiting."""
        while self._inflight and self._inflight[0][0].done():
            self._reap_one()

    def _push_all(self) -> None:
        """Send everything pending and take in every reply, again while replies send commands back (a gap)."""
        with self._lock:
            while True:
                self._flush(force=True)
                self._drain()
                if not self._pending or self._state != "open":
                    return

    def _drain(self) -> None:
        """Wait for every push in flight and take in its reply."""
        with self._lock:
            while self._inflight:
                self._reap_one()

    def _absorb_result(self, r: Any, batch: List[TimelineItem]) -> None:
        if isinstance(r, FirmwareError):
            name = error_name(r)
            if name == TL_STOPPED:
                self._state = "stopped"
                self._stop_reason = str(r.values.get("reason") or "") if isinstance(r.values, dict) else ""
                self._pending.clear()
                self._poll()
                return
            if name == TL_GAP and self._slots > 1 and self._gaps < 4 * PIPELINE:
                # Pipelined pushes can reach the pod out of order: the pod refused this one whole, so send it
                # again after the ones before it (_push_all).
                self._gaps += 1
                self._requeue(batch)
                return
            raise r
        self._gaps = 0
        self._sample(r)
        self._absorb_push(r, batch)
        if self._sent_upto < batch[0].n and self._state == "open":
            raise TimelineError(f"the pod took none of the commands {batch[0].n} to {batch[-1].n} "
                                f"(it answered acc {self._sent_upto})")
        # The pod took the items up to acc; the rest of the batch goes again (a push the pod already has is
        # ignored, so sending one twice is harmless).
        self._requeue([i for i in batch if i.n > self._sent_upto])

    def _requeue(self, items: List[TimelineItem]) -> None:
        if not items:
            return
        have = {i.n for i in self._pending}
        self._pending = sorted([i for i in items if i.n not in have] + self._pending, key=lambda i: i.n)

    def _make_room(self, count: int) -> None:
        """Wait until the pod's queue can take ``count`` more commands (they leave it when they run)."""
        while self._state == "open":
            end = self._sent_upto + count + sum(len(b) for _, b in self._inflight)
            if end <= self._done + self._depth:
                return
            # Each accepted push reports the remaining input slots. Reserve space for
            # unanswered pushes too. Limit this shortcut to one ring between polls so
            # a continuous stream still collects faults. Never infer execution from
            # free slots (a refused item consumes a number but no queue space).
            if end <= min(self._room_until, self._polled_at + self._depth):
                return
            if self._inflight:
                self._drain()             # their acc first, then count again
                continue
            target = self._items[end - self._depth]
            self._sleep_until(self.clock.host_when_passed(self._epoch_us + target.t_ns / 1000))
            self._poll()

    def _absorb_push(self, r: TimedReply, batch: List[TimelineItem]) -> None:
        d = r.data
        acc = d.get("acc")
        self._sent_upto = max(self._sent_upto, int(acc) if isinstance(acc, int) else batch[-1].n)
        free = d.get("free")
        if (self.report == "faults" and self._slots > 1 and type(acc) is int and acc == self._sent_upto
                and type(free) is int and 0 <= free <= self._depth):
            self._room_until = acc + free
        for ref in d.get("refused") or []:
            if not isinstance(ref, Mapping):
                continue
            n = int(ref.get("n") or 0)
            f = SequenceFault(category="step_error", message=str(ref.get("message") or ref.get("name") or "refused"),
                              step=n, line=self._items[n].site[1] if n in self._items else None,
                              code=str(ref.get("code") or ""), raw=dict(ref))
            self._add_fault(f)
        if d.get("state") == "stopped":
            self._state = "stopped"
            self._stop_reason = str(d.get("reason") or "")

    def _sample(self, r: TimedReply) -> None:
        self._last_contact = r.recv
        now = r.now_us
        if now is not None:
            self.clock.add(r.sent, r.recv, now)

    # -- reading back -------------------------------------------------------------------------

    def _poll(self) -> None:
        with self._lock:
            self._drain()
            while True:
                r = self._wire.poll(self.run_id, self._ack)
                self._sample(r)
                d = r.data
                self._done = max(self._done, int(d.get("done") or 0))
                for o in d.get("out") or []:
                    if not isinstance(o, Mapping):
                        continue
                    self._ack = max(self._ack, int(o.get("o") or 0))
                    item = self._items.get(int(o.get("n") or 0))
                    if item is None:
                        continue
                    item.outcome = dict(o)
                    if item.read and "data" in o:
                        item.reply = o["data"] if isinstance(o["data"], dict) else {"value": o["data"]}
                        # a bounded read's data is the value alone ({"mv","uv"}): its source is the request's
                        src = item.req.get("source")
                        if isinstance(src, str) and "source" not in item.reply and ("mv" in item.reply or "uv" in item.reply):
                            item.reply = {"source": src, **item.reply}
                for fd in d.get("faults") or []:
                    if isinstance(fd, Mapping):
                        self._ack = max(self._ack, int(fd.get("o") or 0))
                        self._add_fault(self._fault(fd))
                lost = d.get("lost")
                if isinstance(lost, int) and not isinstance(lost, bool) and lost > self._lost:
                    self._add_fault(SequenceFault(
                        category="timing", message=(
                            f"the pod dropped {lost - self._lost} step records and faults because they were not "
                            f"polled in time ({lost} in all): some late commands may be missing from the result; "
                            f"read a value or call tl.sync() more often, or use fewer commands between sync points")))
                    self._lost = lost
                if d.get("state") in ("stopped", "done") and self._state == "open":
                    self._state = "stopped"
                    self._stop_reason = str(d.get("reason") or "")
                if not d.get("more"):
                    self._polled_at = self._sent_upto
                    return

    def _fault(self, fd: Mapping[str, Any]) -> SequenceFault:
        """A fault from ``tl_poll``: of a command (``n``), or of the wrapper's own steps, a monitor or a task
        (``line`` in the wrapper, mapped to the user's file)."""
        n = fd.get("n")
        n = int(n) if isinstance(n, (int, float)) and not isinstance(n, bool) else None
        item = self._items.get(n) if n is not None else None
        msg = str(fd.get("message") or "")
        if fd.get("late_arrival") is True and not msg:
            msg = f"arrived {fd.get('late_us', '?')} us after its time and ran at once"
        step = n if n is not None else fd.get("step")
        f = SequenceFault(category=str(fd.get("cat") or "step_error"), message=msg,
                          step=step if isinstance(step, int) and not isinstance(step, bool) else None,
                          line=item.site[1] if item else None, code=str(fd.get("code") or ""),
                          guarantee_broken=fd.get("guarantee_broken") is True, raw=dict(fd))
        if item is None:
            self._map_line(f, fd.get("line"))
        if item is not None and f.category == "timing" and item.tol is not None:
            f.tol = item.tol
        return f

    def _map_line(self, f: SequenceFault, line: Any) -> None:
        """Point a fault of the wrapper program (finally, safe_state, a monitor, a task) at the user's line."""
        site = self._wrapper_sites.get(line) if isinstance(line, int) else None
        if site:
            f.raw["file"], f.raw["pod_line"] = site[0], line
            f.line = site[1]

    def _site_of(self, f: SequenceFault) -> Optional[Tuple[str, int]]:
        """The user's ``(file, line)`` of a fault: its command's call, or the wrapper line it came from."""
        if isinstance(f.raw.get("file"), str) and f.line:
            return f.raw["file"], f.line
        n = f.raw.get("n")
        item = self._items.get(n) if isinstance(n, int) else None
        return item.site if item is not None else None

    def _add_fault(self, f: SequenceFault) -> None:
        self._new_faults.append(f)
        self._all_faults.append(f)

    def _wait_for(self, item: TimelineItem) -> None:
        """Wait until the pod ran ``item`` and its outcome is here."""
        __tracebackhide__ = True
        due = self.clock.host_when_passed(self._epoch_us + item.t_ns / 1000)
        give_up = due + READ_GRACE_S + 10 * self.clock.stats().get("accept_rtt_ms", 0.0) / 1000
        # Poll from when the pod's clock most likely passed the read (its middle, not its lower bound): the value
        # is back up to a clock margin sooner, and the next command's stamp (the upper bound plus the lead) with it.
        self._sleep_until(due - self.clock.margin(due) / 1e6)
        pause = READ_POLL_CLOUD_S if self._cloud else READ_POLL_LOCAL_S
        while True:
            self._poll()
            if item.outcome is not None or self._done >= item.n:
                if item.reply is None and item.read and item.outcome is None:
                    raise TimelineError(f"the pod ran the read at {item.site[0]}:{item.site[1]} but sent no value")
                return
            if self._state != "open":
                return
            if _clock() > give_up:
                raise TimelineError(f"the pod did not run the read at {item.site[0]}:{item.site[1]} within "
                                    f"{READ_GRACE_S:g} s of its time")
            _sleep(pause)

    def _sleep_until(self, host: float) -> None:
        left = host - _clock()
        if left > 0:
            _sleep(left)

    # -- sync points ----------------------------------------------------------------------------

    def sync(self) -> None:
        """A sync point without a read: send what is queued, wait until the pod ran it, raise the faults so
        far (as the fault policy says), and go on from the pod's clock plus the lead."""
        __tracebackhide__ = True
        self._raise_background()
        if self._state == "new":
            return
        self._push_all()
        last = self._items.get(self._n)
        if last is not None and self._state == "open":
            self._wait_until_ran(last)
        self._settle()
        if self._state == "open":
            self._restart()

    def _wait_until_ran(self, item: TimelineItem) -> None:
        due = self.clock.host_when_passed(self._epoch_us + item.t_ns / 1000)
        give_up = due + READ_GRACE_S
        self._sleep_until(due)
        pause = READ_POLL_CLOUD_S if self._cloud else READ_POLL_LOCAL_S
        while True:
            self._poll()
            if self._done >= item.n or self._state != "open":
                return
            if _clock() > give_up:
                raise TimelineError(f"the pod did not run the command at {item.site[0]}:{item.site[1]} within "
                                    f"{READ_GRACE_S:g} s of its time")
            _sleep(pause)

    def _settle(self) -> None:
        """Apply the fault policy to the faults since the last sync point: warn, or stop and raise."""
        __tracebackhide__ = True
        with self._lock:
            self._drain()
            faults, self._new_faults = self._new_faults, []
        failing: List[SequenceFault] = []
        for f in faults:
            a = self._resolver.resolve(f)
            site = self._site_of(f)
            if a.kind in ("fail", "retry"):
                failing.append(f)
            elif a.kind == "warn":
                msg = BenchPodFaultWarning(f"timeline fault (warn): {f}")
                if site:
                    warnings.warn_explicit(msg, BenchPodFaultWarning, site[0], site[1])
                else:
                    warnings.warn(msg, stacklevel=4)
        if failing:
            if self._state in ("open", "stopped"):
                self._abandon()             # a stopped timeline: read its result (safe_state, monitors)
            if self.result is None or self._state != "closed":
                self.result = self._build_result(status="failed", doc=self._doc)
            bench = any(f.owner == "bench" for f in failing)
            self.result.verdict = "error" if bench else "failed"
            lines = [f"timeline {self.result.verdict}: " + ("a bench fault" if bench else "the device under test")
                     + f" ({len(failing)} fault{'s' if len(failing) != 1 else ''})"]
            for f in failing:
                site = self._site_of(f)
                at = f"{site[0]}:{site[1]}: " if site else ""
                lines.append(f"  {at}{f}  [{f.owner}, {f.action} from {f.level}]")
            raise (SequenceBenchError if bench else SequenceFaultError)("\n".join(lines), self.result, failing)
        if self._state == "stopped" and not self._pending:
            raise TimelineError(f"the pod stopped the timeline ({self._stop_reason or 'no reason given'}); "
                                f"its finally ran")

    # -- closing ------------------------------------------------------------------------------

    def _finish(self) -> None:
        __tracebackhide__ = True
        self._raise_background()
        if self._state == "open":
            self._push_all()
        self._stop_pusher()
        last = self._items.get(self._n)
        self._stop_heartbeat()
        doc: Dict[str, Any] = {}
        if self._state == "open":
            self._wire.close(self.run_id, drain=True)
            if last is not None:
                self._sleep_until(self.clock.host_when_passed(self._epoch_us + last.t_ns / 1000))
        doc = self._doc = self._end_run()
        self._poll_quietly()
        self.result = self._build_result(status=str(doc.get("status") or "done"), doc=doc)
        if doc:
            run = SequenceResult.from_json(doc, source=self._source)
            for f in run.faults:
                self._map_line(f, f.line)
                self._add_fault(f)
                self.result.faults.append(f)
        self._settle()
        if self.result is not None and self.result.verdict == "passed" and self.result.status not in ("done", ""):
            self.result.verdict = "inconclusive"
            from .faults import stop_reason

            self.result.verdict_reason = (stop_reason(self.result)
                                          or f"the timeline ended {self.result.status} with no failing fault")
            warnings.warn(BenchPodFaultWarning(f"timeline inconclusive: {self.result.verdict_reason}"), stacklevel=4)

    def _end_run(self) -> Dict[str, Any]:
        """Wait for the run (finally) to end and read its result; {} when it cannot be read."""
        seq = SequenceWire(_Direct(self))
        give_up = _clock() + CLOSE_GRACE_S + 10 * self.clock.stats().get("accept_rtt_ms", 0.0) / 1000
        pause = READ_POLL_CLOUD_S if self._cloud else READ_POLL_LOCAL_S
        while True:
            st = seq.status(self.run_id)
            if st.get("done"):
                break
            if _clock() > give_up:
                raise TimelineError(f"the pod did not finish the timeline (run {self.run_id}) within "
                                    f"{CLOSE_GRACE_S:g} s of its last command")
            _sleep(pause)
        self._state = "closed"
        try:
            return seq.read_result(self.run_id)
        except BenchPodError:
            return {}

    def _poll_quietly(self) -> None:
        try:
            self._poll()
        except BenchPodError:
            pass

    def _abandon(self) -> None:
        """Stop the timeline now (an exception in the block, or a failing fault): the pod drops what is
        queued and runs finally. Never raises."""
        self._stop_heartbeat()
        try:
            self._pending.clear()
            self._stop_pusher()
            if self._state == "open":
                self._wire.close(self.run_id, drain=False)
                self._state = "stopped"
            self._doc = self._end_run()
            self._poll_quietly()
        except BaseException:
            pass

    def _stop_pusher(self) -> None:
        """Wait for the pushes in flight (their replies are dropped unless :meth:`_drain` took them) and end the
        pusher threads."""
        pusher, self._pusher = self._pusher, None
        self._inflight = []
        if pusher is not None:
            pusher.shutdown(wait=True)

    def _build_result(self, *, status: str, doc: Optional[Mapping[str, Any]] = None) -> TimelineResult:
        steps: List[SequenceStep] = []
        for n in sorted(self._items):
            it = self._items[n]
            o = it.outcome
            if o is None:
                continue
            issued, late = o.get("issued_ns"), o.get("late_ns")
            num = (int, float)
            steps.append(SequenceStep(
                i=n, line=it.site[1], cmd=it.builtin, section="body", planned=it.t,
                started=(issued - self._t0_ns) / 1e9 if isinstance(issued, num) else None,
                late=late / 1e9 if isinstance(late, num) else None, ok=o.get("ok", True) is not False,
                value=it.reply, level=str(o.get("level") or ""), late_ns=int(late) if isinstance(late, num) else None))
        run: Optional[SequenceResult] = None
        if doc:
            run = SequenceResult.from_json(doc, source=self._source)
            for s in run.steps:
                # The wrapper's steps: safe_state and finally, and with a guard its tasks' steps (in the body).
                if s.section != "body" or self._guard is not None:
                    site = self._wrapper_sites.get(s.line)
                    if site:
                        s.line = site[1]
                    steps.append(s)
            for m in run.monitors:
                site = self._wrapper_sites.get(m.line) if isinstance(m.line, int) else None
                if site:
                    m.line = site[1]
            for t in run.tasks:
                site = self._wrapper_sites.get(t.line)
                if site:
                    t.line = site[1]
        r = TimelineResult(
            status=status, steps=steps, faults=list(self._all_faults), source=self._source, run_id=self.run_id,
            items=self._n, records_lost=self._lost, late_arrivals=sum(1 for f in self._all_faults if f.raw.get("late_arrival") is True),
            lead=self.lead, clock=ClockModel.from_stats(self.clock.stats(_clock())) if self.clock.fitted else ClockModel(),
            sites={n: it.site for n, it in self._items.items()})
        if run is not None:
            r.monitors, r.safe_state, r.link, r.max_duration = run.monitors, run.safe_state, run.link, run.max_duration
            r.tasks = run.tasks
        return r

    # -- the heartbeat ------------------------------------------------------------------------

    def _start_heartbeat(self) -> None:
        if not self._heartbeat_on or self._bg is not None:
            return
        self._bg_stop.clear()
        self._bg = threading.Thread(target=self._heartbeat, name="benchpod-timeline", daemon=True)
        self._bg.start()

    def _stop_heartbeat(self) -> None:
        bg, self._bg = self._bg, None
        if bg is not None:
            self._bg_stop.set()
            if bg is not threading.current_thread():
                bg.join(timeout=2.0)

    def _heartbeat(self) -> None:
        """Send a due batch, and poll the pod when nothing went out for a while: the poll is a clock sample
        and keeps the run's link check fed."""
        quiet = min(self._link_s / 4, HEARTBEAT_MAX_S)
        while not self._bg_stop.wait(HEARTBEAT_TICK_S):
            try:
                if not self._lock.acquire(timeout=0.05):
                    continue                     # the test's thread is sending or polling: that feeds the link
                try:
                    if self._state != "open":
                        return
                    if self._due():
                        self._flush()
                    elif _clock() - self._last_contact > quiet:
                        self._poll()
                finally:
                    self._lock.release()
            except BaseException as exc:         # raised in the test's thread at its next call
                self._bg_error = exc
                return

    def _raise_background(self) -> None:
        err, self._bg_error = self._bg_error, None
        if err is not None:
            raise err
