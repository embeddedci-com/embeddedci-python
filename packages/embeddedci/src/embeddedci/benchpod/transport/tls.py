"""The pod's LAN API over TLS, as ``benchpod`` does it (its ``tcpclient/tls.go``).

The pod serves the API on TCP 8443 with TLS 1.2 and its own certificate (self-signed on first
boot, or one the user installed). Firmware 4.0 serves only that on Ethernet and Wi-Fi by default
(HTTPS-only); plaintext 8080 stays on its USB network adapter. How :class:`~.tcp.TcpTransport`
connects in ``"auto"`` (the default):

- port 8443 (the default for a LAN address, see :func:`~..connection.default_port`): TLS.
- any other port given explicitly (``host:8080``), and the pod's USB network adapter
  (10.237.0.0/16, a physical link): plaintext. There is no fallback from TLS to plaintext.

``tls="on"`` sends TLS to 8443 whatever the port; ``"off"`` plaintext (8080 for an address on
8443). ``BENCHPOD_TLS`` sets the mode too.

Trust: the SHA-256 of the pod's certificate (DER) is pinned on first use per address in
``known_pods.json`` next to ``benchpod-cli``'s config (the CLI reads and writes the same file). A
different certificate later raises :class:`~..errors.TlsPinMismatchError`. With a CA file
(``tls_ca`` or ``BENCHPOD_TLS_CA``) the certificate is verified against it and the host name
instead, and nothing is pinned.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import socket
import ssl
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, NamedTuple, Optional, Tuple

from ..cli_config import config_dir
from . import client_identity

PLAIN_PORT = 8080
TLS_PORT = 8443
_USB_LINK = ipaddress.ip_network("10.237.0.0/16")
_lock = threading.Lock()


def tls_mode(value: Optional[str] = None) -> str:
    """``"auto"``, ``"on"`` or ``"off"`` from ``value``, else ``BENCHPOD_TLS``, else ``"auto"``."""
    v = (value if value is not None else os.environ.get("BENCHPOD_TLS", "")).strip().lower()
    if v in ("", "auto"):
        return "auto"
    if v in ("on", "true", "yes", "1"):
        return "on"
    if v in ("off", "false", "no", "0"):
        return "off"
    raise ValueError(f"tls: {v!r} is not auto, on or off")


def is_usb_link(host: str) -> bool:
    """Whether ``host`` is on the pod's USB network adapter."""
    try:
        return ipaddress.ip_address(host) in _USB_LINK
    except ValueError:
        return False


def tls_addr(host: str, port: int) -> Tuple[str, int]:
    """Where a TLS connection to this pod goes, also the key of its pin: ``host:8443`` for the
    default port, else the address as given."""
    return (host, TLS_PORT) if port == PLAIN_PORT else (host, port)


class DialPlan(NamedTuple):
    tls: Optional[Tuple[str, int]]    # None: plaintext
    plain: Optional[Tuple[str, int]]  # None: TLS


def plan(host: str, port: int, mode: str) -> DialPlan:
    """How to reach ``host:port`` in ``mode`` (see the module docstring): exactly one of TLS or
    plaintext, never both."""
    if mode == "off":
        return DialPlan(None, (host, PLAIN_PORT if port == TLS_PORT else port))
    if mode == "on" or port == TLS_PORT:
        return DialPlan(tls_addr(host, port), None)
    return DialPlan(None, (host, port))


# -- pins ---------------------------------------------------------------------------------------


def pin_store_path() -> Path:
    """``known_pods.json`` in ``benchpod-cli``'s config directory."""
    return config_dir() / "known_pods.json"


def _key(host: str, port: int) -> str:
    h, p = tls_addr(host, port)
    return f"[{h}]:{p}" if ":" in h else f"{h}:{p}"


def _load(path: Path) -> Dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"version": 1, "pods": {}}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a JSON object")
    data.setdefault("version", 1)
    if not isinstance(data.get("pods"), dict):
        data["pods"] = {}
    return data


def _save(path: Path, data: Dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".known_pods-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_pin(host: str, port: int = TLS_PORT) -> Optional[str]:
    """The pinned SHA-256 (lowercase hex) for the pod at ``host``, if any."""
    with _lock:
        try:
            pod = _load(pin_store_path())["pods"].get(_key(host, port))
        except (OSError, ValueError):
            return None
    return pod.get("sha256") if isinstance(pod, dict) else None


def set_pin(host: str, sha256: str, port: int = TLS_PORT, subject: str = "") -> None:
    """Pin ``sha256`` for the pod at ``host`` (what ``benchpod lan-tls trust`` does)."""
    _sessions.clear()
    with _lock:
        path = pin_store_path()
        data = _load(path)
        data["pods"][_key(host, port)] = {
            "sha256": sha256.lower(),
            "subject": subject,
            "added": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        _save(path, data)


def delete_pin(host: str, port: int = TLS_PORT) -> bool:
    """Forget the pod's pin. ``False`` when there was none."""
    with _lock:
        path = pin_store_path()
        data = _load(path)
        if data["pods"].pop(_key(host, port), None) is None:
            return False
        _save(path, data)
        return True


def fingerprint(der: bytes) -> str:
    """Lowercase hex SHA-256 of a certificate (DER): the value the pod reports as ``sha256``."""
    return hashlib.sha256(der).hexdigest()


def _check_pin(host: str, port: int, der: bytes, version: Optional[str] = None) -> None:
    """Pin on first use, else check: the pinned certificate, or the next one announced with
    ``trust_lan_tls(..., keep_old=True)`` (then it becomes the pin). A pod that once spoke TLS 1.3 may
    not fall back to TLS 1.2 (``"tls": "1.3"`` in its entry)."""
    from ..errors import TlsDowngradeError, TlsPinMismatchError

    got = fingerprint(der)
    with _lock:
        path = pin_store_path()
        data = _load(path)
        key = _key(host, port)
        pod = data["pods"].get(key)
        if isinstance(pod, dict) and pod.get("sha256"):
            changed = False
            if pod["sha256"].lower() != got:
                nxt = str(pod.get("sha256_next") or "").lower()
                if nxt != got:
                    raise TlsPinMismatchError(key, pod["sha256"].lower(), got)
                pod["sha256"] = got  # the announced next certificate is in use now
                pod.pop("sha256_next", None)
                changed = True
            if version == "TLSv1.2" and pod.get("tls") == "1.3":
                raise TlsDowngradeError(
                    f"the pod at {key} spoke TLS 1.3 before and now offers TLS 1.2: if its firmware "
                    f"went back to 4.0.7 or older, trust it again (benchpod lan-tls trust); otherwise "
                    f"something on the network is forcing the older version")
            if version == "TLSv1.3" and pod.get("tls") != "1.3":
                pod["tls"] = "1.3"
                changed = True
            if changed:
                _save(path, data)
            return
        entry = {"sha256": got, "subject": "",
                 "added": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if version == "TLSv1.3":
            entry["tls"] = "1.3"
        data["pods"][key] = entry
        _save(path, data)


# -- the handshake ------------------------------------------------------------------------------


#: One SSLContext per CA mode (a session can only resume on the context that made it), and the
#: last session per pod address: the pod resumes sessions (TLS 1.2 by ticket or id, TLS 1.3 by
#: ticket), so later connections skip its ~460 ms ECDHE + ECDSA. A resumed session proves the same
#: server as the full handshake whose certificate was pinned.
_contexts: Dict[Tuple[Optional[str], bool], ssl.SSLContext] = {}
_sessions: Dict[Tuple[str, int, Optional[str]], ssl.SSLSession] = {}


#: Most plaintext bytes the SDK puts in one TLS record to the pod. OpenSSL makes one record per
#: ``SSL_write`` of up to 16 KB; the pod's receive buffers are smaller (a later firmware takes 4 KB
#: records), so every write on a pod TLS socket is split into slices of at most this size.
MAX_RECORD_PLAINTEXT = 4096


class _PodSSLSocket(ssl.SSLSocket):
    """An SSLSocket that keeps its session for the next connection once the session can resume.

    A TLS 1.3 server sends its ticket after the handshake, so ``session`` right after connecting
    cannot resume; the ticket is read with the first reply. Set ``_bp_skey`` to keep it then."""

    _bp_skey: Optional[Tuple[str, int, Optional[str]]] = None

    def send(self, data, flags: int = 0) -> int:  # type: ignore[override]
        """At most :data:`MAX_RECORD_PLAINTEXT` bytes per call, so one TLS record. ``sendall``
        (which loops over ``send``) and every caller that handles a short count get the split;
        the caller's locking and timeouts apply to each slice as before."""
        view = memoryview(data)
        if view.nbytes > MAX_RECORD_PLAINTEXT:
            view = view.cast("B")[:MAX_RECORD_PLAINTEXT]
            data = view
        return super().send(data, flags)

    def write(self, data) -> int:  # type: ignore[override]
        view = memoryview(data)
        if view.nbytes > MAX_RECORD_PLAINTEXT:
            data = view.cast("B")[:MAX_RECORD_PLAINTEXT]
        return super().write(data)

    def _bp_keep(self) -> None:
        key = self._bp_skey
        if key is None:
            return
        try:
            s = self.session
        except (OSError, ValueError):
            return
        if s is not None and s.has_ticket:
            _sessions[key] = s
            self._bp_skey = None

    def recv(self, buflen: int = 1024, flags: int = 0) -> bytes:
        data = super().recv(buflen, flags)
        self._bp_keep()
        return data

    def recv_into(self, buffer, nbytes=None, flags: int = 0) -> int:  # type: ignore[override]
        n = super().recv_into(buffer, nbytes, flags)
        self._bp_keep()
        return n


def _context(ca: Optional[str], verify: bool) -> ssl.SSLContext:
    key = (ca if verify else None, verify)
    with _lock:
        ctx = _contexts.get(key)
        if ctx is None:
            if ca and verify:
                ctx = ssl.create_default_context(cafile=ca)
            else:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE  # the pin is the check
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.sslsocket_class = _PodSSLSocket
            # LAN pairing (client_identity.py): firmware 4.0.1+ asks for a client certificate and
            # lets in only paired keys beyond status; older firmware never asks.
            files = client_identity.identity_files()
            if files is not None:
                try:
                    ctx.load_cert_chain(files[0], files[1])
                except (OSError, ssl.SSLError):
                    pass
            _contexts[key] = ctx
        return ctx


def wrap(sock: socket.socket, host: str, port: int, *, ca: Optional[str] = None,
         pin: bool = True, timeout: float = 10.0) -> ssl.SSLSocket:
    """TLS over a connected socket to the pod at ``host:port``.

    With ``ca`` (a PEM file of CA certificates) the certificate chain and host name are verified.
    Otherwise the certificate is checked against (or, on first use, recorded as) the pin; with
    ``pin=False`` any certificate is accepted (to show or trust it) and no session is reused."""
    is_ip = True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_ip = False
    verify = bool(ca and pin)
    ctx = _context(ca, verify)
    skey = (host, port, ca if verify else None)
    session = _sessions.get(skey) if pin else None
    old = sock.gettimeout()
    sock.settimeout(timeout)
    tls = ctx.wrap_socket(sock, server_hostname=host if (verify or not is_ip) else None, session=session)
    try:
        if not verify and pin:
            der = tls.getpeercert(binary_form=True)
            if not der:
                raise ssl.SSLError("the pod sent no certificate")
            _check_pin(host, port, der, tls.version())
    except BaseException:
        _sessions.pop(skey, None)
        tls.close()
        raise
    if pin and tls.session is not None:
        if tls.version() == "TLSv1.3":
            tls._bp_skey = skey  # type: ignore[attr-defined]  # kept on the first read
        else:
            _sessions[skey] = tls.session
    tls.settimeout(old)
    return tls


def forget_sessions() -> None:
    """Drop the resumable sessions (after a pin change, say)."""
    _sessions.clear()


def trust_lan_tls(host: str, port: int = TLS_PORT, *, sha256: Optional[str] = None,
                  keep_old: bool = False, timeout: float = 10.0) -> str:
    """Pin the certificate the pod at ``host`` presents now (after a deliberate change), like
    ``benchpod lan-tls trust``. With ``sha256`` only that certificate is trusted. Returns the
    pinned SHA-256.

    ``keep_old=True`` (with ``sha256``) announces a certificate before the pod uses it, for a planned
    rotation: both are accepted until the pod presents the new one, which then replaces the old pin.
    Nothing is sent to the pod."""
    if keep_old:
        want = (sha256 or "").strip().lower()
        if len(want) != 64 or any(c not in "0123456789abcdef" for c in want):
            raise ValueError("keep_old needs the new certificate's sha256 (64 hex digits)")
        _sessions.clear()
        with _lock:
            path = pin_store_path()
            data = _load(path)
            pod = data["pods"].get(_key(host, port))
            if not isinstance(pod, dict) or not pod.get("sha256"):
                raise ValueError(f"no certificate is pinned for {host}:{port} yet: connect once first")
            pod["sha256_next"] = want
            _save(path, data)
        return want
    der = peer_certificate(host, port, timeout=timeout)
    got = fingerprint(der)
    if sha256 and sha256.strip().lower() != got:
        raise ValueError(f"the pod presents sha256 {got}, not {sha256.strip().lower()}; not trusted")
    set_pin(host, got, port=port)
    return got


def peer_certificate(host: str, port: int = TLS_PORT, *, timeout: float = 10.0) -> bytes:
    """The certificate (DER) the pod at ``host`` presents on its TLS port, unchecked."""
    th, tp = tls_addr(host, port)
    sock = socket.create_connection((th, tp), timeout=timeout)
    try:
        tls = wrap(sock, th, tp, pin=False, timeout=timeout)
    except BaseException:
        sock.close()
        raise
    try:
        der = tls.getpeercert(binary_form=True)
    finally:
        tls.close()
    if not der:
        raise ssl.SSLError("the pod sent no certificate")
    return der
