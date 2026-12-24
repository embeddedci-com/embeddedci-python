"""JSON-over-TCP transport (wifi/network): TLS on 8443 for a LAN address, plaintext 8080 on the
pod's USB network adapter or when the port is given (see :mod:`.tls`).

Commands (:meth:`TcpTransport.command`) go over one connection that the transport keeps open,
like a test instrument's socket session: a TLS handshake costs the pod 0.2 to 0.3 s and a TLS 1.3
resumption still about 0.15 s (it repeats the key exchange), so a connection per command made every
command that much slower. Before each command a closed connection (the pod rebooted, or dropped it)
is noticed and dialed again; a reused connection that is lost before any byte of the reply is dialed
again once and the command sent once more. Commands from several threads share it: each sends as
soon as it can and waits for its own reply (the pod answers a connection's requests in order, and one
task on the pod runs every command anyway, so more connections would add handshakes and take its few
TLS sessions without running anything sooner). An SSL object must not be read and written from two
threads at once (OpenSSL keeps one "want read/write" state per connection, so a send racing a read
turned a plain "no data yet" into EAGAIN and dropped the connection): every TLS call on the kept
connection runs under one lock, and the reader waits in ``select`` outside it. Plain captures (``samples``,
``stream_chunks``, no trigger, answered within seconds) and the PSRAM upload (``stage_psram``) run on
the same connection; captures that wait on purpose (a trigger, ``power_profile``, a long request
timeout) keep a connection of their own, so they never block other threads' commands
(``_capture_on_kept``). Each exchange on it waits for
the pipelined replies and holds the send lock for the whole exchange. A command from another thread
meanwhile does not wait for it (a test drives a stimulus while it captures): it takes a one-off
connection of its own (``overlap_dials`` counts them) and later commands are back on the kept one.
A failed exchange drops the connection if it fails mid-stream; a firmware error reply leaves it usable. The waveform
upload with a replay (``load_replay``), the UART proxy and DAP keep their own connections. Nagle is off. ``dap_start`` is special: after its ack the same socket
switches to a raw length-framed CMSIS-DAP stream, so the ack must be read one byte at a time so no
DAP bytes are swallowed.

A host name is resolved once per transport (IPv4 first, see :func:`resolve_host`) and the address
is reused for the following connections; a connect that fails resolves the name again, so a pod
that got a new DHCP lease is still found. TLS still uses the name as given: the certificate pin is
keyed by it, and it is the SNI for a name.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import logging
import os
import random
import select
import socket
import ssl
import threading
import time
import weakref
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional

from ..errors import (
    BenchPodError,
    ConnectionClosedError,
    TransportError,
    TransportTimeout,
    firmware_error,
)
from ..protocol import encode_request, parse_reply, raise_for_status
from .base import (MAX_RESENDS, RESEND_PAUSE_S, RawLink, RequestIds, Transport, request_timeout,
                   resend_safe)
from . import tls as _tls

_log = logging.getLogger(__name__)

DEFAULT_DIAL_TIMEOUT = 10.0  # total budget to establish a connection
_DIAL_ATTEMPT_TIMEOUT = 0.5
_DIAL_RETRY_BACKOFF = 0.1      # the first retry's wait; it doubles up to _DIAL_RETRY_MAX, with jitter
_DIAL_RETRY_MAX = 1.0
#: TCP keep-alive on every connection: a kept connection whose pod vanished (power, cable) is noticed
#: in about 30 s instead of at the next command's timeout. The pod probes from its side too.
_KEEPALIVE_IDLE_S, _KEEPALIVE_INTERVAL_S, _KEEPALIVE_COUNT = 20, 5, 3
#: Floor for an upload's timeout (``load_bin``): the pod acknowledges a large upload slowly.
_UPLOAD_TIMEOUT = 60.0
#: A capture goes on the kept connection only when the pod answers within about this many seconds
#: more than the base timeout (see :meth:`TcpTransport._capture_on_kept`).
_KEPT_CAPTURE_MAX_EXTRA_S = 5.0
_LINK_LOST = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


@contextmanager
def _io_errors(what: str, timeout: Optional[float]) -> Iterator[None]:
    """Turn a socket error raised inside the block into a :class:`TransportError`: a timeout
    into :class:`TransportTimeout`, a reset or broken pipe into :class:`ConnectionClosedError`.
    SDK errors pass through unchanged."""
    try:
        yield
    except BenchPodError:
        raise
    except TimeoutError as exc:  # socket.timeout
        after = f" within {timeout:g} s" if timeout else ""
        raise TransportTimeout(f"{what}: the pod did not answer{after}") from exc
    except _LINK_LOST as exc:
        raise ConnectionClosedError(f"{what}: the connection was lost ({exc})") from exc
    except OSError as exc:
        if exc.errno == errno.EBADF:    # another thread dropped the connection under us
            raise ConnectionClosedError(f"{what}: the connection was lost ({exc})") from exc
        raise TransportError(f"{what}: {exc}") from exc


def _keepalive(sock: socket.socket) -> None:
    """TCP keep-alive with short timers where the platform lets us set them."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except (OSError, AttributeError):
        return
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)  # macOS
    for opt, val in ((idle, _KEEPALIVE_IDLE_S),
                     (getattr(socket, "TCP_KEEPINTVL", None), _KEEPALIVE_INTERVAL_S),
                     (getattr(socket, "TCP_KEEPCNT", None), _KEEPALIVE_COUNT)):
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, opt, val)
        except (OSError, AttributeError):
            pass


def _close_quietly(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


def _shutdown_quietly(sock: Any, how: int) -> None:
    """``sock.shutdown(how)`` without losing the TLS state: ``SSLSocket.shutdown`` drops the SSL
    object, so a later ``recv`` would return raw ciphertext. The plain socket call only sends the
    FIN (or wakes a blocked reader) and leaves it alone. Errors are ignored."""
    try:
        if isinstance(sock, socket.socket):
            socket.socket.shutdown(sock, how)
        else:
            sock.shutdown(how)
    except (OSError, ValueError, AttributeError):
        pass


def _peer_closed(sock: socket.socket) -> bool:
    """Whether a kept connection is no longer usable: the pod closed or reset it, or sent bytes
    nobody asked for. Never blocks. A TLS record that carries no data (a TLS 1.3 session ticket)
    is read and is not a reason."""
    try:
        if sock.fileno() < 0:
            return True
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return True
    if not readable and not (isinstance(sock, ssl.SSLSocket) and sock.pending()):
        return False
    old = sock.gettimeout()
    try:
        sock.setblocking(False)
        if isinstance(sock, ssl.SSLSocket):
            sock.recv(1)
        else:
            sock.recv(1, socket.MSG_PEEK)
        return True  # b"" (closed) or unasked bytes: either way start again
    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True
    finally:
        try:
            sock.settimeout(old)
        except OSError:
            pass


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def resolve_host(host: str, port: int) -> List[str]:
    """The addresses of ``host``, IPv4 first: an ``AF_INET`` lookup, and an ``AF_UNSPEC`` one only
    when that has no answer. A default lookup of a ``.local`` name waits about 5 s on macOS for an
    AAAA answer an IPv4-only pod never sends; the ``AF_INET`` one takes milliseconds."""
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        infos = []
    if not infos:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    out: List[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in out:
            out.append(ip)
    if not out:
        raise socket.gaierror(f"{host}: no address")
    return out


class _SocketRawLink:
    """Adapts a connected socket to :class:`RawLink` for the flash bridge."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._closed = False
        #: The error that ended the link, if it did not end cleanly (see RawLink).
        self.error: Optional[BaseException] = None

    def read(self, n: int) -> bytes:
        try:
            return self._sock.recv(n)
        except (OSError, BenchPodError) as exc:
            # RawLink contract: b"" when the stream ends. Keep why, unless we closed it ourselves.
            if not self._closed and self.error is None:
                self.error = exc
            return b""

    def write(self, data: bytes) -> int:
        self._sock.sendall(data)
        return len(data)

    def shutdown_write(self) -> None:
        """Send our end of the stream (TCP FIN) and keep reading: the pod answers by closing its
        side once it has ended the session, so a reader that sees EOF knows the pod let go."""
        _shutdown_quietly(self._sock, socket.SHUT_WR)

    def close(self) -> None:
        self._closed = True
        _shutdown_quietly(self._sock, socket.SHUT_RDWR)
        try:
            self._sock.close()
        except OSError:
            pass


#: Every live transport, for the fork handler below.
_TRANSPORTS: "weakref.WeakSet[TcpTransport]" = weakref.WeakSet()
_fork_hook_registered = False


def _after_fork_in_child() -> None:
    for transport in list(_TRANSPORTS):
        transport._reset_after_fork()


def _register_fork_hook() -> None:
    """Once per process: a forked child gets fresh locks and no kept connection on every transport."""
    global _fork_hook_registered
    if not _fork_hook_registered and hasattr(os, "register_at_fork"):
        _fork_hook_registered = True
        os.register_at_fork(after_in_child=_after_fork_in_child)


_HTTPS_ONLY_HINT = ("; the pod likely serves its LAN API over TLS only (HTTPS-only): drop the :8080 "
                    "(the SDK then uses TLS on 8443) or use :8443, or connect over USB")


class _TlsRefused(ConnectionClosedError):
    """The pod refused the TLS handshake on every attempt (all its TLS slots are in use)."""


class _CaptureBusy(Exception):
    """A command found the kept connection held by a capture."""


class _SendSlot:
    """Context manager for a command's send lock: waits for it, but gives up (raising
    :class:`_CaptureBusy`) as soon as a capture holds the kept connection."""

    def __init__(self, transport: "TcpTransport", may_overlap: bool = True) -> None:
        self._t = transport
        self._may_overlap = may_overlap

    def __enter__(self) -> None:
        t = self._t
        if not self._may_overlap:
            t._cmd_send_lock.acquire()
            return
        while not t._cmd_send_lock.acquire(timeout=0.01):
            # While a staged image waits for the command that uses it, that command must go on
            # the kept connection (the pod lent the PSRAM bus to it): wait, do not overlap.
            if t._capture_busy and not t._staged_pending:
                raise _CaptureBusy()

    def __exit__(self, *exc: object) -> None:
        self._t._cmd_send_lock.release()


class TcpTransport(RequestIds, Transport):
    """Talks to the pod over JSON/TCP."""

    #: Whether connection ``usb`` resolved to the pod's USB network adapter (firmware 3.9.0+).
    usb_net: bool = False
    #: The USB console's device path when connection ``usb`` found the USB network through the
    #: console; ``""`` for a network connection, or when this computer's own end of the USB link
    #: named the pod's address and the console was never opened.
    usb_console: str = ""
    #: Why connection ``usb`` went to the pod's Ethernet or Wi-Fi address instead (firmware 3.9.0+
    #: with its USB network off or down); ``""`` otherwise.
    usb_lan_fallback: str = ""

    #: Whether captures run on the kept command connection (False for the cloud tunnel, which keeps none).
    _keeps_connection: bool = True

    #: Whether the last connection used TLS (port 8443).
    last_tls: bool = False
    #: The pod lease this transport's requests carry (:mod:`~embeddedci.benchpod.pod_lease`), or
    #: None. Set by :class:`~embeddedci.benchpod.BenchPod`.
    pod_lease: Optional[Any] = None

    def __init__(self, addr: str, *, timeout: float = 30.0,
                 dial_timeout: float = DEFAULT_DIAL_TIMEOUT, tls: Optional[str] = None,
                 tls_ca: Optional[str] = None) -> None:
        """``tls``: ``"auto"`` (default, also ``BENCHPOD_TLS``), ``"on"`` or ``"off"``;
        ``tls_ca``: a PEM file of CA certificates to verify the pod's certificate against instead
        of pinning it (also ``BENCHPOD_TLS_CA``). See :mod:`.tls`."""
        if not addr:
            raise TransportError("TCP transport requires a host:port address")
        self.addr = addr
        self.timeout = timeout
        self.dial_timeout = dial_timeout
        self.tls = _tls.tls_mode(tls)
        self.tls_ca = tls_ca if tls_ca is not None else (os.environ.get("BENCHPOD_TLS_CA") or None)
        #: Host name -> its resolved addresses, reused until a connect to them fails.
        self._resolved: Dict[str, List[str]] = {}
        #: The kept command connection (see the module docstring) and its read buffer. Sends and
        #: tickets under the send lock; the reading turn (the next ticket to read) under _cmd_turn;
        #: _cmd_gen changes whenever the connection is dropped, failing every request waiting on it.
        self._cmd_sock: Optional[socket.socket] = None
        self._cmd_buf = bytearray()
        self._send_signal = threading.local()
        self._cmd_send_lock = threading.Lock()
        #: Held for every call into the kept connection's socket (see the module docstring).
        self._cmd_io_lock = threading.Lock()
        self._cmd_turn = threading.Condition()
        self._cmd_gen = 0
        self._cmd_next_ticket = 0
        self._cmd_next_read = 0
        self._cmd_inflight = 0
        self._cmd_last: Any = None
        #: True while a capture holds the kept connection (set under the send lock): commands from
        #: other threads then take a connection of their own instead of waiting (``overlap_dials``).
        self._capture_busy = False
        #: True from a successful ``stage_psram`` until the next command on the kept connection:
        #: the pod lent the PSRAM bus to the kept connection, so the command that uses the image
        #: must go there too. A pod asked for the bus from another connection answers BP0047.
        #: Commands wait for the kept connection meanwhile, even during a capture.
        self._staged_pending = False
        #: Connections dialed for commands, kept or not (for tests and diagnostics).
        self.command_dials = 0
        #: Whether any reply has arrived yet (a reset before the first one on plaintext 8080 is
        #: what a pod serving its LAN API over TLS only does).
        self._got_reply = False
        #: Connections dialed for a command that arrived while a capture held the kept connection.
        self.overlap_dials = 0
        _TRANSPORTS.add(self)
        _register_fork_hook()

    def _reset_after_fork(self) -> None:
        """In a forked child: the locks may have been held by threads that do not exist here, and
        the kept socket belongs to the parent's TLS session. Make new locks and forget the socket
        without closing or shutting it down (that would end the parent's connection); the next
        command dials its own."""
        self._send_signal = threading.local()
        self._cmd_send_lock = threading.Lock()
        self._cmd_io_lock = threading.Lock()
        self._cmd_turn = threading.Condition()
        self._cmd_sock = None
        self._cmd_buf = bytearray()
        self._cmd_gen += 1
        self._cmd_next_ticket = self._cmd_next_read = self._cmd_inflight = 0
        self._capture_busy = False
        self._staged_pending = False

    # -- connection helpers -------------------------------------------------

    def _split_addr(self) -> "tuple[str, int]":
        host, sep, port = self.addr.rpartition(":")
        if not sep:
            raise TransportError(f"invalid address {self.addr!r}; expected host:port")
        host = host.strip("[]")  # tolerate bracketed IPv6
        try:
            return host, int(port)
        except ValueError:
            raise TransportError(f"invalid port in address {self.addr!r}") from None

    def _dial(self, timeout: Optional[float] = None, kind: Optional[str] = None) -> socket.socket:
        """Connect, with ``timeout`` (default: the transport's) on every later read.

        ``kind`` names what the connection is for (``"uart"``, ``"capture"``, ``"dac"``,
        ``"flash"``). The cloud transport passes it to the server so a UART console and a capture
        can share the pod as they do here; a LAN socket needs no such hint and ignores it."""
        host, port = self._split_addr()
        io_timeout = self.timeout if timeout is None else timeout
        p = _tls.plan(host, port, self.tls)
        tls_to = p.tls
        if tls_to is None:
            assert p.plain is not None
            self.last_tls = False
            return self._connect(p.plain, self.dial_timeout, io_timeout)
        # A pod whose TLS connections are all busy (none idle to close for us) or low on memory
        # resets the handshake: say so, and try again a few times, as other clients go away.
        for attempt, wait in enumerate((0.2, 0.4, 0.8, None)):
            raw = self._connect(tls_to, self.dial_timeout, io_timeout)
            try:
                sock = _tls.wrap(raw, tls_to[0], tls_to[1], ca=self.tls_ca)
            except BenchPodError:
                raw.close()
                raise
            except OSError as exc:  # ssl.SSLError is an OSError
                raw.close()
                # A reset of the handshake: the pod refused it. macOS reports a socket the peer
                # reset before the handshake as EINVAL or ENOTCONN (from getpeername), not ECONNRESET.
                refused = isinstance(exc, (*_LINK_LOST, ssl.SSLEOFError, ssl.SSLZeroReturnError)) or (
                    not isinstance(exc, ssl.SSLError) and exc.errno in (errno.EINVAL, errno.ENOTCONN))
                if not refused:
                    raise TransportError(f"TLS handshake with {tls_to[0]}:{tls_to[1]}: {exc}") from exc
                if wait is not None:
                    time.sleep(random.uniform(wait / 2, wait))
                    continue
                raise _TlsRefused(
                    f"the pod at {tls_to[0]}:{tls_to[1]} refused the TLS connection: it already has "
                    f"3 TLS clients busy, or is low on memory (status lan_tls.refused counts them)") from exc
            except ValueError as exc:
                raw.close()
                raise TransportError(f"TLS handshake with {tls_to[0]}:{tls_to[1]}: {exc}") from exc
            self.last_tls = True
            return sock
        raise AssertionError("unreachable")

    def _connect(self, addr: "tuple[str, int]", budget: float, io_timeout: Optional[float],
                 *, retry: bool = True,
                 attempt_timeout: float = _DIAL_ATTEMPT_TIMEOUT) -> socket.socket:
        """A TCP connection to ``addr``, re-probing within ``budget`` seconds. A host name is
        resolved once (:meth:`_addresses`) and resolved again only after a failed connect."""
        deadline = time.monotonic() + budget
        last: Optional[Exception] = None
        host, port = addr
        backoff = _DIAL_RETRY_BACKOFF
        while True:
            try:
                sock = self._connect_resolved(host, port, attempt_timeout)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                _keepalive(sock)
                sock.settimeout(io_timeout)
                return sock
            except OSError as exc:
                last = exc
                left = deadline - time.monotonic()
                if not retry or left <= 0:
                    break
                # Growing, jittered waits: many clients that lost the pod at once (a reboot) do not
                # all knock at the same moment.
                time.sleep(min(left, random.uniform(backoff / 2, backoff)))
                backoff = min(backoff * 2, _DIAL_RETRY_MAX)
        hint = ""
        if addr[1] == _tls.PLAIN_PORT and not _tls.is_usb_link(addr[0]):
            hint = ("; firmware 4.0 serves its API on the LAN over TLS only: connect without :8080 "
                    "(TLS on 8443), or over USB")
        raise TransportError(f"could not connect to {addr[0]}:{addr[1]}: {last}{hint}") from last

    def _addresses(self, host: str) -> List[str]:
        """The addresses to connect to for ``host``: the literal itself, else the cached
        resolution, else a new one (IPv4 first, :func:`resolve_host`)."""
        if _is_ip_literal(host):
            return [host]
        ips = self._resolved.get(host)
        if ips is None:
            ips = resolve_host(host, 0)
            self._resolved[host] = ips
        return ips

    def _connect_resolved(self, host: str, port: int, attempt_timeout: float) -> socket.socket:
        """One connect attempt to each address of ``host`` in turn. When none answers the cached
        resolution is dropped, so the next attempt resolves the name again (a new DHCP lease)."""
        last: Optional[OSError] = None
        try:
            for ip in self._addresses(host):
                try:
                    return socket.create_connection((ip, port), timeout=attempt_timeout)
                except OSError as exc:
                    last = exc
        except OSError:  # the lookup itself failed
            self._resolved.pop(host, None)
            raise
        self._resolved.pop(host, None)
        assert last is not None
        raise last

    @staticmethod
    def _recv_line(sock: socket.socket, buf: bytearray,
                   recv: Optional[Callable[[], bytes]] = None) -> bytes:
        """Read one newline-terminated line, buffering any overshoot in ``buf``. ``recv`` reads
        the next chunk instead of ``sock.recv(4096)``."""
        while True:
            nl = buf.find(b"\n")
            if nl >= 0:
                line = bytes(buf[:nl])
                del buf[: nl + 1]
                return line
            chunk = recv() if recv is not None else sock.recv(4096)
            if not chunk:
                if buf:
                    line = bytes(buf)
                    buf.clear()
                    return line
                raise ConnectionClosedError("connection closed before a full reply line")
            buf.extend(chunk)

    @classmethod
    def _recv_load_bin_done(cls, sock: socket.socket, buf: bytearray,
                            recv: Optional[Callable[[], bytes]] = None) -> bytes:
        """Read the ``load_bin`` completion line, skipping the ``{"ack":N}`` progress lines the
        pod interleaves on a cloud tunnel (firmware sends them only there, for flow control)."""
        while True:
            line = cls._recv_line(sock, buf, recv)
            try:
                obj = json.loads(line)
            except ValueError:
                return line
            if isinstance(obj, dict) and "ack" in obj and "status" not in obj:
                continue
            return line

    @staticmethod
    def _recv_line_exact(sock: socket.socket) -> bytes:
        """Read one line a byte at a time, leaving everything after ``\\n``.

        Used for the ``dap_start`` ack: the bytes after the newline are the raw
        CMSIS-DAP stream and must not be consumed here.
        """
        out = bytearray()
        while True:
            b = sock.recv(1)
            if not b:
                raise ConnectionClosedError("connection closed before the mode-switch ack")
            if b == b"\n":
                return bytes(out)
            out.extend(b)

    # -- the pod lease -------------------------------------------------------

    def _encode(self, req: dict) -> bytes:
        """``req`` as a protocol line; while this transport holds the pod's lease
        (:attr:`pod_lease`, only set on a pod with the ``lease`` feature) it carries
        ``"lease":"<id>"``, which makes the command an owner's."""
        lease = self.pod_lease
        if lease is not None:
            lost = lease.take_pending_loss()
            if lost is not None:
                raise lost
            if lease.active and "lease" not in req:
                req = {**req, "lease": lease.lease_id}
        return encode_request(req)

    def _lease_error(self, exc: BaseException) -> BaseException:
        """``exc``; a ``BP0026`` (the lease was stopped from the web app) also ends the lease."""
        lease = self.pod_lease
        if lease is not None and getattr(exc, "code", "") == "BP0026":
            lease.lost_by_error(exc)
        return exc

    def _raise_for_status(self, reply: Any, cmd: Optional[str] = None) -> Any:
        try:
            return raise_for_status(reply, cmd=cmd)
        except BaseException as exc:
            raise self._lease_error(exc)

    # -- Transport API ------------------------------------------------------

    def _closed_on_first_plaintext_request(self, exc: ConnectionClosedError) -> ConnectionClosedError:
        """``exc``, or a copy that says the pod likely serves its LAN API over TLS only, when the
        connection was reset or closed before any reply on plaintext 8080 to a non-USB address."""
        if self._got_reply or self.last_tls or isinstance(exc, _TlsRefused):
            return exc
        try:
            host, port = self._split_addr()
        except TransportError:
            return exc
        if port != _tls.PLAIN_PORT or _tls.is_usb_link(host):
            return exc
        new = ConnectionClosedError(f"{exc}{_HTTPS_ONLY_HINT}")
        new._bp_reply_bytes = getattr(exc, "_bp_reply_bytes", 0)  # type: ignore[attr-defined]
        return new

    def command_sequence(self, reqs: List[dict]) -> List[Any]:
        """Send several JSON commands on ONE connection and return their ``data`` in order
        (raises on the first error). For what the pod ties to a connection, such as an upload
        (``ota_*``)."""
        timeout = max((request_timeout(r, self.timeout) for r in reqs), default=self.timeout)
        sock = self._dial(timeout)
        out: List[Any] = []
        buf = bytearray()
        try:
            for req in reqs:
                with _io_errors(f"{req.get('cmd')}", timeout):
                    sock.sendall(self._encode(req))
                    reply = parse_reply(self._recv_line(sock, buf))
                self._raise_for_status(reply, cmd=req.get("cmd"))
                out.append(reply.data)
            return out
        finally:
            sock.close()

    def command(self, req: dict) -> Any:
        """Send one JSON command and return its ``data`` (raises on error). Commands from every
        thread share the kept connection in order (see the module docstring)."""
        timeout = request_timeout(req, self.timeout)
        req = self._stamp_request_id(req)
        resends = 0
        while True:
            try:
                reply = self._command_kept(req, timeout)
                break
            except ConnectionClosedError as exc:
                # A command with a request id is safe to send again whatever was lost: the pod runs
                # it once and answers a second copy with a ``repeat`` reply.
                if "req_id" in req and resends < MAX_RESENDS and not isinstance(exc, _TlsRefused):
                    self._log_resend(req, resends + 1, exc)
                    time.sleep(RESEND_PAUSE_S[resends])
                    resends += 1
                    continue
                if "req_id" in req and resends >= MAX_RESENDS and not isinstance(exc, _TlsRefused):
                    raise self._unacknowledged(req, exc, resends + 1) from exc
                hinted = self._closed_on_first_plaintext_request(exc)
                if hinted is exc:
                    raise
                raise hinted from exc
        self._got_reply = True
        self._raise_for_status(reply, cmd=req.get("cmd"))
        self.note_status(req, reply.data)
        rep = self._repeat_data(req, reply.data)
        if rep is not None:
            return self._resolve_repeat(req, rep)
        return reply.data

    def _kept_sock(self, timeout: float):
        """The kept command connection, dialed when there is none or the old one is no longer
        usable. Returns ``(sock, generation, reused)``. Call with the send lock held."""
        if self._cmd_sock is not None and self._cmd_inflight == 0:
            # Bytes nobody asked for (a reply with more lines than one) would be read as the
            # next command's reply: start again on a new connection instead.
            if self._cmd_buf:
                _log.warning("unread reply bytes after %r on the kept connection: dialing again",
                             self._cmd_last)
                self._break_cmd_sock(self._cmd_gen)
            else:
                with self._cmd_io_lock:
                    gone = _peer_closed(self._cmd_sock)
                if gone:
                    self._break_cmd_sock(self._cmd_gen)
        reused = self._cmd_sock is not None
        if not reused:
            self._cmd_sock = self._dial(timeout)
            self.command_dials += 1
            self._cmd_gen += 1
            # A new connection has nothing in flight, whatever a request lost with the old one
            # left behind.
            self._cmd_next_ticket = self._cmd_next_read = self._cmd_inflight = 0
        return self._cmd_sock, self._cmd_gen, reused

    def _command_kept(self, req: dict, timeout: float) -> Any:
        """``req`` on the kept connection; returns the parsed reply.

        Pipelined: a thread sends under the send lock, takes the next ticket, and waits only for
        its own reply (the pod answers a connection's requests in order). A connection the pod
        closed is dialed again before a send when nothing is in flight; a reused connection lost
        before any reply byte, with no other request in flight, is dialed again once, but only
        a command that is safe to repeat (:func:`resend_safe`) is sent again: a request line the
        send failed on never reached the pod whole, so that case is retried for every command."""
        line = self._encode(req)
        try:
            return self._command_kept_pipelined(req, timeout, line)
        except _CaptureBusy:
            pass
        try:
            return self._command_overlap(req, timeout, line)
        except _TlsRefused:
            # The pod's TLS slots are all taken (the kept connection, a UART session, another
            # overlap): wait for the kept connection instead of failing.
            return self._command_kept_pipelined(req, timeout, line, may_overlap=False)

    def _send_slot(self, may_overlap: bool = True):
        """The send lock, for a command. Raises :class:`_CaptureBusy` instead of waiting while a
        capture holds the kept connection (nothing has been sent then), unless ``may_overlap`` is
        false."""
        return _SendSlot(self, may_overlap)

    def _command_overlap(self, req: dict, timeout: float, line: bytes) -> Any:
        """``req`` on a one-off connection (dial, send, read one reply, close), for a command that
        arrives while a capture holds the kept connection: a test that drives a stimulus during a
        capture must not wait until the capture is over."""
        cmd = req.get("cmd")
        sock = self._dial(timeout)
        self.overlap_dials += 1
        buf = bytearray()
        try:
            with _io_errors(f"{cmd}", timeout):
                sock.sendall(line)
                return parse_reply(self._recv_line(sock, buf))
        finally:
            _close_quietly(sock)

    @contextmanager
    def _ordered_send(self, previous: Optional[threading.Event], sent: threading.Event) -> Iterator[None]:
        """Order a producer's writes without holding up the next write for the reply."""
        if previous is not None:
            previous.wait()
        old = getattr(self._send_signal, "event", None)
        self._send_signal.event = sent
        try:
            yield
        finally:
            self._send_signal.event = old
            sent.set()  # also release the next writer on encoding, dial or write failure

    def _command_kept_pipelined(self, req: dict, timeout: float, line: bytes,
                                may_overlap: bool = True) -> Any:
        for attempt in (0, 1):
            with self._send_slot(may_overlap):
                sock, gen, reused = self._kept_sock(timeout)
                alone = self._cmd_inflight == 0
                try:
                    with _io_errors(f"{req.get('cmd')}", timeout):
                        with self._cmd_io_lock:
                            sock.settimeout(timeout)
                            sock.sendall(line)
                except ConnectionClosedError:
                    self._break_cmd_sock(gen)
                    if attempt == 0 and reused and alone:
                        continue
                    raise
                except BaseException:
                    self._break_cmd_sock(gen)
                    raise
                ticket = self._cmd_next_ticket
                self._cmd_next_ticket += 1
                with self._cmd_turn:
                    # Another thread may have broken this connection since the send (it reset the
                    # count then): count only a request on the live one.
                    if self._cmd_gen == gen:
                        self._cmd_inflight += 1
                self._cmd_last = req.get("cmd")
                self._staged_pending = False
                sent = getattr(self._send_signal, "event", None)
                if sent is not None:
                    sent.set()
            try:
                with self._cmd_turn:
                    while self._cmd_gen == gen and self._cmd_next_read != ticket:
                        self._cmd_turn.wait()
                    if self._cmd_gen != gen:
                        raise ConnectionClosedError(
                            f"{req.get('cmd')}: the connection was lost before its reply")
            except ConnectionClosedError:
                raise
            except BaseException:
                # An interrupt (KeyboardInterrupt) while waiting for our turn leaves our ticket
                # unread: every later command, and the capture/stage drain, would wait for it
                # forever. Drop the connection so they dial again.
                self._break_cmd_sock(gen)
                raise
            # Our turn: only this thread reads now; replies after ours stay in the buffer.
            try:
                with _io_errors(f"{req.get('cmd')}", timeout):
                    raw = self._recv_line_counted(sock, self._cmd_buf,
                                                  lambda: self._kept_recv(sock, timeout))
                reply = parse_reply(raw)
            except ConnectionClosedError as exc:
                self._break_cmd_sock(gen)
                if attempt == 0 and reused and alone and getattr(exc, "_bp_reply_bytes", 0) == 0:
                    if resend_safe(req) or "req_id" in req:
                        if "req_id" in req:
                            self._log_resend(req, 1, exc)
                        continue
                    # The pod may have run it (a `sequence` run ran twice on the bench): never
                    # send it again, and say so.
                    raise ConnectionClosedError(
                        f"{req.get('cmd')}: the connection was lost before the reply, and the "
                        f"command may have run on the pod. It was not sent again; check the pod "
                        f"state, then repeat it if needed ({exc})") from exc
                raise
            except BaseException:
                self._break_cmd_sock(gen)   # a timeout or a bad reply leaves it out of step
                raise
            with self._cmd_turn:
                if self._cmd_gen == gen:
                    self._cmd_next_read += 1
                    self._cmd_inflight -= 1
                self._cmd_turn.notify_all()
            return reply
        raise AssertionError("unreachable")

    def _kept_recv(self, sock: socket.socket, timeout: float) -> bytes:
        """Up to 4096 bytes from the kept connection, waiting up to ``timeout`` seconds. The socket
        is only touched under the I/O lock, without blocking; the wait happens outside it, so a
        thread can send its request meanwhile."""
        deadline = time.monotonic() + timeout
        try:
            while True:
                with self._cmd_io_lock:
                    sock.settimeout(0.0)
                    try:
                        return sock.recv(4096)
                    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
                        pending = isinstance(sock, ssl.SSLSocket) and sock.pending() > 0
                    finally:
                        sock.settimeout(timeout)
                if pending:
                    continue
                left = deadline - time.monotonic()
                if left <= 0:
                    raise socket.timeout("timed out")
                select.select([sock], [], [], left)
        except (ValueError, OSError) as exc:
            # Another thread dropped the connection (_break_cmd_sock closed the socket under us):
            # the descriptor is dead (ValueError from select, EBADF from recv). That is a lost
            # connection, not a failure of its own.
            dead = isinstance(exc, ValueError) or getattr(exc, "errno", None) == errno.EBADF
            if dead and self._cmd_sock is not sock:
                raise ConnectionClosedError("the connection was dropped while waiting for the reply") from exc
            raise

    def _recv_line_counted(self, sock: socket.socket, buf: bytearray,
                           recv: Optional[Callable[[], bytes]] = None) -> bytes:
        """:meth:`_recv_line`, but a lost connection says how many reply bytes had arrived."""
        start = len(buf)
        try:
            return self._recv_line(sock, buf, recv)
        except (ConnectionClosedError, *_LINK_LOST) as exc:
            err = exc if isinstance(exc, ConnectionClosedError) else ConnectionClosedError(
                f"the connection was lost ({exc})")
            err._bp_reply_bytes = len(buf) - start  # type: ignore[attr-defined]
            raise err from (None if err is exc else exc)

    def _break_cmd_sock(self, gen: int) -> None:
        """Drop kept connection generation ``gen`` (no-op if it is already gone); every request
        waiting on it fails."""
        with self._cmd_turn:
            if self._cmd_gen != gen or self._cmd_sock is None:
                return
            self._cmd_gen += 1
            self._cmd_inflight = 0
            self._staged_pending = False    # the bus hold went with the connection
            self._cmd_turn.notify_all()
            sock, self._cmd_sock = self._cmd_sock, None
            self._cmd_buf.clear()
        # Close alone does not wake a reader blocked in select() on Linux (it would sit there until
        # its timeout, then fail on a dead descriptor): shutdown makes the socket readable (EOF).
        _shutdown_quietly(sock, socket.SHUT_RDWR)
        with self._cmd_io_lock:
            _close_quietly(sock)

    def drop_connection(self) -> None:
        """Close the kept command connection now: every request waiting on it fails, the pod sees the
        link close, and the next command dials a new one. Used to stop a sync sequence run (the pod
        stops it when the link closes, firmware permitting) while an abort on this connection would wait
        behind it."""
        self._break_cmd_sock(self._cmd_gen)

    def _capture_on_kept(self, req: dict, timeout: float) -> bool:
        """Whether the capture ``req`` runs on the kept command connection.

        An exchange there holds the send lock until the reply is complete, so every other thread's
        command waits for it, unless it takes a one-off connection (``_command_overlap``). That is fine
        for a plain capture, which the pod answers in well under a second, and not for one that waits
        on purpose: a capture with a trigger (up to ``trigger_timeout``), a ``power_profile``
        (blocking duration, start, stop), a request whose expected acquisition time (samples / rate)
        plus its timeout extra is more than a few
        seconds over the base (:func:`~.base.request_timeout`). Those keep a connection of their
        own, as before. The cloud tunnel keeps no connection at all."""
        if not self._keeps_connection:
            return False
        if req.get("trigger") or req.get("cmd") == "power_profile":
            return False
        extra = timeout - self.timeout + self._acquisition_s(req)
        return extra <= _KEPT_CAPTURE_MAX_EXTRA_S

    @staticmethod
    def _acquisition_s(req: dict) -> float:
        """The seconds the pod takes to acquire the samples ``req`` asks for, from the sample
        count and rate when both are given (an ADC, LA or correlated capture); 0 when unknown."""
        def secs(samples: Any, rate: Any) -> float:
            ok = (isinstance(samples, (int, float)) and not isinstance(samples, bool) and samples > 0
                  and isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0)
            return float(samples) / float(rate) if ok else 0.0

        if req.get("cmd") == "capture_dual":
            return max(secs(req.get("adc_samples"), req.get("adc_sample_rate_hz")),
                       secs(req.get("la_samples"), req.get("la_sample_rate_hz")))
        return secs(req.get("samples"), req.get("sample_rate_hz"))

    def _kept_exchange(self, cmd: Any, timeout: float, line: bytes,
                       consume: Callable[[Callable[[], bytes]], Any]) -> Any:
        """One request and its reply lines on the kept connection, exclusively: every pipelined
        reply is read first, the send lock is held until ``consume`` is done (other threads'
        commands wait), and the connection is dropped when anything goes wrong mid-exchange.

        ``consume(next_line)`` reads the reply with ``next_line()`` and returns what it found. It
        must not raise a firmware error (an error reply is a complete reply: the connection stays
        in step); return it and raise after this call. A reused connection lost before any reply
        byte is dialed again once and the request sent again."""
        with self._cmd_send_lock:
            with self._cmd_turn:
                while self._cmd_inflight > 0:
                    self._cmd_turn.wait()
            self._capture_busy = True
            try:
                return self._kept_exchange_locked(cmd, timeout, line, consume)
            finally:
                self._capture_busy = False

    def _kept_exchange_locked(self, cmd: Any, timeout: float, line: bytes,
                              consume: Callable[[Callable[[], bytes]], Any]) -> Any:
        for attempt in (0, 1):
            sock, gen, reused = self._kept_sock(timeout)
            buf = self._cmd_buf
            self._cmd_last = cmd
            lines = 0

            def next_line() -> bytes:
                nonlocal lines
                raw = self._recv_line_counted(sock, buf, lambda: self._kept_recv(sock, timeout))
                lines += 1
                return raw

            try:
                with _io_errors(f"{cmd}", timeout):
                    with self._cmd_io_lock:
                        sock.settimeout(timeout)
                        sock.sendall(line)
                    return consume(next_line)
            except ConnectionClosedError as exc:
                self._break_cmd_sock(gen)
                if attempt == 0 and reused and lines == 0 and getattr(exc, "_bp_reply_bytes", 0) == 0:
                    continue
                raise
            except BaseException:
                self._break_cmd_sock(gen)    # a timeout or a bad reply leaves it out of step
                raise
        raise AssertionError("unreachable")

    def samples(self, req: dict) -> List[int]:
        """Send a command whose reply is a chunked sample array, flattened from its decimal
        ``data`` lists (asks for ``"enc":"dec"`` unless ``req`` names an encoding; captures come
        as base64 otherwise, which :meth:`stream_chunks` yields)."""
        req = {**req}
        req.setdefault("enc", "dec")
        timeout = request_timeout(req, self.timeout)
        if not self._capture_on_kept(req, timeout):
            return self._samples_own_connection(req, timeout)
        cmd = req.get("cmd")

        def consume(next_line: Callable[[], bytes]) -> Any:
            out: List[int] = []
            while True:
                reply = parse_reply(next_line())
                if reply.status not in ("ok", "chunk"):
                    return out, reply
                if isinstance(reply.data, list):
                    out.extend(reply.data)
                if not reply.more:
                    return out, None

        out, failed = self._kept_exchange(cmd, timeout, self._encode(req), consume)
        if failed is not None:
            self._raise_for_status(failed, cmd=cmd)
        return out

    def _samples_own_connection(self, req: dict, timeout: float) -> List[int]:
        """:meth:`samples` on a connection of its own (the cloud tunnel)."""
        sock = self._dial(timeout, kind="capture")
        buf = bytearray()
        out: List[int] = []
        try:
            with _io_errors(f"{req.get('cmd')}", timeout):
                sock.sendall(self._encode(req))
            while True:
                with _io_errors(f"{req.get('cmd')}", timeout):
                    line = self._recv_line(sock, buf)
                reply = parse_reply(line)
                self._raise_for_status(reply, cmd=req.get("cmd"))
                if isinstance(reply.data, list):
                    out.extend(reply.data)
                if not reply.more:
                    break
            return out
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def stream_chunks(self, req: dict) -> Iterator[Dict[str, Any]]:
        """Send a streaming command and yield each raw chunk object until ``more`` is false.

        Unlike :meth:`samples` (which flattens ``data`` into one int list) this yields the full
        parsed JSON of every chunk, so callers that need the extra per-chunk fields — achieved
        rates (``adc_rate_hz``/``la_rate_hz``) or the RLE LA frames (``la``/``la_edges``/
        ``la_upto``) of a ``capture_dual`` — can see them. Raises on an error chunk.
        """
        timeout = request_timeout(req, self.timeout)
        cmd = req.get("cmd")
        if not self._capture_on_kept(req, timeout):
            yield from self._stream_chunks_own_connection(req, timeout)
            return

        # The whole reply is read under the send lock before the first chunk is yielded: a caller
        # that runs a command between two chunks would otherwise wait for the lock it holds. When
        # the connection fails midway, the chunks that arrived are yielded first, then it raises.
        chunks: List[Dict[str, Any]] = []

        def consume(next_line: Callable[[], bytes]) -> Any:
            while True:
                obj = self._chunk_object(next_line())
                if obj is None:
                    continue
                if obj.get("status") == "error":
                    return obj
                chunks.append(obj)
                if not bool(obj.get("more", False)):
                    return None

        try:
            failed = self._kept_exchange(cmd, timeout, self._encode(req), consume)
        except BaseException:
            yield from chunks
            raise
        yield from chunks
        if failed is not None:
            raise self._chunk_error(failed, cmd)

    @staticmethod
    def _chunk_object(line: bytes) -> Optional[Dict[str, Any]]:
        """The JSON object of one capture chunk line; None for a blank line or a stray fragment
        (skipped, mirroring the server)."""
        text = line.decode("utf-8", "replace").strip()
        if not text:
            return None
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return None
        return obj if isinstance(obj, dict) else None

    def _chunk_error(self, obj: Dict[str, Any], cmd: Any) -> BaseException:
        return self._lease_error(firmware_error(
            obj.get("message") or "capture failed", cmd=cmd, code=str(obj.get("code") or ""),
            values=obj.get("args") if isinstance(obj.get("args"), dict) else None))

    def _stream_chunks_own_connection(self, req: dict, timeout: float) -> Iterator[Dict[str, Any]]:
        """:meth:`stream_chunks` on a connection of its own (the cloud tunnel), chunk by chunk."""
        sock = self._dial(timeout, kind="capture")
        buf = bytearray()
        cmd = req.get("cmd")
        try:
            with _io_errors(f"{cmd}", timeout):
                sock.sendall(self._encode(req))
            while True:
                with _io_errors(f"{cmd}", timeout):
                    line = self._recv_line(sock, buf)
                obj = self._chunk_object(line)
                if obj is None:
                    continue
                if obj.get("status") == "error":
                    raise self._chunk_error(obj, cmd)
                yield obj
                if not bool(obj.get("more", False)):
                    return
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def load_replay(self, *, data: bytes, replay: dict, psram: bool = False) -> Any:
        """Stream a raw waveform to the pod (``load_bin``) and arm a ``replay`` on one connection.

        Mirrors the firmware protocol: send ``{"cmd":"load_bin","total":N,"psram":…}``, read the
        ``{"ready":N}`` ack, write ``N`` raw bytes, read the ``{"total":S}`` completion, then send
        ``replay`` on the same stream connection. A deep (``psram``) replay keeps looping out of
        PSRAM after the socket closes — so a concurrent capture can run alongside it (gateware
        v18). Returns the ``replay`` reply data.
        """
        timeout = max(self.timeout, _UPLOAD_TIMEOUT)
        sock = self._dial(timeout, kind="dac")
        buf = bytearray()
        try:
            begin = {"cmd": "load_bin", "total": len(data)}
            if psram:
                begin["psram"] = True
            with _io_errors("load_bin", timeout):
                sock.sendall(self._encode(begin))
                line = self._recv_line(sock, buf)
            self._raise_for_status(parse_reply(line), cmd="load_bin")
            with _io_errors("load_bin", timeout):
                sock.sendall(bytes(data))
                line = self._recv_load_bin_done(sock, buf)
            self._raise_for_status(parse_reply(line), cmd="load_bin")
            with _io_errors(replay.get("cmd", "replay"), timeout):
                sock.sendall(self._encode(replay))
                line = self._recv_line(sock, buf)
            reply = parse_reply(line)
            self._raise_for_status(reply, cmd=replay.get("cmd", "replay"))
            return reply.data
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def stage_psram(self, data: bytes) -> int:
        """Upload raw bytes into the pod's PSRAM staging area (``load_bin`` with ``"psram":true``)
        without arming anything: ``spi_stream``, ``prog_flash``, ``esp_flash`` and ``usb_flash``
        use them next. Returns the bytes the pod stored.

        The upload runs on the kept command connection: the pod lends the PSRAM bus after an upload
        to the connection that made it (``load_bin``'s hold), so the command that uses the image
        must come on the same connection. On a connection of its own the hold lasted until the pod
        noticed that connection close, and the next command, sent at once on the kept connection,
        was refused as busy (BP0047). Other threads' commands wait meanwhile."""
        timeout = max(self.timeout, _UPLOAD_TIMEOUT)
        begin = self._encode({"cmd": "load_bin", "total": len(data), "psram": True})
        with self._cmd_send_lock:
            # The upload switches the connection to raw bytes: every pipelined reply first.
            with self._cmd_turn:
                while self._cmd_inflight > 0:
                    self._cmd_turn.wait()
            for attempt in (0, 1):
                sock, gen, reused = self._kept_sock(timeout)
                recv = lambda: self._kept_recv(sock, timeout)  # noqa: E731
                buf = self._cmd_buf
                self._cmd_last = "load_bin"
                try:
                    with _io_errors("load_bin", timeout):
                        with self._cmd_io_lock:
                            sock.settimeout(timeout)
                            sock.sendall(begin)
                        line = self._recv_line_counted(sock, buf, recv)
                except ConnectionClosedError as exc:
                    self._break_cmd_sock(gen)
                    if attempt == 0 and reused and getattr(exc, "_bp_reply_bytes", 0) == 0:
                        continue
                    raise
                except BaseException:
                    self._break_cmd_sock(gen)
                    raise
                break
            self._raise_for_status(parse_reply(line), cmd="load_bin")
            try:
                with _io_errors("load_bin", timeout):
                    with self._cmd_io_lock:
                        sock.sendall(bytes(data))
                    line = self._recv_load_bin_done(sock, buf, recv)
            except BaseException:
                self._break_cmd_sock(gen)        # mid-upload: the connection is out of step
                raise
            reply = parse_reply(line)
            self._raise_for_status(reply, cmd="load_bin")
            total = reply.data.get("total") if isinstance(reply.data, dict) else None
            self._staged_pending = True
            return int(total) if total is not None else len(data)

    def _stage_psram_own_connection(self, data: bytes) -> int:
        """:meth:`stage_psram` on a connection of its own (the cloud tunnel, which keeps no
        command connection)."""
        timeout = max(self.timeout, _UPLOAD_TIMEOUT)
        sock = self._dial(timeout)
        buf = bytearray()
        try:
            with _io_errors("load_bin", timeout):
                sock.sendall(self._encode({"cmd": "load_bin", "total": len(data), "psram": True}))
                line = self._recv_line(sock, buf)
            self._raise_for_status(parse_reply(line), cmd="load_bin")
            with _io_errors("load_bin", timeout):
                sock.sendall(bytes(data))
                line = self._recv_load_bin_done(sock, buf)
            reply = parse_reply(line)
            self._raise_for_status(reply, cmd="load_bin")
            total = reply.data.get("total") if isinstance(reply.data, dict) else None
            return int(total) if total is not None else len(data)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def status(self) -> Any:
        return self.command({"cmd": "status"})

    def ping(self) -> Any:
        return self.command({"cmd": "ping"})

    def target_power(self, efuse: int, on: bool, delay_ms: int = 0) -> None:
        req: dict = {"cmd": "target_power", "efuse": efuse, "enabled": bool(on)}
        if delay_ms:
            req["delay_ms"] = int(delay_ms)
        self.command(req)

    def _raw_handshake(self, req: dict, cmd: str, kind: str) -> RawLink:
        """Send a mode-switch command and hand back the raw byte link.

        Shared by ``dap_start`` and ``uart_proxy_start``: both ack one JSON line
        and then the same socket carries raw bytes, so the ack must be read one
        byte at a time (``_recv_line_exact``) to not swallow what follows.

        The ack is read under the request timeout, so a pod that never answers fails instead of
        hanging; only after it does the timeout come off.
        """
        timeout = request_timeout(req, self.timeout)
        sock = self._dial(timeout, kind=kind)
        try:
            with _io_errors(cmd, timeout):
                sock.sendall(self._encode(req))
                line = self._recv_line_exact(sock)
            reply = parse_reply(line)
            self._raise_for_status(reply, cmd=cmd)
            # The session can outlast the per-command timeout: clear it so the caller owns the
            # lifetime, mirroring the Go client.
            sock.settimeout(None)
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        return _SocketRawLink(sock)

    def dap_start(self, swclk: Optional[int] = None, swdio: Optional[int] = None,
                  packet_size: Optional[int] = None, packet_count: Optional[int] = None,
                  wait_ms: Optional[int] = None, *, tck: Optional[int] = None,
                  tms: Optional[int] = None, tdi: Optional[int] = None, tdo: Optional[int] = None,
                  trst: Optional[int] = None, port: Optional[str] = None) -> RawLink:
        req: dict = {"cmd": "dap_start"}
        if swclk is not None or swdio is not None:
            if swclk is None or swdio is None:
                raise ValueError("dap_start needs both swclk and swdio, or neither")
            req["swclk"] = swclk
            req["swdio"] = swdio
        jtag = {"tck": tck, "tms": tms, "tdi": tdi, "tdo": tdo}
        if any(v is not None for v in jtag.values()) or trst is not None:
            missing = [k for k, v in jtag.items() if v is None]
            if missing:
                raise ValueError("dap_start JTAG needs tck, tms, tdi and tdo: missing " + ", ".join(missing))
            req.update(jtag)
            if trst is not None:
                req["trst"] = trst
        if "swclk" not in req and "tck" not in req:
            raise ValueError("dap_start needs swclk/swdio or tck/tms/tdi/tdo")
        if port is not None:
            if port not in ("swd", "jtag"):
                raise ValueError(f"dap_start port must be 'swd' or 'jtag', not {port!r}")
            if "swclk" in req and "tck" in req:
                req["port"] = port
        if packet_size:
            req["packet_size"] = packet_size
        if packet_count:
            req["packet_count"] = packet_count
        if wait_ms:
            req["wait_ms"] = wait_ms
        return self._raw_handshake(req, "dap_start", "flash")

    def uart_proxy_start(self, rx: Optional[int], tx: Optional[int], baud: int, parity: str = "none",
                         stop_bits: int = 1, half_duplex: bool = False,
                         entry: Any = None, de: Optional[int] = None,
                         de_active_low: bool = False, port: Optional[str] = None,
                         dtr: bool = True, rts: bool = True,
                         data_bits: Optional[int] = None,
                         tx_gap_us: Optional[int] = None) -> RawLink:
        if port is not None:
            # The board's USB serial port (firmware 4.0.3+): no LA channels, no half-duplex or entry.
            req = {"cmd": "uart_proxy_start", "port": port, "baud": baud, "dtr": bool(dtr),
                   "rts": bool(rts), "parity": parity, "stop_bits": stop_bits}
            if data_bits is not None:
                req["data_bits"] = data_bits
            return self._raw_handshake(req, "uart_proxy_start", "uart")
        req = {"cmd": "uart_proxy_start", "rx": rx, "tx": tx, "baud": baud}
        # Only a non-8N1 frame adds the fields (firmware 3.10.8+ / gateware v56 take them).
        if parity != "none":
            req["parity"] = parity
        if stop_bits != 1:
            req["stop_bits"] = stop_bits
        # One wire and the boot-mode entry (gateware v57), likewise only when asked for.
        if half_duplex:
            req["half_duplex"] = True
        if entry is not None:
            req["entry"] = entry.to_request()
        # RS-485 DE driven by the pod (gateware v58), only when asked for.
        if de is not None:
            req["de"] = de
            if de_active_low:
                req["de_active_low"] = True
        # Idle time after each sent byte (gateware v78), only when asked for.
        if tx_gap_us:
            req["tx_gap_us"] = tx_gap_us
        return self._raw_handshake(req, "uart_proxy_start", "uart")

    def close(self) -> None:
        """Close the kept command connection (the next command dials a new one)."""
        with self._cmd_send_lock:
            self._break_cmd_sock(self._cmd_gen)
