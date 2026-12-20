"""Shared authentication for HTTP agents reached through EmbeddedCI."""
from __future__ import annotations

import os
import threading
import time
from typing import Callable, Optional
from urllib.parse import urlsplit

from .benchpod.cloud_auth import DEFAULT_API_BASE, DEFAULT_AUDIENCE, mint_session_token


#: Prefix of a cloud connection string: ``embeddedci:<board name>``.
CLOUD_PREFIX = "embeddedci:"
#: Environment variable with the server's base URL (default https://www.embeddedci.com); the
#: BenchPod SDK's, so one setting points both at a test server.
ENV_API_BASE = "BENCHPOD_API_BASE"
#: Environment variable with an API key (the BenchPod SDK's).
ENV_API_KEY = "BENCHPOD_API_KEY"

#: Renew the session token this long before it expires.
_RENEW_MARGIN = 120.0


def cloud_name(connection: Optional[str]) -> Optional[str]:
    """The board name of an ``embeddedci:<name>`` connection, or None for any other."""
    conn = (connection or "").strip()
    if not conn.lower().startswith(CLOUD_PREFIX):
        return None
    name = conn[len(CLOUD_PREFIX):].strip()
    return name or None


def resolve_api_base(given: Optional[str] = None) -> str:
    """The server's base URL: ``given``, else ``BENCHPOD_API_BASE``, else www.embeddedci.com."""
    return (given or os.environ.get(ENV_API_BASE) or DEFAULT_API_BASE).rstrip("/")


def login_token(base: str) -> Optional[Callable[[], str]]:
    """The ``benchpod login`` session's access token provider, or None without a session."""
    from .benchpod import cli_login

    if not cli_login.has_session():
        return None
    return lambda: cli_login.access_token(base)


class CloudSession:
    """The cloud session token: minted on first use, renewed before it expires, and dropped when
    the server refuses it so the next call mints a new one."""

    def __init__(self, base: str, *, api_key: Optional[str] = None, token: Optional[str] = None,
                 user_token: Optional[Callable[[], str]] = None, audience: str = DEFAULT_AUDIENCE) -> None:
        self.api_base = base
        self.audience = audience
        self.api_key = api_key or os.environ.get(ENV_API_KEY) or None
        # None: mint_session_token falls back to GitHub Actions OIDC inside a workflow, else to the
        # `benchpod login` session (the same order as BenchPod's cloud connection).
        self.user_token = user_token
        self._token = token
        self._renewable = token is None
        self._expires_at: Optional[float] = None
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            due = (self._renewable and self._expires_at is not None
                   and time.time() >= self._expires_at - _RENEW_MARGIN)
            if not self._token or due:
                self._token, self._expires_at = mint_session_token(
                    self.api_base, self.audience, self.api_key, self.user_token)
            return self._token

    def invalidate(self) -> bool:
        """Forget a refused token. False when it came from the caller and cannot be renewed."""
        if not self._renewable:
            return False
        with self._lock:
            self._token, self._expires_at = None, None
        return True


def pairing_server(base: str) -> str:
    """The host the board dials for its cloud connection (``PUT /cloud`` ``server``): the API host
    for the production site (www and the apex sit behind a proxy that does not carry it), else the
    host[:port] of ``base``."""
    host = urlsplit(base).netloc or base
    if host in ("www.embeddedci.com", "embeddedci.com"):
        return "api.embeddedci.com"
    return host
