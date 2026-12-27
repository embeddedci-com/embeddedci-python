"""Client for the embeddedci device lease — serialize cloud access to a shared BenchPod.

A physical BenchPod can be driven by only one consumer at a time (a CI run, the web UI, another
repo). Before driving a device over the cloud the client takes a short, renewable *lease*; another
run that finds the device busy waits for it to free rather than colliding. The lease is held for the
whole :class:`~embeddedci.benchpod.client.BenchPod` session: acquired on connect, renewed by a
background heartbeat, released on close (or it simply expires if the process dies).

An acquire the server may have granted without the client seeing the reply (a timeout, a dropped
connection, a 5xx) is asked again with the same lease id: the server's acquire is idempotent per
id, so the retry returns that lease instead of finding the device busy with it. When acquiring
gives up after such a failure, the id is released anyway, so a grant the client never saw does not
lock the device until its TTL runs out.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from embeddedci import _http
import uuid
import warnings
from typing import Callable, Optional, Tuple
from urllib.parse import quote

from .cloud_auth import USER_AGENT
from .errors import CloudAuthError, ConnectionConfigError, DeviceBusyError

# Server defaults: lease TTL 120s. Heartbeat at ~TTL/3 keeps it alive through long flashes.
DEFAULT_LEASE_TTL = 120
DEFAULT_LEASE_WAIT = 600.0  # how long to wait for a busy device before giving up
_LEASE_HTTP_TIMEOUT = 15.0


class _LeaseUnsupported(Exception):
    """The server has no lease endpoint (older deploy). The client degrades to running unlocked."""


class _LeaseUnanswered(CloudAuthError):
    """No usable answer to a lease request (a timeout, a connection error, an HTTP 5xx): the
    server may have carried it out. Safe to repeat with the same lease id."""


def _default_run_label() -> str:
    """A human label identifying this run in 'device busy' messages: the GitHub run when in Actions,
    else host:pid."""
    run_id = os.environ.get("GITHUB_RUN_ID")
    if run_id:
        parts = [run_id]
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
        if attempt:
            parts.append(f"a{attempt}")
        job = os.environ.get("GITHUB_JOB")
        if job:
            parts.append(job)
        return "-".join(parts)
    try:
        import socket

        return f"{socket.gethostname()}:{os.getpid()}"
    except Exception:  # pragma: no cover - hostname lookup is best-effort
        return f"pid{os.getpid()}"


class DeviceLease:
    """Holds an exclusive lease on a named cloud BenchPod for the duration of a session."""

    def __init__(
        self,
        *,
        api_base: str,
        token_provider: Callable[[], str],
        device_name: str,
        ttl_seconds: int = DEFAULT_LEASE_TTL,
        run_label: Optional[str] = None,
        invalidate_token: Optional[Callable[[], bool]] = None,
        lease_id: Optional[str] = None,
        joined: bool = False,
    ) -> None:
        """``lease_id``: use this id instead of a new one (``BENCHPOD_LEASE``: the server's acquire
        is idempotent for the same id, so a child process joins its runner's lease). ``joined``:
        the lease belongs to someone else (the runner); never renew or release it."""
        self._api_base = api_base.rstrip("/")
        self._token_provider = token_provider
        # Drops a token the server rejected (HTTP 401) so the provider mints a fresh one.
        self._invalidate_token = invalidate_token
        self._device = device_name
        self._ttl = max(15, int(ttl_seconds))
        self._run_label = run_label or _default_run_label()
        self._lease_id = lease_id or "lease-" + uuid.uuid4().hex
        self._joined = joined
        self._held = False
        #: An acquire went unanswered: the server may hold the lease for this id.
        self._maybe_granted = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def lease_id(self) -> str:
        return self._lease_id

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self, *, wait_timeout: float = DEFAULT_LEASE_WAIT, poll_interval: float = 5.0) -> None:
        """Acquire the lease, waiting (polling) until the device frees or ``wait_timeout`` elapses.

        Raises :class:`DeviceBusyError` if it does not free in time.
        """
        deadline = time.monotonic() + max(0.0, wait_timeout)
        warned = False
        retried = False
        while True:
            try:
                holder, _ = self._post("lease")
            except _LeaseUnanswered:
                self._maybe_granted = True
                # Ask again with the same id (at least once, else until the wait runs out).
                if retried and time.monotonic() + poll_interval > deadline:
                    self._release_unseen()
                    raise
                retried = True
                time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
                continue
            except _LeaseUnsupported:
                warnings.warn(
                    "embeddedci: server does not support device leases; running without a lock "
                    "(update the server to serialize concurrent runs).",
                    stacklevel=2,
                )
                self._release_unseen()
                return
            except BaseException:
                self._release_unseen()
                raise
            if holder is None:
                self._held = True
                self._maybe_granted = False
                if not self._joined:
                    self._start_heartbeat()
                return
            if time.monotonic() >= deadline:
                self._release_unseen()
                raise DeviceBusyError(
                    f"BenchPod {self._device!r} is in use by {holder}; waited {wait_timeout:.0f}s "
                    "for it to free. Wait longer (lease_wait, or --benchpod-lease-wait under "
                    "pytest), try again later, or stagger your runs."
                )
            if not warned:
                warnings.warn(
                    f"embeddedci: BenchPod {self._device!r} is busy ({holder}); waiting for it to free…",
                    stacklevel=2,
                )
                warned = True
            time.sleep(poll_interval)

    def release(self) -> None:
        """Release the lease and stop the heartbeat. Safe to call more than once."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if (self._held or self._maybe_granted) and not self._joined:
            try:
                self._post("lease/release")
            except (CloudAuthError, ConnectionConfigError):
                pass  # best-effort; the lease will expire on its own
        self._held = False
        self._maybe_granted = False

    def _release_unseen(self) -> None:
        """Acquiring failed after an unanswered request: free the grant the client may not have
        seen. Never raises."""
        if not self._maybe_granted:
            return
        try:
            self.release()
        except Exception:  # noqa: BLE001 - best effort; it runs out on its own
            self._maybe_granted = False

    # -- internals ---------------------------------------------------------------

    def _start_heartbeat(self) -> None:
        interval = max(10.0, self._ttl / 3.0)

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    holder, _ = self._post("lease/renew")
                except (CloudAuthError, ConnectionConfigError):
                    continue  # transient; try again next tick
                if holder is not None:
                    warnings.warn(
                        f"embeddedci: lost the lease on {self._device!r} (now held by {holder}); "
                        "another consumer may interfere.",
                        stacklevel=2,
                    )
                    self._held = False
                    return

        self._thread = threading.Thread(target=loop, name="benchpod-lease", daemon=True)
        self._thread.start()

    def _post(self, path: str, *, renewed: bool = False) -> Tuple[Optional[str], Optional[dict]]:
        """POST to /api/cloud/devices/<path>. Returns (None, payload) on success, or
        (holder, None) when the device is busy (HTTP 409). Raises ConnectionConfigError when the
        server has no such device, CloudAuthError on other failures."""
        url = f"{self._api_base}/api/cloud/devices/{path}?device={quote(self._device, safe='')}"
        body = json.dumps(
            {"lease_id": self._lease_id, "run_label": self._run_label, "ttl_seconds": self._ttl}
        ).encode("utf-8")
        request = urllib.request.Request(url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Authorization", f"Bearer {self._token_provider()}")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        try:
            with _http.urlopen(request, timeout=_LEASE_HTTP_TIMEOUT) as resp:
                return None, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code == 409:
                holder = "another run"
                try:
                    busy = json.loads(detail)
                    holder = busy.get("holder") or holder
                    if busy.get("expires_at"):
                        holder += f" (its lease runs until {busy['expires_at']} unless renewed)"
                except Exception:
                    pass
                return holder, None
            if exc.code == 401 and not renewed and self._invalidate_token and self._invalidate_token():
                return self._post(path, renewed=True)
            if exc.code == 404:
                # A JSON error is the server answering for the device; a bare 404 is an older
                # server without the lease route.
                try:
                    msg = json.loads(detail).get("error")
                except Exception:
                    msg = None
                if msg:
                    raise ConnectionConfigError(
                        f"no cloud BenchPod named {self._device!r} in this organization ({msg}); "
                        "list the devices to see the names") from exc
                raise _LeaseUnsupported() from exc
            if exc.code in (405, 501):
                raise _LeaseUnsupported() from exc
            if exc.code >= 500:
                raise _LeaseUnanswered(f"device lease {path} failed (HTTP {exc.code}): {detail}") from exc
            raise CloudAuthError(f"device lease {path} failed (HTTP {exc.code}): {detail}") from exc
        except Exception as exc:
            # A timeout or a dropped connection: the request may have reached the server.
            raise _LeaseUnanswered(f"device lease {path} failed: {exc}") from exc
