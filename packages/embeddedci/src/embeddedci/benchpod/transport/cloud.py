"""Cloud transport: drive a named device through embeddedci.com.

The device sits behind NAT and connects out to the embeddedci server over a WebSocket. The server
bridges a *raw byte tunnel* between this client and the device, and the firmware feeds those bytes
through the same protocol state machine a local TCP client would hit. So the full protocol — JSON
commands AND the raw SWD/UART modes used for flashing and captures — works unchanged.

Implementation: :class:`CloudTransport` reuses every protocol method of :class:`TcpTransport` and
only overrides :meth:`_dial` to hand back a WebSocket-backed object that quacks like a socket
(``recv``/``sendall``/``settimeout``/``close``). Each "dial" opens a fresh tunnel WS, mirroring the
TCP transport's one-connection-per-command model.
"""

from __future__ import annotations

import http.client
import json
import random
import re
import threading
import time
from datetime import datetime, timezone
import urllib.error
import urllib.request
from embeddedci import _http
from typing import Any, Callable, Optional
from urllib.parse import quote

from ..cloud_auth import DEFAULT_API_BASE, DEFAULT_AUDIENCE, USER_AGENT, mint_session_token
from ..errors import (
    ConnectionClosedError,
    ConnectionConfigError,
    PermissionDeniedError,
    PodLeasedError,
    TransportError,
    TransportTimeout,
    firmware_error,
)
from ..protocol import stamp_request
from .base import MAX_RESENDS, RESEND_PAUSE_S, new_request_id, request_timeout
from .tcp import DEFAULT_DIAL_TIMEOUT, TcpTransport

_RETRY_DELAYS = (0.5, 1.5)
#: The pod runs one cloud command at a time and refuses a second with exactly this error,
#: BEFORE running it (cloud_client.c), so any command can be sent again. The other side is
#: usually a short server push (power reconcile, pin directions) or a browser's power poll.
#: The pod is still running the previous cloud command (cloud_command_busy): retried.
_DEVICE_BUSY = "BP0052"
_BUSY_RETRY_WAIT = 0.3
#: The wait grows by this factor up to the cap, and each wait is spread by +/-25% so clients that
#: all met a busy pod do not ask again in step.
_BUSY_RETRY_GROWTH = 1.5
_BUSY_RETRY_MAX_WAIT = 1.5
#: How long one command keeps asking again while the pod answers "device busy".
_BUSY_RETRY_BUDGET = 15.0
_EDGE_ERRORS = {502, 503, 504, 520, 521, 522, 523, 524}
#: The server's cap on how long one command-channel request may wait for the pod
#: (benchpodCommandMaxTimeout).
_SERVER_COMMAND_MAX_TIMEOUT = 120.0
#: How often a tunnel WebSocket pings the server. The edge closes a connection that is silent for
#: about 100 s, and a UART console can be silent that long.
TUNNEL_PING_INTERVAL = 30.0
#: Renew a minted session token this many seconds before it expires.
_RENEW_MARGIN = 120.0

#: Largest raw payload of one client->pod WebSocket frame. The server forwards each client frame
#: as one ``tunnel.data`` message (base64url plus a ~70-byte JSON envelope) and the pod copies that
#: message into a 2048-byte buffer (firmware BP_CLOUD_RX_MAX): a frame over about 1.5 KB raw is
#: dropped without an error. 1024 raw bytes is 1366 base64 characters, well inside the limit.
TUNNEL_FRAME_MAX = 1024
#: Rate cap for one large client upload (``load_bin`` for replay/SPI staging), the same backstop the
#: server's own DAC upload uses (benchpodUploadBytesPerSec): the pod acknowledges TCP eagerly, so
#: without pacing a fast burst overruns its 16 KB receive buffer or the server's per-pod inbox
#: and the tunnel ends.
TUNNEL_UPLOAD_BYTES_PER_SEC = 128 * 1024


def _server_error(detail: str) -> str:
    """The ``error`` field of a server JSON error body, else the raw text."""
    try:
        return str(json.loads(detail).get("error") or detail)
    except (ValueError, AttributeError):
        return detail


def _json_body(detail: str) -> Optional[dict]:
    try:
        body = json.loads(detail)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _seconds_until(stamp: str) -> Optional[int]:
    """Whole seconds from now until an RFC 3339 time, or None when it does not parse."""
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int(round((when - datetime.now(timezone.utc)).total_seconds())))


def _device_problem(device: str, code: int, detail: str) -> Optional[Exception]:
    """A clear error for the device-level failures the server reports, or None."""
    msg = _server_error(detail)
    body = _json_body(detail)
    # A JSON body is the server answering; Cloudflare's own 403 (a banned client) is HTML.
    if code == 403 and body is not None:
        return PermissionDeniedError(
            f"not allowed to use BenchPod {device!r}: {msg} (HTTP 403)", status=403)
    if code == 409 and body is not None and body.get("busy"):
        holder = str(body.get("holder") or "")
        expires = str(body.get("expires_at") or "")
        left = _seconds_until(expires) if expires else None
        until = f", about {left} s left" if left is not None else ""
        return PodLeasedError(
            f"BenchPod {device!r} is in use by {holder or 'another run'}{until} (HTTP 409); "
            "wait for it to finish or connect with the lease it holds",
            holder=holder, left_s=left, expires_at=expires, status=409)
    if code == 503 and "offline" in msg:
        return TransportError(
            f"BenchPod {device!r} is offline: it is not connected to embeddedci.com right now. "
            "Check that it is powered and on the network (its 'online' flag in the device list).")
    if code == 404 and "not found" in msg:
        return ConnectionConfigError(
            f"no cloud BenchPod named {device!r} in this organization ({msg}); list the devices "
            "to see the names")
    return None


def _not_forwarded(code: int, detail: str) -> bool:
    """The server refused before forwarding the command to the pod (another instance holds its
    connection), so a retry cannot run it twice."""
    if code != 503:
        return False
    try:
        payload = json.loads(detail)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    if "code" in payload:
        return payload["code"] == "device_reconnecting"
    # Older deployments omitted the code. An arbitrary 503 can follow execution.
    return payload.get("error") in (
        "pod is connected to another server instance; retry shortly",
        "device is connected to another server instance; retry shortly",
    )


def _edge_failure(code: int, detail: str) -> bool:
    """The Cloudflare edge failed to reach or hear back from the server. The command may or may
    not have reached the pod."""
    # The server answers offline/timeout with a JSON error, which a retry would only repeat.
    # A non-JSON body is the edge failing to reach the server.
    if code not in _EDGE_ERRORS:
        return False
    try:
        json.loads(detail)
    except ValueError:
        return True
    return False


def _redact(text: str, secrets: "tuple[str, ...]") -> str:
    """``text`` with every secret (a session token, say) replaced, for error messages."""
    values = {value for s in secrets if s for value in (s, quote(s, safe=""))}
    if not values:
        return text
    # Match short placeholder credentials only as whole tokens, never inside JSON field names.
    patterns = [re.escape(v) if len(v) >= 5 else r"(?<!\w)" + re.escape(v) + r"(?!\w)"
                for v in sorted(values, key=len, reverse=True)]
    return re.sub("|".join(patterns), "[redacted]", text)


#: Commands that only read state: repeating one after an edge error cannot change the pod or
#: the DUT. The firmware's T0 tier (cmd_tier.c) without the reads that consume or take the
#: capture hardware (can_read drains the receive queue).
_READ_ONLY_COMMANDS = frozenset({
    "ping", "status", "cloud_status", "wifi_status", "la_pins", "usb_cc", "target_status",
    "power_status", "identity_public", "spi_status", "sensor_status", "can_status", "ota_status",
    "blob_status", "dac_loop_probe", "sensor_regs",
})


def _read_form(req: dict) -> bool:
    """The read form of a verb that also writes (the firmware's mixed verbs, plus la_voltage)."""
    cmd = req.get("cmd")
    if cmd == "la_voltage":
        return req.get("mv") is None
    if cmd == "dac_limits":
        return "path" not in req and req.get("enabled") is not False
    if cmd == "calibrate":
        return (not any(k in req for k in ("source", "dac", "adc"))
                and req.get("clear") in (None, False))
    if cmd in ("sig_policy", "lan_policy"):
        return "set" not in req
    if cmd in ("cloud_ca", "cloud_proxy"):
        return "set" not in req and req.get("clear") is not True
    return False


def _repeatable(req: dict) -> bool:
    # A command with a request id (pod firmware with ``request_ids``) is safe to send again: the pod
    # runs it once.
    # An edge error does not prove the pod never ran the command, so only a command that reads
    # is repeated. Anything else (an SPI transfer, a waveform, a delayed power change, a CAN
    # frame, a reset pulse) could happen twice.
    return req.get("cmd") in _READ_ONLY_COMMANDS or _read_form(req) or "req_id" in req


def _ws_exception(name: str) -> type:
    """A websocket-client exception class, or one nothing raises when the extra is missing."""
    try:
        import websocket
    except ImportError:  # pragma: no cover - exercised only without the extra
        return type(name, (Exception,), {})
    return getattr(websocket, name, type(name, (Exception,), {}))


class _WsTunnelSocket:
    """Adapts a WebSocket tunnel to the subset of the socket API the TCP transport uses.

    The server carries device→client bytes as binary WS frames; ``recv`` buffers one frame and
    serves it out in ``n``-byte slices. ``recv`` returns ``b""`` on close/EOF so the line readers
    treat a dropped tunnel the same as a closed socket, and raises :class:`TimeoutError` when no
    frame came within the timeout, like a socket, so a slow pod is not reported as a closed one.
    """

    #: Clock and sleep used for upload pacing (tests swap them).
    _clock = staticmethod(time.monotonic)
    _sleep = staticmethod(time.sleep)

    def __init__(self, url: str, timeout: float, headers: "list[str] | None" = None,
                 secrets: "tuple[str, ...]" = ()) -> None:
        try:
            import websocket  # websocket-client (optional extra: embeddedci[cloud])
        except ImportError as exc:  # pragma: no cover - exercised only without the extra
            raise TransportError(
                "the 'embeddedci' destination needs the cloud extra: pip install 'embeddedci[cloud]'"
            ) from exc
        try:
            # Send an explicit User-Agent on the WS upgrade too — the edge (Cloudflare) bans the
            # default Python/websocket-client signature (HTTP 403, error 1010).
            self._ws = websocket.create_connection(
                url, timeout=timeout, enable_multithread=True,
                header=[f"User-Agent: {USER_AGENT}", *(headers or [])],
            )
        except Exception as exc:
            text = str(exc)
            safe = _redact(text, secrets)
            err = TransportError(f"could not open cloud tunnel: {safe}")
            # websocket-client's WebSocketBadStatusException carries the HTTP status of the upgrade.
            err.status = getattr(exc, "status_code", None)  # type: ignore[attr-defined]
            err.body = getattr(exc, "resp_body", None)  # type: ignore[attr-defined]
            if safe != text:  # the original would show the token in a traceback
                raise err from None
            raise err from exc
        self._buf = bytearray()
        self._closed = False
        self._stop = threading.Event()
        self._ping_thread = threading.Thread(target=self._ping_loop, name="cloud-tunnel-ping",
                                             daemon=True)
        self._ping_thread.start()

    def _ping_loop(self) -> None:
        """Ping the server every :data:`TUNNEL_PING_INTERVAL` s, so a quiet tunnel (a UART console
        with no traffic) is not closed by the edge's idle limit, and a dead path is noticed."""
        while not self._stop.wait(TUNNEL_PING_INTERVAL):
            try:
                self._ws.ping()
            except Exception:  # closed or broken: the reader reports it
                return

    def settimeout(self, t) -> None:  # noqa: ANN001 - mirrors socket.settimeout
        self._ws.settimeout(t)

    def setsockopt(self, *_args) -> None:
        # TCP_NODELAY etc. — irrelevant over a WS; the TCP transport's _dial sets these but we
        # override _dial, so this exists only for defensive parity.
        return None

    def recv(self, n: int) -> bytes:
        if not self._buf:
            try:
                msg = self._ws.recv()
            except (TimeoutError, _ws_exception("WebSocketTimeoutException")) as exc:
                raise TimeoutError(f"no data from the cloud tunnel ({exc})") from exc
            except _ws_exception("WebSocketConnectionClosedException"):
                return b""
            except OSError:
                raise
            except Exception as exc:
                raise ConnectionClosedError(f"the cloud tunnel failed: {exc}") from exc
            if not msg:
                return b""
            if isinstance(msg, str):
                msg = msg.encode("utf-8")
            self._buf.extend(msg)
            if not self._buf:
                return b""
        take = bytes(self._buf[:n])
        del self._buf[:n]
        return take

    def sendall(self, data: bytes) -> None:
        """Send ``data`` as WebSocket binary frames of at most :data:`TUNNEL_FRAME_MAX` bytes, in
        order. A write larger than one frame (a ``load_bin`` upload) is paced to
        :data:`TUNNEL_UPLOAD_BYTES_PER_SEC`; small writes (commands, DAP packets) go out at once."""
        view = memoryview(bytes(data))
        start = self._clock()
        for off in range(0, len(view), TUNNEL_FRAME_MAX):
            if off:
                behind = start + off / TUNNEL_UPLOAD_BYTES_PER_SEC - self._clock()
                if behind > 0:
                    self._sleep(behind)
            try:
                self._ws.send_binary(bytes(view[off:off + TUNNEL_FRAME_MAX]))
            except (TimeoutError, _ws_exception("WebSocketTimeoutException")) as exc:
                raise TimeoutError(f"the cloud tunnel did not take the data ({exc})") from exc
            except _ws_exception("WebSocketConnectionClosedException") as exc:
                raise ConnectionClosedError("the cloud tunnel closed while sending") from exc

    def shutdown(self, _how) -> None:
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        stop = getattr(self, "_stop", None)  # absent on a socket built without __init__ (tests)
        if stop is not None:
            stop.set()
        try:
            self._ws.close()
        except Exception:
            pass


class CloudTransport(TcpTransport):
    """Drive a named device through the embeddedci cloud (full protocol over a WS tunnel)."""

    #: No kept command connection: captures and uploads open a tunnel each.
    _keeps_connection = False

    def __init__(
        self,
        device_name: str,
        *,
        api_base: str = DEFAULT_API_BASE,
        token: "str | None" = None,
        audience: str = DEFAULT_AUDIENCE,
        timeout: float = 30.0,
        api_key: "str | None" = None,
        user_token: "Callable[[], str] | None" = None,
    ) -> None:
        if not device_name:
            raise TransportError("the embeddedci destination requires a device name")
        # Intentionally do NOT call TcpTransport.__init__ (it requires a host:port). Set the fields
        # the inherited protocol methods read.
        self.device_name = device_name
        self.api_base = (api_base or DEFAULT_API_BASE).rstrip("/")
        self.audience = audience
        self.timeout = timeout
        self.addr = ""  # unused; the inherited _split_addr is never called
        self.dial_timeout = DEFAULT_DIAL_TIMEOUT
        self._token = token
        # A token given by the caller cannot be renewed; one this transport minted can.
        self._renewable = token is None
        self._expires_at: Optional[float] = None
        self._token_lock = threading.Lock()  # the lease heartbeat thread reads the token too
        # Credentials for minting a session token outside GitHub Actions: an API key, or a callable
        # returning a logged-in user's access token (e.g. the `benchpod login` session). Without
        # either, the cloud destination can only authenticate via Actions OIDC, i.e. only inside CI.
        self.api_key = api_key
        self.user_token = user_token
        # Set by BenchPod once it holds a device lease; sent on tunnel/command requests so the server
        # confirms this client is the lease holder (and lets concurrent runs serialize). None = none.
        self.lease_id: "str | None" = None
        #: How many times a command was sent again because the pod answered "device busy" (read by
        #: the test-run recorder for the run's health).
        self.busy_retries = 0
        # Keep-alive connections to the API: a command no longer pays a TCP + TLS handshake.
        self._pool = _http.ConnectionPool()

    def _session_token(self) -> str:
        """The cloud session token, minted on first use and renewed shortly before it expires, so
        a connection held for longer than the token's lifetime keeps working."""
        with self._token_lock:
            due = (self._renewable and self._expires_at is not None
                   and time.time() >= self._expires_at - _RENEW_MARGIN)
            if not self._token or due:
                self._token, self._expires_at = mint_session_token(
                    self.api_base, self.audience, self.api_key, self.user_token)
            return self._token

    def _invalidate_token(self) -> bool:
        """Drop a token the server rejected so the next request mints a fresh one. Returns False
        when the token came from the caller and cannot be renewed."""
        if not self._renewable:
            return False
        with self._token_lock:
            self._token = None
            self._expires_at = None
        return True

    def _ws_url(self, kind: Optional[str] = None) -> str:
        """The tunnel URL. It carries no credentials: those go in :meth:`_ws_headers`, so the
        token never reaches an access log or an error message.

        ``kind`` (``uart``/``capture``/``dac``/``flash``) tells the server what the tunnel is
        for, so a UART console and a capture or DAC replay may be open together, as on the LAN.
        Without it the server treats the tunnel as exclusive."""
        base = self.api_base
        if base.startswith("https://"):
            ws_base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            ws_base = "ws://" + base[len("http://"):]
        else:
            ws_base = base
        url = f"{ws_base}/api/cloud/devices/ws?device={quote(self.device_name, safe='')}"
        if kind:
            url += f"&kind={quote(kind, safe='')}"
        return url

    def _ws_headers(self, token: str) -> "list[str]":
        """Headers for the tunnel's WebSocket upgrade: the session token as a Bearer header
        (the server's requireGithubActionToken reads it before the ``?token=`` fallback) and the
        lease, if any."""
        headers = [f"Authorization: Bearer {token}"]
        if self.lease_id:
            headers.append(f"X-Benchpod-Lease: {self.lease_id}")
        return headers

    def _open_tunnel(self, kind: Optional[str] = None) -> _WsTunnelSocket:
        token = self._session_token()
        return _WsTunnelSocket(self._ws_url(kind), self.timeout, headers=self._ws_headers(token),
                               secrets=(token,))

    def _dial(self, timeout: Optional[float] = None,  # type: ignore[override]
              kind: Optional[str] = None) -> _WsTunnelSocket:
        try:
            sock = self._open_tunnel(kind)
        except TransportError as exc:
            status = getattr(exc, "status", None)
            if status == 401 and self._invalidate_token():
                sock = self._open_tunnel(kind)
            else:
                body = getattr(exc, "body", None) or b""
                if isinstance(body, bytes):
                    body = body.decode("utf-8", "replace")
                problem = _device_problem(self.device_name, status or 0, body)
                if problem is not None:
                    raise problem from exc
                raise
        sock.settimeout(self.timeout if timeout is None else timeout)
        return sock

    def stage_psram(self, data: bytes) -> int:  # type: ignore[override]
        """Upload on a tunnel of its own: commands go over the command channel, not a kept
        connection (see :meth:`TcpTransport.stage_psram`)."""
        return self._stage_psram_own_connection(data)

    def command(self, req: dict) -> Any:  # type: ignore[override]
        """Run one non-streaming command over the cloud *command channel*
        (``POST /api/cloud/devices/command``) instead of dialing a byte tunnel.

        The firmware services the command channel (``command.request``) and the
        byte tunnel as independent connections, so this works **while a streaming
        session holds a tunnel** — e.g. powering the target with
        :meth:`~embeddedci.benchpod.client.BenchPod.power_on` during an
        :meth:`~embeddedci.benchpod.client.BenchPod.open_uart` session. It is also
        faster than dialing a fresh WebSocket per command. Streaming modes
        (``dap_start``/``uart_proxy_start``) still use the tunnel via ``_dial``.
        """
        req = self._stamp_request_id(req)
        url = (f"{self.api_base}/api/cloud/devices/command"
               f"?device={quote(self.device_name, safe='')}")
        timeout = min(request_timeout(req, self.timeout), _SERVER_COMMAND_MAX_TIMEOUT)
        body = json.dumps(
            {"command": stamp_request(req), "timeout_ms": int(timeout * 1000)}
        ).encode("utf-8")
        cmd = req.get("cmd")
        busy_until = time.monotonic() + _BUSY_RETRY_BUDGET
        wait = _BUSY_RETRY_WAIT
        while True:
            payload = self._command_once(url, body, req, cmd, timeout)
            if (payload.get("status") == "error"
                    and str(payload.get("code") or "") == _DEVICE_BUSY
                    and time.monotonic() + wait < busy_until):
                delay = wait * random.uniform(0.75, 1.25)
                if time.monotonic() + delay >= busy_until:
                    break
                time.sleep(delay)
                if time.monotonic() >= busy_until:
                    break
                self.busy_retries = getattr(self, "busy_retries", 0) + 1
                if "req_id" in req:
                    # A busy refusal ran nothing and an error outcome is final for its id: ask again with a new one.
                    req = {**req, "req_id": new_request_id()}
                    body = json.dumps(
                        {"command": stamp_request(req), "timeout_ms": int(timeout * 1000)}).encode("utf-8")
                wait = min(wait * _BUSY_RETRY_GROWTH, _BUSY_RETRY_MAX_WAIT)
                continue
            break
        if payload.get("status") == "error":
            code = str(payload.get("code") or "")
            # The envelope's error is the pod's message, or the code itself when it sent none.
            message = str(payload.get("error") or "")
            if code and message == code:
                message = ""
            raise firmware_error(message if code else (message or "device returned an error"),
                                 cmd=cmd, code=code,
                                 values=payload.get("args") if isinstance(payload.get("args"), dict) else None)
        data = payload.get("data")
        self.note_status(req, data)
        rep = self._repeat_data(req, data)
        if rep is not None:
            return self._resolve_repeat(req, rep)
        return data

    def _command_once(self, url: str, body: bytes, req: dict, cmd: Any, timeout: float) -> dict:
        """One POST of a command-channel request: the reply object, with its own retries for an
        expired token and the edge errors a repeat is safe for."""
        attempt = 0
        resent = 0
        renewed = False
        while True:
            request = urllib.request.Request(url, data=body, method="POST")
            request.add_header("Content-Type", "application/json")
            token = self._session_token()
            request.add_header("Authorization", f"Bearer {token}")
            request.add_header("Accept", "application/json")
            request.add_header("User-Agent", USER_AGENT)
            if self.lease_id:
                request.add_header("X-Benchpod-Lease", self.lease_id)
            try:
                with _http.pooled_urlopen(self._pool, request, timeout + 10,
                                          retry_stale=_repeatable(req)) as resp:
                    raw = resp.read()
                break
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read(8192).decode("utf-8", "replace")
                finally:
                    exc.close()
                # The server rejects the token before running anything, so a retry is safe.
                if exc.code == 401 and not renewed and self._invalidate_token():
                    renewed = True
                    continue
                if attempt < len(_RETRY_DELAYS) and (
                        _not_forwarded(exc.code, detail)
                        or (_edge_failure(exc.code, detail) and _repeatable(req))):
                    time.sleep(_RETRY_DELAYS[attempt])
                    attempt += 1
                    continue
                detail = _redact(detail, (token, self.lease_id or "", self.api_key or ""))[:300]
                problem = _device_problem(self.device_name, exc.code, detail)
                if problem is not None:
                    raise problem from exc
                raise TransportError(
                    f"cloud command {cmd!r} failed (HTTP {exc.code}): {detail}"
                ) from exc
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, TimeoutError):
                    raise TransportTimeout(
                        f"cloud command {cmd!r}: no answer within {timeout + 10:g} s") from exc
                raise TransportError(f"cloud command {cmd!r} failed: {exc}") from exc
            except TimeoutError as exc:  # while reading the response
                raise TransportTimeout(
                    f"cloud command {cmd!r}: no answer within {timeout + 10:g} s") from exc
            except (OSError, http.client.HTTPException) as exc:
                if "req_id" in req and resent < MAX_RESENDS:
                    # The pod runs a command with a request id once: send it again, same id.
                    self._log_resend(req, resent + 1, exc)
                    time.sleep(RESEND_PAUSE_S[resent])
                    resent += 1
                    continue
                if "req_id" in req:
                    raise self._unacknowledged(req, exc, resent + 1) from exc
                raise ConnectionClosedError(
                    f"cloud command {cmd!r}: the connection to the server was lost ({exc})") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise TransportError(f"cloud command {cmd!r}: malformed reply from the server") from exc
        if not isinstance(payload, dict):
            raise TransportError(f"cloud command {cmd!r}: unexpected reply from the server")
        return payload

    def close(self) -> None:
        # Each raw session owns its own tunnel; only the kept HTTPS connections are released.
        self._pool.close()
