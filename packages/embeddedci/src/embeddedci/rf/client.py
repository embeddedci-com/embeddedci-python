"""Synchronous BenchPod RF v1 client. No requests are retried implicitly."""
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


class RFError(Exception):
    def __init__(self, message, code="rf_error", detail=None, status=None):
        super().__init__(message)
        self.code, self.detail, self.status = code, detail or {}, status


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


class RF:
    """Use RF_CONNECTION, RF_TOKEN and optionally RF_CA_FILE, or pass explicit values."""

    def __init__(self, connection=None, *, token=None, lease=None, ttl=300, ca_file=None):
        origin = connection or os.getenv("RF_CONNECTION")
        token = token or os.getenv("RF_TOKEN")
        if not origin or not token:
            raise AuthError("RF connection and token required")
        if origin == "discover":
            origin = _one(discover())
        url = urllib.parse.urlsplit(origin if "://" in origin else "https://" + origin)
        if not url.hostname or url.username is not None or url.path not in ("", "/") or url.query or url.fragment:
            raise ValueError("expected an RF host or origin")
        if url.scheme != "https":
            if url.scheme != "http" or not ipaddress.ip_address(url.hostname).is_loopback:
                raise ValueError("plaintext RF requires numeric loopback")
        self.origin = f"{url.scheme}://{url.netloc}" + (":8444" if url.port is None else "")
        self._opener = urllib.request.build_opener(
            _NoRedirect(), urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file or os.getenv("RF_CA_FILE"))))
        self._token = token
        self._lease = None
        self._lost = None
        self._stop = threading.Event()
        self._thread = None
        self._closed = False
        if lease:
            self.acquire(lease, ttl)

    def _call(self, path, body=None, method=None, *, timeout=15, cleanup=False):
        if self._closed:
            raise LeaseError("RF client closed")
        if self._lost and not cleanup:
            raise LeaseError("RF lease renewal failed") from self._lost
        headers = {"Authorization": "Bearer " + self._token, "Content-Type": "application/json"}
        if self._lease:
            headers["X-Lease-Id"] = self._lease
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        request = urllib.request.Request(self.origin + "/api/v1" + path, data, headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    err = json.load(exc)["error"]
                except (ValueError, KeyError, TypeError):
                    err = {}
            code = err.get("code", "http_error")
            cls = {"busy": BusyError, "event_gap": EventGap, "lease_required": LeaseError,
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

    def acquire(self, who, ttl=300):
        if self._lease or not isinstance(ttl, int) or not 3 <= ttl <= 86400:
            raise LeaseError("expected an unleased client and TTL of 3 to 86400 seconds")
        body = {"who": who, "ttl_s": ttl}
        self._lease = _id(self._call("/lease", body)["lease_id"])

        def renew():
            while not self._stop.wait(ttl / 3):
                try:
                    if self._call("/lease", body, timeout=min(ttl / 3, 10))["lease_id"] != self._lease:
                        raise LeaseError("RF lease changed")
                except Exception as exc:
                    self._lost = exc
                    return

        self._thread = threading.Thread(target=renew, daemon=True, name="rf-lease")
        self._thread.start()
        return self

    def close(self):
        if self._closed:
            return
        self._stop.set()
        if self._thread:
            self._thread.join()
        try:
            if self._lease:
                self._call("/lease/" + self._lease, method="DELETE", cleanup=True)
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

    def ble(self, radio_id="ble1"):
        return BLE(self, "/radios/" + _id(radio_id) + "/ble")

    def wifi(self, radio_id="wifi1"):
        return WiFi(self, "/radios/" + _id(radio_id) + "/wifi")


class _Endpoint:
    def __init__(self, rf, path):
        self.rf, self.path = rf, path

    def _post(self, path, timeout, **kwargs):
        return self.rf._call(self.path + path, dict(kwargs, timeout_ms=_ms(timeout)), timeout=timeout + 5)


class BLE(_Endpoint):
    def scan(self, name="", timeout=5, active=True):
        return self._post("/scan", timeout, name=name, active=active)["devices"]

    def find_one(self, **kwargs):
        return _one(self.scan(**kwargs))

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
