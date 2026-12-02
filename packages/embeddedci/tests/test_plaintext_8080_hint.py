"""A reset on the first request to plaintext :8080 names the HTTPS-only pod; an unreadable status is
not reported as "no lease support"."""

from __future__ import annotations

import logging

import pytest

from embeddedci.benchpod import BenchPod, pod_lease
from embeddedci.benchpod.capabilities import Capabilities
from embeddedci.benchpod.errors import ConnectionClosedError, TransportError
from embeddedci.benchpod.transport.tcp import TcpTransport


def _reset(self, req, timeout):
    raise ConnectionClosedError("status: the connection was lost ([Errno 54] Connection reset by peer)")


@pytest.fixture
def reset_pod(monkeypatch):
    monkeypatch.setattr(TcpTransport, "_command_kept", _reset)


def test_reset_on_first_plaintext_request_says_https_only(reset_pod):
    t = TcpTransport("192.168.1.150:8080")
    with pytest.raises(ConnectionClosedError) as ei:
        t.command({"cmd": "status"})
    msg = str(ei.value)
    assert "Connection reset by peer" in msg
    assert "TLS only (HTTPS-only)" in msg and "drop the :8080" in msg and ":8443" in msg


def test_no_hint_on_the_usb_link(reset_pod):
    t = TcpTransport("10.237.0.1:8080")
    with pytest.raises(ConnectionClosedError) as ei:
        t.command({"cmd": "status"})
    assert "HTTPS-only" not in str(ei.value)


def test_no_hint_after_a_reply_arrived(monkeypatch):
    t = TcpTransport("192.168.1.150:8080")
    monkeypatch.setattr(TcpTransport, "_command_kept", lambda self, req, timeout: type(
        "R", (), {"ok": True, "data": {}, "status": "ok"})())
    monkeypatch.setattr(TcpTransport, "_raise_for_status", lambda self, reply, cmd=None: None)
    t.command({"cmd": "ping"})
    monkeypatch.setattr(TcpTransport, "_command_kept", _reset)
    with pytest.raises(ConnectionClosedError) as ei:
        t.command({"cmd": "status"})
    assert "HTTPS-only" not in str(ei.value)


def test_no_hint_on_another_port(reset_pod):
    t = TcpTransport("192.168.1.150:9000")
    with pytest.raises(TransportError) as ei:
        t.command({"cmd": "status"})
    assert "HTTPS-only" not in str(ei.value)


def test_unknown_capabilities_do_not_claim_no_lease_support(monkeypatch, caplog):
    monkeypatch.setenv(pod_lease.LEASE_ENV, "L-abc")
    with caplog.at_level(logging.WARNING):
        assert pod_lease.open_pod_lease(object(), supported=None, purpose=None, ttl_s=60, wait=0) is None
    text = caplog.text
    assert "unknown" in text and "no lease support" not in text


def test_known_missing_lease_still_warns(monkeypatch, caplog):
    monkeypatch.setenv(pod_lease.LEASE_ENV, "L-abc")
    with caplog.at_level(logging.WARNING):
        assert pod_lease.open_pod_lease(object(), supported=False, purpose=None, ttl_s=60, wait=0) is None
    assert "no lease support" in caplog.text


class _NoStatusPod(BenchPod):
    def __init__(self, caps):
        self._transport = TcpTransport("192.168.1.150:8080")
        self._caps_stub = caps
        self._pod_lease = "unset"

    @property
    def capabilities(self):  # type: ignore[override]
        return self._caps_stub


def test_take_pod_lease_with_empty_capabilities_is_unknown(monkeypatch, caplog):
    monkeypatch.setenv(pod_lease.LEASE_ENV, "L-abc")
    pod = _NoStatusPod(Capabilities.from_status({}))
    with caplog.at_level(logging.WARNING):
        pod._take_pod_lease(None, 60, 0)
    assert pod._pod_lease is None
    assert "unknown" in caplog.text and "no lease support" not in caplog.text
