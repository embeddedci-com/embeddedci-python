"""Synchronous EmbeddedCI RF v1 client. Only a refused cloud credential is refreshed once."""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cellular import NBIoT, SDR


ENV_CONNECTION = "RF_CONNECTION"
ENV_TOKEN = "RF_TOKEN"
ENV_CA_FILE = "RF_CA_FILE"


@dataclass(frozen=True)
class Lease:
    id: str
    who: str
    expires: str
    ttl_s: int


class RFError(Exception):
    def __init__(self, message, code="rf_error", detail=None, status=None):
        super().__init__(message)
        self.message = message
        self.code, self.detail, self.status = code, detail or {}, status or 0


class WiFiAuthError(RFError):
    """The test network rejected the station credentials."""


class FirmwareError(RFError):
    """The configured image, device or physical bootloader could not be verified."""


class TransportError(RFError): pass
class AuthError(RFError): pass
class BusyError(RFError): pass
class WaitTimeout(RFError): pass
class NotFoundError(RFError): pass
class BadRequestError(RFError): pass
class LeaseError(RFError): pass
class EventGap(RFError): pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid agent handle")
    return value


def _ms(seconds):
    if not 0.001 <= seconds <= 90:
        raise ValueError("timeout must be between 1 ms and 90 seconds")
    return round(seconds * 1000)


def _one(items):
    if len(items) != 1:
        raise NotFoundError(f"expected exactly one match, got {len(items)}")
    return items[0]


def discover(timeout=2):
    """Return candidate HTTPS origins. Discovery never authenticates an agent."""
    from zeroconf import ServiceBrowser, Zeroconf

    class Listener:
        def __init__(self):
            self.found = {}

        def add_service(self, zc, kind, name):
            info = zc.get_service_info(kind, name)
            if info and info.server:
                self.found[name] = f"https://{info.server.rstrip('.')}:{info.port}"

        update_service = add_service

        def remove_service(self, zc, kind, name):
            self.found.pop(name, None)

    listener = Listener()
    with Zeroconf() as zc:
        browser = ServiceBrowser(zc, "_benchpod-rf._tcp.local.", listener)
        time.sleep(timeout)
        browser.cancel()
    return sorted(set(listener.found.values()))


def resolve_connection(connection: str | None = None) -> str:
    """Resolve an HTTPS host or discovery result. HTTP is limited to local simulation."""
    origin = (connection or os.getenv(ENV_CONNECTION, "")).strip()
    if not origin:
        raise ValueError("set RF_CONNECTION or supply an RF agent")
    if origin == "discover":
        origin = _one(discover())
    url = urllib.parse.urlsplit(origin if "://" in origin else "https://" + origin)
    if (not url.hostname or url.username is not None or url.path not in ("", "/")
            or url.query or url.fragment or url.port == 0):
        raise ValueError("expected an RF host or origin")
    if url.scheme != "https":
        if url.scheme != "http" or not ipaddress.ip_address(url.hostname).is_loopback:
            raise ValueError("plaintext RF requires numeric loopback")
    return f"{url.scheme}://{url.netloc}" + (":8444" if url.port is None else "")


class RF:
    """An EmbeddedCI RF connection. All radios share one agent lease."""

    def __init__(self, connection: str | None = None, *, token: str | None = None,
                 timeout: float = 30.0, lease: str | None = None, lease_ttl_s: int = 300,
                 lease_wait: float = 0.0, ca_file=None, ttl: int | None = None,
                 api_base: str | None = None, api_key: str | None = None,
                 cloud_token: str | None = None, cloud_user_token=None):
        from embeddedci import _agent_cloud as cloud

        conn = connection if connection is not None else os.getenv(ENV_CONNECTION)
        self.cloud_name = cloud.cloud_name(conn)
        if (conn or "").strip().lower().startswith(cloud.CLOUD_PREFIX) and (
                self.cloud_name in (None, ".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", self.cloud_name or "")):
            raise ValueError("invalid RF cloud device name")
        self._cloud = None
        if self.cloud_name:
            base = cloud.resolve_api_base(api_base)
            parsed = urllib.parse.urlsplit(base)
            if (parsed.username is not None or not parsed.hostname or parsed.query or parsed.fragment
                    or parsed.path or not (parsed.scheme == "https" or
                    parsed.scheme == "http" and ipaddress.ip_address(parsed.hostname).is_loopback)):
                raise ValueError("expected HTTPS API origin or HTTP loopback")
            self._cloud = cloud.CloudSession(base, api_key=api_key, token=cloud_token, user_token=cloud_user_token)
            self.url = base + "/api/cloud/rf/" + urllib.parse.quote(self.cloud_name, safe="")
            token = None
        else:
            self.url = resolve_connection(connection)
            token = token if token is not None else os.getenv(ENV_TOKEN)
            if not token:
                raise AuthError("RF token required")
        self.timeout = timeout
        self.origin = self.url
        self._held = None
        self._opener = urllib.request.build_opener(
            _NoRedirect(), urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file or (None if self._cloud else os.getenv(ENV_CA_FILE)))))
        self._token = token
        self._lease = None
        self._lost = None
        self._stop = threading.Event()
        self._thread = None
        self._closed = False
        if lease:
            self.acquire_lease(lease, ttl_s=lease_ttl_s if ttl is None else ttl, wait=lease_wait)

    def _call(self, path, body=None, method=None, *, timeout=None, cleanup=False, refreshed=False):
        if self._closed:
            raise LeaseError("RF client closed")
        if self._lost and not cleanup:
            raise LeaseError("RF lease renewal failed") from self._lost
        url = self.origin + "/api/v1" + path
        lease_call = self._cloud and path.startswith("/lease")
        if lease_call:
            url = self._cloud.api_base + "/api/cloud/devices" + path + "?device=" + self.cloud_name
        try:
            credential = self._cloud.token() if self._cloud else self._token
        except Exception as exc:
            raise AuthError(f"EmbeddedCI sign-in failed: {exc}") from None
        headers = {"Authorization": "Bearer " + credential, "Content-Type": "application/json"}
        if self._cloud:
            from ..benchpod.cloud_auth import USER_AGENT
            headers["User-Agent"] = USER_AGENT
        if self._lease and not lease_call:
            headers["X-Benchpod-Lease" if self._cloud else "X-Lease-Id"] = self._lease
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        request = urllib.request.Request(url, data, headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout if timeout is None else timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    err = json.load(exc)["error"]
                except (ValueError, KeyError, TypeError):
                    err = {}
            if exc.code == 401 and self._cloud and not refreshed and self._cloud.invalidate():
                return self._call(path, body, method, timeout=timeout, cleanup=cleanup, refreshed=True)
            if not isinstance(err, dict):
                err = {"message": str(err)}
            if self._cloud and exc.code == 409 and lease_call:
                raise BusyError(err.get("message", "RF busy"), "busy", status=409) from None
            code = err.get("code", "http_error")
            cls = {"wifi_auth_failed": WiFiAuthError, "bootloader_required": FirmwareError,
                   "digest_mismatch": FirmwareError, "dfu_failed": FirmwareError,
                   "not_staged": FirmwareError, "invalid_image": FirmwareError,
                   "busy": BusyError, "event_gap": EventGap, "lease_required": LeaseError,
                   "stale_handle": LeaseError}.get(code) or {
                401: AuthError, 403: AuthError, 404: NotFoundError, 408: WaitTimeout,
                422: BadRequestError}.get(exc.code, RFError)
            raise cls(err.get("message", "RF request failed"), code, err.get("detail"), exc.code) from None
        except (OSError, ValueError) as exc:
            raise TransportError("RF request failed; check state before retrying") from exc

    def status(self):
        return self._call("/status")

    def capabilities(self):
        return self._call("/capabilities")["capabilities"]

    def radio(self, radio_id):
        return self._call("/radios/" + _id(radio_id))

    def events(self, after=0, limit=100):
        return self._call("/events?" + urllib.parse.urlencode({"after": after, "limit": limit}))

    def has(self, capability: str) -> bool:
        return capability in self.capabilities()

    def lease(self) -> Lease | None:
        return self._held if self._lost is None else None

    def acquire_lease(self, who: str, *, ttl_s: int = 300, renew: bool = True,
                      wait: float = 0.0) -> Lease:
        """Take one lease across all radios, optionally waiting for a busy bench."""
        if self._lease or type(ttl_s) is not int or not 3 <= ttl_s <= 86400:
            raise LeaseError("expected an unleased client and TTL of 3 to 86400 seconds")
        body = {"who": who, "ttl_s": ttl_s}

        requested = secrets.token_hex(16)

        def take(timeout):
            if self._cloud:
                path = "/lease/renew" if self._lease else "/lease"
                data = self._call(path, {"lease_id": requested, "ttl_seconds": ttl_s, "run_label": who},
                                  timeout=timeout)
                if data["lease_id"] != requested or data["ttl_seconds"] <= 0:
                    raise LeaseError("cloud lease was not confirmed")
                return Lease(requested, who, data["expires_at"], data["ttl_seconds"])
            data = self._call("/lease", body, timeout=timeout)
            return Lease(_id(data["lease_id"]), data["who"], data["expires"], data["ttl_s"])

        deadline = time.monotonic() + wait
        while True:
            try:
                current = take(self.timeout)
                break
            except BusyError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.5, remaining))
        self._lease, self._held = current.id, current
        self._stop.clear()

        def renew_loop():
            while not self._stop.wait(current.ttl_s / 3):
                try:
                    new = take(min(current.ttl_s / 3, 10))
                    if new.id != current.id:
                        raise LeaseError("RF lease changed")
                    self._held = new
                except Exception as exc:
                    self._lost = exc
                    return

        if renew:
            self._thread = threading.Thread(target=renew_loop, daemon=True, name="rf-lease")
            self._thread.start()
        return current

    def acquire(self, who, ttl=300):
        """Compatibility alias. New code can use acquire_lease."""
        self.acquire_lease(who, ttl_s=ttl)
        return self

    def release_lease(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()
            self._thread = None
        try:
            if self._lease and self._cloud:
                self._call("/lease/release", {"lease_id": self._lease}, cleanup=True)
            elif self._lease:
                self._call("/lease/" + self._lease, method="DELETE", cleanup=True)
        finally:
            self._lease = self._held = self._lost = None

    def close(self):
        if not self._closed:
            try:
                self.release_lease()
            finally:
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_):
        try:
            self.close()
        except RFError:
            if exc_type is None:
                raise

    def radios(self, *, kind: str | None = None) -> list[dict]:
        return [r for r in self.status()["radios"] if kind is None or r["kind"] == kind]

    def firmware(self, radio_id="ble1"):
        """Inspect the current and locally staged firmware."""
        return self._call("/radios/" + _id(radio_id) + "/firmware")

    def update_firmware(self, sha256: str, *, radio_id="ble1", verify_only=False):
        """Apply an operator-staged Nordic image with a fresh lease and physical DFU."""
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ValueError("expected SHA-256 hex digest")
        return self._call("/radios/" + _id(radio_id) + "/firmware/update",
                          {"sha256": sha256.lower(), "verify_only": verify_only}, timeout=95)

    def _sdr_radio(self, radio_id, role):
        radios = [r for r in self.radios(kind="sdr") if r["state"] == "available"
                  and any(c.startswith(role + ".") for c in r["capabilities"])]
        if radio_id is not None:
            radios = [r for r in radios if r["id"] == _id(radio_id)]
        return _one(radios)

    def nbiot(self, radio_id: str | None = None) -> NBIoT:
        """Select one NB-IoT endpoint on this RF agent."""
        from .cellular import NBIoT
        return NBIoT(self, self._sdr_radio(radio_id, "nbiot"))

    def sdr(self, radio_id: str | None = None) -> SDR:
        """Select one sample receiver on this RF agent."""
        from .cellular import SDR
        return SDR(self, self._sdr_radio(radio_id, "sdr"))

    def ble(self, radio_id="ble1"):
        return BLE(self, "/radios/" + _id(radio_id) + "/ble")

    def wifi(self, radio_id=None, *, role=None):
        """Select by ID or by one unambiguous station/AP capability. Default to wifi1."""
        if role is not None:
            if radio_id is not None or role not in ("station", "ap"):
                raise ValueError("select one radio ID or role='station' or role='ap'")
            radio_id = _one([r["id"] for r in self.radios(kind="wifi")
                             if "wifi." + role in r["capabilities"]])
        if radio_id is None:
            radio_id = "wifi1"
        return WiFi(self, "/radios/" + _id(radio_id) + "/wifi")


class _Endpoint:
    def __init__(self, rf, path):
        self.rf, self.path = rf, path

    def _post(self, path, timeout, **kwargs):
        return self.rf._call(self.path + path, dict(kwargs, timeout_ms=_ms(timeout)), timeout=timeout + 5)


class BLE(_Endpoint):
    def scan(self, name="", timeout=5, active=True):
        return self._post("/scan", timeout, name=name, active=active)["devices"]

    def find_one(self, *, address=None, address_type=None, **kwargs):
        """Filter allowlisted scan results by public or random address."""
        if address_type not in (None, "public", "random"):
            raise ValueError("expected public or random address type")
        return _one([d for d in self.scan(**kwargs)
                     if (address is None or d["address"].lower() == address.lower())
                     and (address_type is None or d["address_type"] == address_type)])

    def connect(self, device, timeout=8, max_attempts=1):
        info = self._post("/connections", timeout, device_id=device["device_id"], max_attempts=max_attempts)
        return Link(self.rf, self.path + "/connections/" + _id(info["connection_id"]), info)

    def marker(self, width_us=100):
        """After scan, pulse the Nordic timing pin and restore automatic event pulses."""
        return self.rf._call(self.path + "/marker", {"width_us": width_us})

    def unpair(self, device):
        return self.rf._call(self.path + "/bonds/" + _id(device["device_id"]), method="DELETE")


class Resource(_Endpoint):
    def __init__(self, rf, path, info):
        super().__init__(rf, path)
        self.info, self.closed = info, False

    def status(self):
        return self.rf._call(self.path)

    def close(self):
        if not self.closed:
            self.rf._call(self.path, method="DELETE")
            self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_):
        try:
            self.close()
        except RFError:
            if exc_type is None:
                raise


class Link(Resource):
    def discover(self):
        return Database(self, self.rf._call(self.path + "/discover", {})["services"])

    def pair(self, level=2, timeout=30):
        return self._post("/pair", timeout, level=level)

    def drop(self, mode="terminate"):
        result = self.rf._call(self.path + "/drop", {"mode": mode})
        self.closed = True
        return result


@dataclass
class Database:
    link: Link
    services: list

    def characteristic(self, uuid, *, service=None, characteristic_id=None):
        items = [c for s in self.services if not service or s["uuid"] == service.lower()
                 for c in s["characteristics"] if c["uuid"] == uuid.lower() and
                 (characteristic_id is None or c["characteristic_id"] == characteristic_id)]
        return Characteristic(self.link, _one(items))


@dataclass
class Characteristic:
    link: Link
    info: dict

    def read(self):
        response = self.link.rf._call(self.link.path + "/read", {"characteristic_id": self.info["characteristic_id"]})
        return base64.b64decode(response["value_b64"], validate=True)

    def write(self, value: bytes, with_response=True):
        return self.link.rf._call(self.link.path + "/write", {
            "characteristic_id": self.info["characteristic_id"],
            "value_b64": base64.b64encode(value).decode(), "with_response": with_response})

    @contextmanager
    def notifications(self, mode="notify"):
        path = self.link.path + "/subscriptions/" + _id(self.info["characteristic_id"])
        response = self.link.rf._call(path, {"mode": mode}, "PUT")
        try:
            yield Notifications(self, response["cursor"])
        finally:
            if not self.link.closed:
                self.link.rf._call(path, method="DELETE")


@dataclass
class Notification:
    value: bytes
    data: dict


@dataclass
class Notifications:
    characteristic: Characteristic
    cursor: int

    def next(self, timeout=5):
        deadline = time.monotonic() + timeout
        ch = self.characteristic
        while time.monotonic() < deadline:
            page = ch.link.rf.events(self.cursor)
            for event in page["events"]:
                data = event["data"]
                self.cursor = data["seq"]
                if (event["topic"] == "ble" and data["type"] == "notification"
                        and data["connection_id"] == ch.link.info["connection_id"]
                        and data["characteristic_id"] == ch.info["characteristic_id"]):
                    return Notification(base64.b64decode(data["value_b64"], validate=True), data)
            time.sleep(.025)
        raise WaitTimeout("notification timeout", "timeout")


class Station(Resource):
    def echo(self, nonce: bytes, timeout=3):
        """Verify the AP's one-run UDP nonce. Returns measured round-trip microseconds."""
        return self._post("/echo", timeout, echo_nonce_b64=base64.b64encode(nonce).decode())


class WiFi(_Endpoint):
    def find_one(self, *, ssid, bssid=None, **kwargs):
        """Select a unique network, optionally pinning a known access point."""
        return _one([n for n in self.scan(ssid, **kwargs)
                     if bssid is None or n["bssid"].lower() == bssid.lower()])

    def scan(self, ssid="", channel=0, timeout=10):
        return self._post("/scan", timeout, ssid=ssid, channel=channel)["devices"]

    def connect(self, network, *, passphrase, timeout=20):
        info = self._post("/connections", timeout, network_id=network["network_id"],
                          security=network["security"], passphrase=passphrase)
        return Station(self.rf, self.path + "/connections/" + _id(info["connection_id"]), info)

    def ap(self, ssid, *, passphrase, channel=6, nonce=None, timeout=25, security="wpa2-psk"):
        if nonce is None:
            nonce = secrets.token_bytes(16)
        info = self._post("/aps", timeout, ssid=ssid, passphrase=passphrase, security=security,
                          channel=channel, echo_nonce_b64=base64.b64encode(nonce).decode())
        ap = Resource(self.rf, self.path + "/aps/" + _id(info["ap_id"]), info)
        ap.nonce = nonce
        return ap
