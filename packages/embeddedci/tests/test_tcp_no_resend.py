"""A reused kept connection that drops before any reply byte: only a command that is safe to repeat
is sent again (transport/base.py ``resend_safe``); a hardware command raises a ConnectionClosedError
that says it may have run (a ``sequence`` run ran twice on the bench)."""

import json
import socket
import threading

import pytest

from embeddedci.benchpod.errors import ConnectionClosedError
from embeddedci.benchpod.transport.base import resend_safe
from embeddedci.benchpod.transport.tcp import TcpTransport


class _Pod:
    """Answers the first command of every connection; the second command of the first connection
    is received (and recorded) and then the connection is closed without a reply."""

    def __init__(self):
        self.received = []
        self.accepted = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self._conn, args=(c, self.accepted), daemon=True).start()

    def _conn(self, c, n):
        f = c.makefile("rb")
        try:
            for i, raw in enumerate(f):
                self.received.append(json.loads(raw))
                if n == 1 and i == 1:
                    return
                c.sendall(b'{"status":"ok","data":{"n":%d}}\n' % len(self.received))
        except OSError:
            pass
        finally:
            c.close()


@pytest.fixture
def pod():
    pods = []

    def make():
        p = _Pod()
        pods.append(p)
        return p, TcpTransport(f"127.0.0.1:{p.port}", tls="off", timeout=5, dial_timeout=2)

    yield make
    for p in pods:
        p.sock.close()


def _drop_after_ping(t, req):
    t.command({"cmd": "ping"})
    # Our end looks alive (the pod closes after it reads the next request), so the send succeeds
    # and the connection is lost before any reply byte.
    return t.command(req)


def test_a_read_only_command_is_sent_again(pod):
    p, t = pod()
    reply = _drop_after_ping(t, {"cmd": "status"})
    assert reply["n"] >= 1
    assert [r["cmd"] for r in p.received].count("status") == 2
    assert p.accepted == 2


def test_a_sequence_status_is_sent_again(pod):
    p, t = pod()
    _drop_after_ping(t, {"cmd": "sequence", "op": "status", "run_id": 1})
    assert len(p.received) == 3


@pytest.mark.parametrize("req", [
    {"cmd": "sequence", "op": "run", "async": True},
    {"cmd": "sequence", "op": "abort", "run_id": 1},
    {"cmd": "gpio", "pin": 1, "level": 1},
    {"cmd": "dac_out", "mv": 1000},
])
def test_a_hardware_command_is_not_sent_again(pod, req):
    p, t = pod()
    with pytest.raises(ConnectionClosedError, match="may have run"):
        _drop_after_ping(t, req)
    assert [r["cmd"] for r in p.received].count(req["cmd"]) == 1
    # the connection is dropped: the next command dials again and works
    assert t.command({"cmd": "ping"})["n"] >= 1
    assert p.accepted == 2


def test_the_allowlist():
    assert resend_safe({"cmd": "status"})
    assert resend_safe({"cmd": "sequence", "op": "result", "run_id": 3})
    assert not resend_safe({"cmd": "sequence", "op": "run"})
    assert not resend_safe({"cmd": "sequence"})
    assert not resend_safe({"cmd": "sequence", "op": "something_new"})
    assert not resend_safe({"cmd": "gpio", "pin": 1})
    assert not resend_safe({})
