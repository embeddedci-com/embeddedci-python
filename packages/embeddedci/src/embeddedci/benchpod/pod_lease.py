"""The pod's own lease, on the LAN and the USB network (feature ``lease``).

A pod with the ``lease`` feature keeps one lease in RAM: an id, a holder label, a purpose and a
deadline. While it is held, only its owners may drive the pod; everyone else gets light reads and
``BP0025``. ``lease_acquire`` takes it; every request the TCP transport sends afterwards carries
``"lease":"<id>"`` (``TcpTransport._encode``), which makes that command an owner's without
extending the deadline. A heartbeat renews the lease.

``BENCHPOD_LEASE`` (set by ``benchpod ci`` for the processes it starts) joins the runner's lease
instead: one ``lease_acquire`` with that id to check it, then the same tagging; never renewed nor
released by this process.

When the lease is stopped from the web app the pod answers ``BP0026`` to anything carrying its id:
the session raises :class:`~embeddedci.benchpod.errors.PodLeaseLostError` once, stops tagging and
renewing, and never takes the lease again.

A process that ends without calling ``close()`` releases its leases at exit (``atexit``, and on
SIGTERM when nothing else handles it), so the next client does not wait for the TTL.

Several :class:`~embeddedci.benchpod.BenchPod` objects of one process on the same pod share one
lease (a test opening its own pod next to the session's), so they never wait for each other.
"""

from __future__ import annotations

import _thread
import atexit
import getpass
import logging
import os
import signal
import socket
import threading
import time
import uuid
from typing import Any, Dict, Mapping, Optional

from .errors import FirmwareError, PodLeasedError, PodLeaseLostError, UnsupportedFeatureError
from .protocol import encode_request, parse_reply, raise_for_status

_log = logging.getLogger("embeddedci.benchpod")

#: The runner's lease id: join it, never renew or release it.
LEASE_ENV = "BENCHPOD_LEASE"
DEFAULT_POD_LEASE_TTL = 120
#: Renew this often (TTL 120 s: three chances before it runs out).
HEARTBEAT_S = 40.0
#: How often a busy pod is asked again.
POLL_S = 2.0
HOLDER_MAX = 40
PURPOSE_MAX = 64
#: Longest an exit-time release may take per lease (connect + reply), and for the heartbeat join.
EXIT_RELEASE_TIMEOUT_S = 1.0
#: Longest a SIGTERM waits for the leases to be released before the process ends anyway.
SIGTERM_RELEASE_TIMEOUT_S = 5.0

_registry: Dict[str, "PodLease"] = {}
_registry_lock = threading.Lock()


def default_holder() -> str:
    """``SDK: <user>`` (else ``SDK: <host>``), at most 40 characters."""
    who = ""
    try:
        who = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name on this system
        who = ""
    if not who:
        try:
            who = socket.gethostname()
        except OSError:
            who = ""
    return f"SDK: {who or 'unknown'}"[:HOLDER_MAX]


def default_purpose(explicit: Optional[str] = None) -> str:
    """``explicit``, else the suite of the test run being recorded, else ``sdk``."""
    if explicit:
        return explicit[:PURPOSE_MAX]
    try:
        from .runs.active import active_run

        run = active_run()
        suite = getattr(run, "suite", "") if run is not None else ""
    except Exception:  # noqa: BLE001
        suite = ""
    return (suite or "sdk")[:PURPOSE_MAX]


def _lease_view(data: Any) -> Dict[str, Any]:
    if isinstance(data, Mapping):
        inner = data.get("lease")
        if isinstance(inner, Mapping):
            return dict(inner)
        return dict(data)
    return {}


def _busy_text(holder: str, purpose: str, left_s: Optional[int]) -> str:
    left = f", {left_s} s left" if left_s is not None else ""
    return f"{holder or 'someone'} holds this pod ({purpose or 'no purpose given'}{left})"


class PodLease:
    """One lease on one pod, shared by every transport of this process that talks to it."""

    def __init__(self, key: str, *, lease_id: str, holder: str, purpose: str, ttl_s: int,
                 joined: bool) -> None:
        self.key = key
        self.lease_id = lease_id
        self.holder = holder[:HOLDER_MAX]
        self.purpose = purpose[:PURPOSE_MAX]
        self.ttl_s = max(10, min(1800, int(ttl_s)))
        #: Joined the runner's lease (``BENCHPOD_LEASE``): no heartbeat, no release.
        self.joined = joined
        #: Stopped from the web app or the cloud (BP0026): requests no longer carry it.
        self.lost = False
        self.lost_by = ""
        #: A loss the heartbeat saw, raised by the session's next command (once).
        self.pending_lost: Optional[PodLeaseLostError] = None
        self.held = False
        self.left_s: Optional[int] = None
        self._users = 0
        self._transport: Any = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return self.held and not self.lost

    def _request(self) -> Dict[str, Any]:
        return {"cmd": "lease_acquire", "id": self.lease_id, "holder": self.holder,
                "purpose": self.purpose, "ttl_s": self.ttl_s}

    def _check(self, reply: Any, cmd: str = "lease_acquire") -> Dict[str, Any]:
        try:
            raise_for_status(reply, cmd=cmd)
        except PodLeaseLostError as exc:
            self._mark_lost(exc.by)
            raise
        view = _lease_view(reply.data)
        left = view.get("left_s")
        if isinstance(left, int):
            self.left_s = left
        return view

    def _mark_lost(self, by: str) -> bool:
        """End the lease after ``BP0026``. True the first time."""
        with self._lock:
            if self.lost:
                return False
            self.lost = True
            self.lost_by = by
        self._stop.set()
        _log.warning("the pod lease %s was stopped by %s; this session goes on without a lease",
                     self.lease_id, by or "someone")
        try:
            from .runs.active import active_run

            run = active_run()
            if run is not None:
                run.lease_lost(by)
                if self.joined:
                    # The runner's lease (benchpod ci) was stopped: the whole run ends.
                    run.request_stop(f"run stopped by {by or 'someone'}: the pod's lease was stopped")
        except Exception:  # noqa: BLE001 - never fail the session over the run record
            pass
        return True

    def lost_by_error(self, exc: BaseException) -> None:
        """A command got ``BP0026``: the caller raises ``exc``; nothing is raised again later."""
        self._mark_lost(str(getattr(exc, "by", "") or ""))
        self.pending_lost = None

    def take_pending_loss(self) -> Optional[PodLeaseLostError]:
        """The loss the heartbeat saw, if the session has not been told yet (then cleared)."""
        with self._lock:
            exc, self.pending_lost = self.pending_lost, None
        return exc

    # -- acquire, heartbeat, release -------------------------------------------------------------

    def _command(self, req: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        """One ``lease_*`` command on its own connection."""
        transport = self._transport
        if timeout is None:
            sock = transport._dial(transport.timeout)
        else:
            # Short budget (exit time): the connect retries for ``dial_timeout`` otherwise.
            dial = transport.dial_timeout
            transport.dial_timeout = min(dial, timeout)
            try:
                sock = transport._dial(timeout)
            finally:
                transport.dial_timeout = dial
        try:
            sock.sendall(encode_request(req))
            reply = parse_reply(transport._recv_line_exact(sock))
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return reply

    def acquire(self, transport: Any, *, wait: float) -> None:
        """Take (or join) the lease, waiting up to ``wait`` seconds while someone else holds it."""
        self._transport = transport
        deadline = time.monotonic() + max(0.0, wait)
        warned = False
        while True:
            try:
                self._check(self._command(self._request()))
                break
            except PodLeasedError as exc:
                if time.monotonic() + POLL_S > deadline:
                    raise PodLeasedError(
                        f"busy: {_busy_text(exc.holder, exc.purpose, exc.left_s)}; waited "
                        f"{wait:.0f} s for it to free. Wait longer (lease_wait, or "
                        "--benchpod-lease-wait under pytest) or try again when it is done.",
                        cmd="lease_acquire", holder=exc.holder, purpose=exc.purpose,
                        left_s=exc.left_s) from None
                if not warned:
                    _log.warning("embeddedci: the pod is busy (%s); waiting for it to free",
                                 _busy_text(exc.holder, exc.purpose, exc.left_s))
                    warned = True
                time.sleep(POLL_S)
        self.held = True
        if not self.joined:
            self._start_heartbeat()

    def _start_heartbeat(self) -> None:
        def loop() -> None:
            from .runs.recorder import suppressed

            while not self._stop.wait(HEARTBEAT_S):
                try:
                    with suppressed():
                        self._renew()
                except Exception as exc:  # noqa: BLE001 - transient; try again next tick
                    _log.debug("pod lease renew failed: %s", exc)
                if self.lost:
                    return

        self._thread = threading.Thread(target=loop, name="benchpod-pod-lease", daemon=True)
        self._thread.start()

    def _renew(self) -> None:
        reply = self._command({"cmd": "lease_renew", "id": self.lease_id, "ttl_s": self.ttl_s})
        try:
            self._check(reply, "lease_renew")
        except PodLeaseLostError as exc:
            self.pending_lost = exc        # the session's next command raises it
        except PodLeasedError as exc:
            # It ran out and someone else took it: nothing to renew any more.
            if self._mark_lost(exc.holder):
                self.pending_lost = PodLeaseLostError(
                    f"lease lost: it ran out and {exc.holder or 'someone else'} holds the pod now",
                    cmd="lease_renew", by=exc.holder)
        except FirmwareError as exc:
            if getattr(exc, "code", "") != "BP0027":
                raise
            # Nothing held (it ran out, or the pod restarted): take it again. A stopped lease
            # answers BP0026 instead, and is never taken again.
            try:
                self._check(self._command(self._request()))
            except PodLeaseLostError as lost:
                self.pending_lost = lost

    def release(self, timeout: Optional[float] = None) -> None:
        """Stop the heartbeat and free the lease (not a joined one). Never raises.
        ``timeout`` (seconds) caps the heartbeat join and the release command."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0 if timeout is None else timeout)
            self._thread = None
        if self.held and not self.joined and not self.lost and self._transport is not None:
            try:
                self._command({"cmd": "lease_release", "id": self.lease_id}, timeout)
            except Exception as exc:  # noqa: BLE001 - best effort; it runs out on its own
                _log.debug("pod lease release failed: %s", exc)
        self.held = False


def release_all_at_exit() -> None:
    """Release every lease this process still holds (not joined ones). Quick and never raises:
    a dead transport or an unplugged pod costs at most ``EXIT_RELEASE_TIMEOUT_S`` per lease."""
    # The lock may stay taken: open_pod_lease holds it while it waits for a busy pod, and a SIGTERM
    # may have interrupted exactly that. The process is ending, so go on without it.
    locked = _registry_lock.acquire(timeout=0.2)
    try:
        leases = list(_registry.values())
        _registry.clear()
    except Exception:  # noqa: BLE001
        return
    finally:
        if locked:
            _registry_lock.release()
    for lease in leases:
        try:
            if lease.active and not lease.joined:
                lease.release(timeout=EXIT_RELEASE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - never hang or fail interpreter exit
            _log.debug("pod lease release at exit failed: %s", exc)


_exit_hooks_installed = False


def _on_sigterm(signum: int, frame: Any) -> None:
    # This runs in the main thread, on top of whatever it was doing, so a lock that code holds
    # can never be freed while we wait for it here. Release from another thread and wait a limited
    # time. (_thread, not threading: Thread.start() takes locks of its own.)
    done = _thread.allocate_lock()
    done.acquire()

    def release() -> None:
        try:
            release_all_at_exit()
        finally:
            done.release()

    try:
        _thread.start_new_thread(release, ())
        done.acquire(timeout=SIGTERM_RELEASE_TIMEOUT_S)
    except RuntimeError:                # no thread to be had: the lease runs out on its own
        pass
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)       # die of SIGTERM as before, so the exit status is unchanged


def _install_exit_hooks() -> None:
    """Once per process: the atexit release, and a SIGTERM release when SIGTERM still has its
    default action (a handler the application installed is never replaced)."""
    global _exit_hooks_installed
    if _exit_hooks_installed:
        return
    _exit_hooks_installed = True
    atexit.register(release_all_at_exit)
    try:
        if (threading.current_thread() is threading.main_thread()
                and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL):
            signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError, AttributeError):
        pass


def lease_key(transport: Any) -> str:
    return str(getattr(transport, "addr", "") or id(transport))


def open_pod_lease(transport: Any, *, supported: Optional[bool], purpose: Optional[str], ttl_s: int,
                   wait: float) -> Optional[PodLease]:
    """The lease a new BenchPod session on ``transport`` holds, or None.

    Without the ``lease`` feature: None (and one warning when ``BENCHPOD_LEASE`` asked to join
    one). ``supported`` None means the capabilities could not be read: None, and a warning that
    the lease state is unknown instead of a claim that the pod has no lease support. A lease this process already holds on the same pod is shared; else
    ``BENCHPOD_LEASE``'s id is joined, else a new ``L-<uuid4>`` lease is taken."""
    env_id = os.environ.get(LEASE_ENV, "").strip()
    if supported is None:
        if env_id:
            _log.warning("%s is set but the pod's capabilities could not be read, so it is unknown "
                         "whether this pod supports a lease: running without the lease", LEASE_ENV)
        return None
    if not supported:
        if env_id:
            _log.warning("%s is set but this pod has no lease support (feature 'lease'): "
                         "running without the lease", LEASE_ENV)
        return None
    key = lease_key(transport)
    with _registry_lock:
        lease = _registry.get(key)
        if lease is not None and lease.active:
            lease._users += 1
            transport.pod_lease = lease
            return lease
        lease = PodLease(key, lease_id=env_id or f"L-{uuid.uuid4()}", holder=default_holder(),
                         purpose=default_purpose(purpose), ttl_s=ttl_s, joined=bool(env_id))
        try:
            lease.acquire(transport, wait=wait)
        except UnsupportedFeatureError:
            # The table said yes, the pod does not know the command (another firmware build).
            if env_id:
                _log.warning("%s is set but this pod does not take a lease: running without it",
                             LEASE_ENV)
            return None
        lease._users = 1
        _registry[key] = lease
        if not lease.joined:
            _install_exit_hooks()
        transport.pod_lease = lease
        return lease


def close_pod_lease(transport: Any, lease: Optional[PodLease]) -> None:
    """End one BenchPod session's use of ``lease``; the last one releases it."""
    if lease is None:
        return
    if getattr(transport, "pod_lease", None) is lease:
        transport.pod_lease = None
    with _registry_lock:
        lease._users -= 1
        if lease._users > 0:
            return
        if _registry.get(lease.key) is lease:
            del _registry[lease.key]
    lease.release()
