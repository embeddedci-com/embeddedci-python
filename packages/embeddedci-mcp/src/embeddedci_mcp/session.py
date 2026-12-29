"""The process-wide BenchPod connection and the state MCP tool calls share.

The MCP server process is long-lived, but each tool invocation is independent. :class:`Session`
holds the connected :class:`~embeddedci.benchpod.BenchPod` plus what lives across calls: an open
UART session, an open CAN bus, a running power profile, and the last ADC/LA captures (so decoding
or saving does not need a second capture).

``lock`` serialises device access: tools run on worker threads, and two tool calls must never
interleave commands on the pod.

The pod is shared and ``connect`` holds an exclusive lease: the server's over the cloud, the pod's
own on the LAN and USB network (feature ``lease``). An agent chat can sit idle for hours, so after
``idle_timeout`` seconds without a tool call the session closes a leased connection (releasing the
lease) and transparently reconnects on the next call.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional, Tuple

from embeddedci.benchpod import (
    BenchPod,
    CanBus,
    Capture,
    I2CMaster,
    LaCapture,
    PowerProfileSession,
    UartSession,
)
from embeddedci.benchpod.client import API_BASE_ENV, API_KEY_ENV
from embeddedci.benchpod.cloud_auth import DEFAULT_API_BASE
from embeddedci.benchpod import connection as _connection
from embeddedci.benchpod.connection import CLOUD_PREFIX, DISCOVER_KEYWORDS, ENV_VAR, _is_device_path
from embeddedci.benchpod.errors import BenchPodError, ConnectionConfigError

from . import cli_login
from . import models as m


class NotConnectedError(BenchPodError):
    """A tool needs the device but ``connect`` was never called."""


class SessionStateError(BenchPodError):
    """A tool needs a session (UART, CAN, a previous capture) that is not open."""


def connection_kind(connection: str) -> str:
    """Classify a connection string without resolving it (no mDNS lookup)."""
    s = connection.strip()
    if s.lower().startswith(CLOUD_PREFIX):
        return "embeddedci"
    if s.lower() in ("usb", "serial") or s.lower().startswith("usb:") or _is_device_path(s):
        return "serial"
    if s.lower() in DISCOVER_KEYWORDS:
        return "discover"
    return "tcp"


def transport_kind(connection: str, pod: Any) -> str:
    """:func:`connection_kind`, except ``"usb_net"`` when a USB connection (``usb`` or
    ``usb:<name>``) resolved to the pod's USB network adapter (firmware 3.9.0+) rather than its
    console."""
    kind = connection_kind(connection)
    transport = getattr(pod, "transport", None)
    if kind == "serial" and (getattr(transport, "usb_net", False) is True or getattr(transport, "usb_console", "")):
        return "usb_net"
    if kind == "serial" and getattr(transport, "usb_lan_fallback", ""):
        return "tcp"  # USB networking off or down: the pod's Ethernet or Wi-Fi address
    return kind


def cloud_user_token(connection: str) -> Optional[Callable[[], str]]:
    """The `benchpod login` session, without BENCHPOD_API_KEY and outside GitHub Actions (which uses
    OIDC). For a cloud connection the SDK exchanges it for a device session token; for a LAN or USB
    pod (only when a login exists) the SDK reads the pod's stored wiring profile with it, so the
    `wiring` tool shows what the web UI's Wiring tab shows."""
    if os.environ.get(API_KEY_ENV) or os.environ.get("GITHUB_ACTIONS") == "true":
        return None
    if connection_kind(connection) != "embeddedci" and not cli_login.token_path().is_file():
        return None
    base = os.environ.get(API_BASE_ENV) or DEFAULT_API_BASE
    return lambda: cli_login.access_token(base)


def saved_connection() -> Optional[str]:
    """The default connection `benchpod-cli` saved (`benchpod set-connection`), or None. Needs an
    SDK that reads it (embeddedci 2.10); older ones have none."""
    try:
        from embeddedci.benchpod.cli_config import saved_connection as _saved
    except ImportError:  # pragma: no cover - embeddedci < 2.10
        return None
    return _saved()


#: What to pass instead when mDNS finds no single pod.
CONNECTION_HELP = (
    "pass connection= one of: host[:port] (a pod on the LAN: TLS on 8443 by default), 'usb' (a pod on "
    "this machine's USB), or 'embeddedci:<device>' for a cloud pod (cloud_list_devices lists "
    "them). The user can also make one the default with `benchpod set-connection <target>`, "
    + ENV_VAR + " or --connection."
)


def discover_connection() -> str:
    """Find the single BenchPod on the LAN over mDNS and return its ``host:port``.

    No pod, several pods or no mDNS support raise :class:`ConnectionConfigError` whose message
    says what was found (the names and addresses when there are several) and what to pass instead.
    """
    try:
        spec = _connection._discover_one()
    except ConnectionConfigError as exc:
        raise ConnectionConfigError(f"no connection configured and mDNS discovery did not settle "
                                    f"on one pod: {exc}\nTo connect, {CONNECTION_HELP}") from exc
    except (RuntimeError, OSError) as exc:  # zeroconf missing, or no usable network interface
        raise ConnectionConfigError(f"no connection configured and mDNS discovery failed ({exc}). "
                                    f"To connect, {CONNECTION_HELP}") from exc
    return spec.addr


class Session:
    """At most one open BenchPod connection, plus the sessions opened on it."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._pod: Optional[BenchPod] = None
        #: Connection used by ``connect`` when called without one (``--connection``); falls back to
        #: ``BENCHPOD_CONNECTION``, then to the connection ``benchpod-cli`` saved, then to mDNS
        #: discovery of a single pod on the LAN.
        self.default_connection: Optional[str] = None
        #: LA voltage applied on connect when the tool call does not pass one (``--la-voltage``);
        #: falls back to ``BENCHPOD_LA_VOLTAGE`` inside the SDK.
        self.default_la_voltage: Optional[float] = None
        #: The pod wiring profile `connect` loads (None: the pod's default).
        self.wiring_profile: Optional[str] = None
        #: --wiring-autosave / BENCHPOD_WIRING_AUTOSAVE: set_wiring also stores the profile on the pod.
        self.wiring_autosave: bool = False
        self.timeout: float = 30.0
        self.lease_wait: float = 30.0
        #: Seconds without a tool call before a leased (cloud) connection is released; 0 = never.
        self.idle_timeout: float = 600.0
        self.connection: Optional[str] = None
        self.kind: Optional[str] = None
        self._reconnect: Optional[Tuple[str, Optional[float], float]] = None
        self._idle_closed = False
        self._last_used = time.monotonic()
        self._idle_timer: Optional[threading.Timer] = None
        self.uart: Optional[UartSession] = None
        self.uart_port: Optional[Tuple[int, int, int]] = None
        self.can: Optional[CanBus] = None
        #: An I2C master session from ``i2c_open``.
        self.i2c: Optional[I2CMaster] = None
        self.can_config: Optional[Tuple[int, str, bool]] = None
        #: A power profile started by ``power_profile_start`` and not yet stopped.
        self.power_profile: Optional[PowerProfileSession] = None
        self._last_adc: Optional[Capture] = None
        self._last_la: Optional[LaCapture] = None
        #: Numbers each capture (LA and ADC alike), so a capture view knows when to redraw.
        self.capture_seq = 0
        self.la_seq = 0
        self.adc_seq = 0
        #: The last LA and ADC captures came from one capture_correlated (one timebase).
        self.correlated = False
        #: The last decode_la, in the capture view's shape (see server.capture_decode_resource).
        self.last_decode: Optional[dict] = None

    @property
    def last_adc(self) -> Optional[Capture]:
        return self._last_adc

    @last_adc.setter
    def last_adc(self, cap: Optional[Capture]) -> None:
        self._last_adc = cap
        self.correlated = False
        if cap is not None:
            self.capture_seq += 1
            self.adc_seq = self.capture_seq

    @property
    def last_la(self) -> Optional[LaCapture]:
        return self._last_la

    @last_la.setter
    def last_la(self, cap: Optional[LaCapture]) -> None:
        self._last_la = cap
        self.correlated = False
        self.last_decode = None
        if cap is not None:
            self.capture_seq += 1
            self.la_seq = self.capture_seq

    # -- connection -----------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._pod is not None

    @property
    def reconnectable(self) -> bool:
        """The connection was released for inactivity and will reopen on the next call."""
        return self._pod is None and self._idle_closed and self._reconnect is not None

    def _open(self, connection: str, la_voltage: Optional[float], lease_wait: float) -> BenchPod:
        kwargs = {"wiring_profile": self.wiring_profile} if self.wiring_profile else {}
        return BenchPod(connection, la_voltage=la_voltage, timeout=self.timeout, lease_wait=lease_wait,
                        cloud_user_token=cloud_user_token(connection), **kwargs)

    def connect(self, connection: Optional[str] = None, *, la_voltage: Optional[float] = None,
                lease_wait: Optional[float] = None, wiring_profile: Optional[str] = None) -> BenchPod:
        """Open (or re-open) the device, closing any prior connection and sessions first."""
        with self.lock:
            self.disconnect()
            self.wiring_profile = wiring_profile or None
            conn = (connection or self.default_connection or os.environ.get(ENV_VAR)
                    or saved_connection())
            if not conn:
                conn = discover_connection()
            la = self.default_la_voltage if la_voltage is None else la_voltage
            wait = self.lease_wait if lease_wait is None else lease_wait
            self._pod = self._open(conn, la, wait)
            self.connection, self.kind = conn, transport_kind(conn, self._pod)
            self._reconnect = (conn, la, wait)
            self._touch()
            return self._pod

    def require(self) -> BenchPod:
        """Return the live pod (reconnecting after an idle release), or raise if never connected."""
        with self.lock:
            if self._pod is None:
                if not self.reconnectable:
                    raise NotConnectedError("not connected to a BenchPod — call the `connect` tool first")
                conn, la, wait = self._reconnect  # type: ignore[misc]
                self._pod = self._open(conn, la, wait)
                self.kind = transport_kind(conn, self._pod)
                self._idle_closed = False
            self._touch()
            return self._pod

    def disconnect(self) -> None:
        """Close sessions and the device (idempotent) and forget captures."""
        with self.lock:
            self._cancel_idle_timer()
            self._close_device()
            self._reconnect = None
            self._idle_closed = False
            self.connection = self.kind = None
            self.last_adc = self.last_la = None

    def _close_device(self) -> None:
        self.close_uart()
        self.close_can()
        self.close_i2c()
        self.power_profile = None  # pod-side sampling stops by itself at its max_duration
        if self._pod is not None:
            try:
                self._pod.close()
            except Exception:
                pass
            self._pod = None

    # -- idle release -----------------------------------------------------------

    def _touch(self) -> None:
        self._last_used = time.monotonic()
        if (self._idle_timer is None and self.idle_timeout > 0 and self._pod is not None
                and self._pod.leased):
            self._schedule_idle_check(self.idle_timeout)

    def _schedule_idle_check(self, delay: float) -> None:
        timer = threading.Timer(delay, self._check_idle)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _check_idle(self) -> None:
        if not self.lock.acquire(blocking=False):  # a tool is running: that counts as activity
            self._schedule_idle_check(min(5.0, self.idle_timeout))
            return
        try:
            self._idle_timer = None
            if self._pod is None:
                return
            idle = time.monotonic() - self._last_used
            if idle < self.idle_timeout:
                self._schedule_idle_check(self.idle_timeout - idle)
                return
            self._close_device()
            self._idle_closed = True
        finally:
            self.lock.release()

    # -- UART / CAN sessions -------------------------------------------------------

    def require_uart(self) -> UartSession:
        if self.uart is None:
            raise SessionStateError("no UART session is open — call uart_open first")
        return self.uart

    def close_uart(self) -> None:
        if self.uart is not None:
            try:
                self.uart.close()
            except Exception:
                pass
        self.uart = None
        self.uart_port = None

    def require_can(self) -> CanBus:
        if self.can is None:
            raise SessionStateError("CAN is not open — call can_open first")
        return self.can

    def close_can(self) -> None:
        if self.can is not None:
            try:
                self.can.close()
            except Exception:
                pass
        self.can = None
        self.can_config = None

    def require_i2c(self) -> I2CMaster:
        if self.i2c is None:
            raise SessionStateError("no I2C session is open: call i2c_open first")
        return self.i2c

    def close_i2c(self) -> None:
        if self.i2c is not None:
            try:
                self.i2c.close()
            except Exception:
                pass
        self.i2c = None

    def require_power_profile(self) -> PowerProfileSession:
        if self.power_profile is None:
            raise SessionStateError("no power profile is running — call power_profile_start first "
                                    "(or measure_power for a fixed window)")
        return self.power_profile

    def info(self) -> m.SessionInfo:
        leased = self._pod is not None and self._pod.leased
        return m.SessionInfo(
            uart_open=self.uart is not None, can_open=self.can is not None, i2c_open=self.i2c is not None,
            power_profile_running=self.power_profile is not None,
            last_adc_capture_samples=len(self.last_adc) if self.last_adc is not None else None,
            last_la_capture_samples=len(self.last_la) if self.last_la is not None else None,
            idle_disconnect_after=self.idle_timeout if (leased and self.idle_timeout > 0) else None,
        )


#: The one shared session for this server process.
SESSION = Session()


@contextmanager
def open_for_pairing(connection: str) -> Iterator[BenchPod]:
    """The pod at ``connection`` (USB or cloud) for one pairing, next to the session: the session's own pod
    when it is that connection, else a connection closed afterwards.

    ``usb`` goes to the pod's network address when Wi-Fi turned its USB networking off, and the pod
    refuses pairing there: then this uses the pod's USB console, which takes it."""
    if SESSION.connected and SESSION.connection == connection and SESSION.kind != "tcp":
        yield SESSION.require()
        return
    cloud = connection_kind(connection) == "embeddedci"
    # A cloud pod is shared: take its lease. Over USB none is needed, and the session may hold it.
    pod = BenchPod(connection, timeout=SESSION.timeout, lease=cloud, lease_wait=SESSION.lease_wait,
                   wiring_source="local", cloud_user_token=cloud_user_token(connection))
    try:
        if getattr(pod.transport, "usb_lan_fallback", ""):
            pod.close()
            pod = BenchPod(transport=_usb_console(connection), lease=False, wiring_source="local")
        yield pod
    finally:
        pod.close()


def _usb_console(connection: str) -> Any:
    """The USB console of the pod ``usb`` or ``usb:<name>`` names."""
    from embeddedci.benchpod.transport import SerialTransport

    return SerialTransport("", timeout=SESSION.timeout, pod=connection.partition(":")[2])
