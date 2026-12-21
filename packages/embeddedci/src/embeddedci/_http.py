"""HTTP for calls that carry credentials.

``urllib``'s redirect handler copies every header to the new URL, ``Authorization`` included,
even when the redirect leaves the host: an endpoint that redirects to object storage (or a
``BENCHPOD_API_BASE`` that redirects) would hand it the API key or session token. :func:`urlopen`
drops the credentials on a redirect to another host or scheme.
"""

from __future__ import annotations

import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Optional

#: Headers that hold credentials, dropped on a redirect that leaves the origin.
_SECRET_HEADERS = ("authorization", "x-benchpod-lease", "cookie")


class _DropAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old, nxt = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(new.full_url)
        if (old.scheme, old.hostname, old.port) != (nxt.scheme, nxt.hostname, nxt.port):
            for name in list(new.headers):
                if name.lower() in _SECRET_HEADERS:
                    del new.headers[name]
            for name in list(new.unredirected_hdrs):
                if name.lower() in _SECRET_HEADERS:
                    del new.unredirected_hdrs[name]
        return new


# Built on first use, not at import: ``build_opener`` reads the system proxy settings, which on
# macOS calls into the SystemConfiguration framework. A process that imports this module and then
# forks (a test runner or a service that forks workers) crashes in the child if that framework was
# touched before the fork.
_opener: Optional[urllib.request.OpenerDirector] = None
_opener_lock = threading.Lock()
_STDLIB_URLOPEN = urllib.request.urlopen


def _get_opener() -> urllib.request.OpenerDirector:
    global _opener
    opener = _opener
    if opener is None:
        with _opener_lock:
            opener = _opener
            if opener is None:
                opener = _opener = urllib.request.build_opener(_DropAuthOnRedirect)
    return opener


def urlopen(req: Any, data: Optional[bytes] = None, timeout: Optional[float] = None, **kw: Any):
    """:func:`urllib.request.urlopen` that keeps credentials on their own origin across redirects.

    A test that replaced ``urllib.request.urlopen`` with a fake gets its fake called."""
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        args = {**kw}
        if data is not None:
            args["data"] = data
        if timeout is not None:
            args["timeout"] = timeout
        return urllib.request.urlopen(req, **args)
    opener = _get_opener()
    if timeout is None:
        return opener.open(req, data, **kw)
    return opener.open(req, data, timeout=timeout, **kw)


# -- keep-alive ---------------------------------------------------------------------------------
#
# ``urllib`` opens a new connection for every request: a TCP and TLS handshake per cloud command.
# :class:`ConnectionPool` keeps HTTPS connections to an origin between requests (HTTP/1.1
# keep-alive), the norm for a client that sends a stream of small requests.

#: An idle connection older than this is closed instead of reused (the edge closes idle ones).
POOL_IDLE_MAX = 30.0
_POOL_KEEP = 4  # idle connections kept per origin


class _PooledResponse:
    """The reply of :meth:`ConnectionPool.request`: ``read()`` and a context manager, like the
    object ``urlopen`` returns."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_PooledResponse":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False


def _dropped(conn: Any) -> bool:
    """True when the server closed an idle connection (readable with no request pending)."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return True
    try:
        import select

        return bool(select.select([sock], [], [], 0)[0])
    except (OSError, ValueError):
        return True


def _proxied(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme in urllib.request.getproxies() and not urllib.request.proxy_bypass(host)


class ConnectionPool:
    """Reuses HTTPS connections between requests. Thread safe: a request takes a connection out of
    the pool for its duration, so threads never share one."""

    def __init__(self, idle_max: float = POOL_IDLE_MAX) -> None:
        self._lock = threading.Lock()
        self._idle: "dict[tuple, list[tuple[Any, float]]]" = {}
        self.idle_max = idle_max
        self.reused = 0  # requests sent on a kept connection (tests, diagnostics)

    def _take(self, key: tuple) -> Any:
        now = time.monotonic()
        while True:
            with self._lock:
                items = self._idle.get(key)
                if not items:
                    return None
                conn, since = items.pop()
            if now - since > self.idle_max or _dropped(conn):
                conn.close()
                continue
            return conn

    def _give(self, key: tuple, conn: Any) -> None:
        with self._lock:
            items = self._idle.setdefault(key, [])
            items.append((conn, time.monotonic()))
            extra = items[:-_POOL_KEEP]
            del items[:-_POOL_KEEP]
        for old, _ in extra:
            old.close()

    def close(self) -> None:
        with self._lock:
            conns = [c for items in self._idle.values() for c, _ in items]
            self._idle.clear()
        for conn in conns:
            conn.close()

    def request(self, req: urllib.request.Request, timeout: float, *,
                retry_stale: bool = False) -> _PooledResponse:
        """Send ``req`` (any method) and return the reply, raising :class:`urllib.error.HTTPError`
        for a status of 400 and above and :class:`urllib.error.URLError` for a network error, as
        ``urlopen`` does. Redirects are not followed. A kept connection that turns out to be closed
        is retried once on a new one only when ``retry_stale`` (the request may be sent twice)."""
        import http.client
        import urllib.error

        parts = urllib.parse.urlsplit(req.full_url)
        if parts.scheme != "https" or _proxied(req.full_url):
            with urlopen(req, timeout=timeout) as resp:  # type: ignore[attr-defined]
                return _PooledResponse(getattr(resp, "status", 200), resp.read())
        key = (parts.hostname, parts.port or 443)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        headers = {k: v for k, v in req.header_items()}
        headers.setdefault("Connection", "keep-alive")
        for attempt in (0, 1):
            conn = self._take(key)
            fresh = conn is None
            if conn is None:
                conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout)
            else:
                self.reused += 1
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            try:
                conn.timeout = timeout
                conn.request(req.get_method(), target, body=req.data, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
            except (OSError, http.client.HTTPException) as exc:
                conn.close()
                stale = (not fresh and attempt == 0 and retry_stale
                         and isinstance(exc, (http.client.RemoteDisconnected, ConnectionResetError,
                                              BrokenPipeError)))
                if stale:
                    continue
                if isinstance(exc, TimeoutError):
                    raise
                if isinstance(exc, OSError):
                    raise urllib.error.URLError(exc) from exc
                raise
            if resp.will_close:
                conn.close()
            else:
                self._give(key, conn)
            if resp.status >= 400:
                import io

                raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason or "",
                                             resp.headers, io.BytesIO(body))
            return _PooledResponse(resp.status, body)
        raise AssertionError("unreachable")  # pragma: no cover


def pooled_urlopen(pool: ConnectionPool, req: urllib.request.Request, timeout: float, *,
                   retry_stale: bool = False):
    """``pool.request``, or :func:`urlopen` when something replaced it (a test's fake)."""
    if urlopen is not _ORIGINAL_URLOPEN or urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urlopen(req, timeout=timeout)
    return pool.request(req, timeout, retry_stale=retry_stale)


_ORIGINAL_URLOPEN = urlopen
