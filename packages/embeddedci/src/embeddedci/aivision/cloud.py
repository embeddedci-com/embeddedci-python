"""The board over embeddedci.com: ``AIVision("embeddedci:<name>")``.

A board paired with embeddedci.com keeps a connection open to it, and the server forwards each
API call of the organization's members to the board:

    ANY https://www.embeddedci.com/api/cloud/aivision/<name>/api/v1/<path>

The caller authenticates with a short-lived cloud session token, minted the same way as for a
cloud BenchPod (:mod:`embeddedci.benchpod.cloud_auth`): from an API key with the "Control AI
Vision" scope (``api_key=`` or ``BENCHPOD_API_KEY``), else the ``benchpod login`` session, else
GitHub Actions OIDC. The lease is the server's device lease (``/api/cloud/devices/lease``), the
same one a cloud BenchPod uses; the board's own LAN lease is not reachable over the cloud.
"""

from __future__ import annotations

import os
from typing import Callable, Optional
from urllib.parse import quote

from embeddedci import _http
from .._agent_cloud import (
    CLOUD_PREFIX as CLOUD_PREFIX, ENV_API_BASE as ENV_API_BASE, ENV_API_KEY,
    CloudSession as CloudSession, cloud_name as cloud_name, login_token,
    pairing_server as pairing_server, resolve_api_base,
)


def board_url(base: str, name: str) -> str:
    """The URL the board's ``/api/v1`` hangs under, over the cloud."""
    return f"{base}/api/cloud/aivision/{quote(name, safe='')}"


def register_device(base: str, name: str, public_key: str, *, api_key: Optional[str] = None,
                    user_token: Optional[Callable[[], str]] = None, timeout: float = 15.0) -> dict:
    """Register a board in the caller's active organization (``POST /api/aivision/devices``):
    returns the device (``id``, ``name``, ``connection``, ...). Registering the same key again
    returns the same device. Credentials: ``api_key`` (or ``BENCHPOD_API_KEY``), else
    ``user_token``, else the ``benchpod login`` session."""
    import json
    import urllib.error
    import urllib.request

    from ..benchpod.cloud_auth import USER_AGENT
    from . import errors

    key = api_key or os.environ.get(ENV_API_KEY)
    if key:
        auth = "ApiKey " + key.strip()
    else:
        provider = user_token or login_token(base)
        if provider is None:
            raise errors.AuthError("registering a board on embeddedci.com needs an API key with the "
                                   "Control AI Vision scope (api_key= or BENCHPOD_API_KEY) or `benchpod login`")
        auth = "Bearer " + provider()
    req = urllib.request.Request(
        base + "/api/aivision/devices", method="POST",
        data=json.dumps({"name": name, "public_key": public_key}).encode(),
        headers={"Authorization": auth, "Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": USER_AGENT})
    try:
        with _http.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw or b"null")
        except ValueError:
            parsed = None
        raise errors.from_answer(e.code, parsed, raw.decode("utf-8", "replace")[:200]) from None
    except (urllib.error.URLError, OSError) as e:
        raise errors.TransportError(f"POST {base}/api/aivision/devices: {getattr(e, 'reason', e)}") from None


def list_boards(*, api_base: Optional[str] = None, api_key: Optional[str] = None,
                user_token: Optional[Callable[[], str]] = None) -> list:
    """The AI Vision boards of your active organization on embeddedci.com (``GET
    /api/aivision/devices``): each with ``id``, ``name``, ``online`` and ``connection``
    (``embeddedci:<name>``, what :class:`~.client.AIVision` takes). Credentials as for
    :func:`register_device`."""
    from ..benchpod.server_api import ServerApi
    from . import errors

    base = resolve_api_base(api_base)
    key = api_key or os.environ.get(ENV_API_KEY)
    provider = None if key else (user_token or login_token(base))
    if not key and provider is None:
        raise errors.AuthError("listing boards on embeddedci.com needs an API key with the Control AI Vision "
                               "scope (api_key= or BENCHPOD_API_KEY) or `benchpod login`")
    try:
        api = ServerApi(api_base=base, api_key=key.strip() if key else None, token_provider=provider)
        _, data = api.request("GET", "/aivision/devices")
    except Exception as e:  # ServerApiError, CloudAuthError
        raise errors.AIVisionError(f"embeddedci.com: {e}", status=getattr(e, "status", 0) or 0) from None
    return list((data or {}).get("devices") or [])
