"""The TCP transport's kept command connection (transport/tcp.py): one connection for many
commands, a connection the pod closed is dialed again, a reused connection lost before the reply
is retried once, a second thread gets a connection of its own."""

import socket
import threading
import time

import pytest

from embeddedci.benchpod.errors import ConnectionClosedError
from embeddedci.benchpod.transport.tcp import TcpTransport


class _Pod:
    """A plaintext JSON server. ``plan`` says what to do with the n-th command over all
    connections: "ok", "close" (answer, then close), "reset" (close without answering),
    "slow" (answer after 0.3 s)."""

    def __init__(self, plan=None):
        self.plan = list(plan or [])
        self.accepted = 0
        self.commands = 0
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
            threading.Thread(target=self._conn, args=(c,), daemon=True).start()

    def _conn(self, c):
        f = c.makefile("rb")
        try:
            for _ in f:
                self.commands += 1
                n = self.commands
                what = self.plan.pop(0) if self.plan else "ok"
                if what == "reset":
                    c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
                    return
                if what == "slow":
                    time.sleep(0.3)
                c.sendall(b'{"status":"ok","data":%d}\n' % n)
                if what == "close":
                    return
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()


@pytest.fixture
def pod():
    pods = []

    def make(plan=None):
        p = _Pod(plan)
        pods.append(p)
        return p, TcpTransport(f"127.0.0.1:{p.port}", tls="off", timeout=5, dial_timeout=2)

    yield make
    for p in pods:
        p.close()


def test_commands_share_one_connection(pod):
    p, t = pod()
    assert [t.command({"cmd": "ping"}) for _ in range(5)] == [1, 2, 3, 4, 5]
    assert p.accepted == 1 and t.command_dials == 1
    t.close()
    assert t.command({"cmd": "ping"}) == 6
    assert p.accepted == 2


def test_a_connection_the_pod_closed_is_dialed_again(pod):
    p, t = pod(["close"])
    assert t.command({"cmd": "ping"}) == 1
    time.sleep(0.05)  # the FIN arrives
    assert t.command({"cmd": "ping"}) == 2
    assert p.accepted == 2 and p.commands == 2  # sent once, on the new connection


def test_a_reused_connection_lost_before_the_reply_is_retried_once(pod):
    p, t = pod(["ok", "reset"])
    assert t.command({"cmd": "ping"}) == 1
    assert t.command({"cmd": "ping"}) == 3  # the pod saw it twice: once lost, once answered
    assert p.accepted == 2


def test_a_fresh_connection_lost_before_the_reply_is_not_retried(pod):
    p, t = pod(["reset"])
    with pytest.raises(ConnectionClosedError):
        t.command({"cmd": "ping"})
    assert p.commands == 1
    assert t.command({"cmd": "ping"}) == 2  # and the next command starts again


def test_a_second_thread_gets_its_own_connection(pod):
    p, t = pod(["slow"])
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("a", t.command({"cmd": "slow"})))
    th.start()
    time.sleep(0.1)  # the first command holds the kept connection
    assert t.command({"cmd": "ping"}) == 2
    th.join()
    assert out["a"] == 1
    assert p.accepted == 2
    assert t.command({"cmd": "ping"}) == 3  # the kept one is used again
    assert p.accepted == 2
