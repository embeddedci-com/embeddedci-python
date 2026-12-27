"""The TCP transport's kept command connection (transport/tcp.py): one connection for many
commands, a connection the pod closed is dialed again, a reused connection lost before the reply
is retried once, commands from several threads share it in order."""

import json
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
            for raw in f:
                self.commands += 1
                n = json.loads(raw).get("n", self.commands)
                what = self.plan.pop(0) if self.plan else "ok"
                if what == "reset":
                    c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
                    return
                if isinstance(what, threading.Event):
                    if not what.wait(3):
                        return
                if what == "slow":
                    time.sleep(0.3)
                if what == "double":  # a reply with a line too many
                    c.sendall(b'{"status":"ok","data":%d}\n{"status":"ok","data":-1}\n' % n)
                    continue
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


def test_a_second_thread_shares_the_kept_connection(pod):
    p, t = pod(["slow"])
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("a", t.command({"cmd": "slow"})))
    th.start()
    time.sleep(0.1)  # the first command waits for its slow reply
    t0 = time.monotonic()
    assert t.command({"cmd": "ping"}) == 2  # sent at once, answered after the slow one
    th.join()
    assert out["a"] == 1
    assert p.accepted == 1 and t.command_dials == 1
    assert time.monotonic() - t0 < 1.0


def test_many_threads_pipeline_on_one_connection(pod):
    p, t = pod()
    errors, got = [], {}

    def worker(k):
        try:
            got[k] = [t.command({"cmd": "ping", "n": k * 100 + i}) for i in range(10)]
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ths = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    assert not errors
    assert got == {k: [k * 100 + i for i in range(10)] for k in range(8)}  # every reply to its own request
    assert p.accepted == 1 and p.commands == 80


def test_requests_waiting_on_a_lost_connection_fail_and_the_next_one_dials(pod):
    p, t = pod(["ok", "slow", "reset"])
    assert t.command({"cmd": "ping"}) == 1
    out = {}

    def run(name, req):
        try:
            out[name] = t.command(req)
        except ConnectionClosedError as exc:
            out[name] = exc

    a = threading.Thread(target=run, args=("a", {"cmd": "slow"}))
    a.start()
    time.sleep(0.05)
    b = threading.Thread(target=run, args=("b", {"cmd": "lost"}))
    b.start()
    a.join()
    b.join()
    assert out["a"] == 2
    assert isinstance(out["b"], ConnectionClosedError)  # in flight behind another: not resent
    assert t.command({"cmd": "ping"}) == 4
    assert p.accepted == 2


def test_connections_have_tcp_keepalive(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    assert t._cmd_sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)


def test_a_reply_line_too_many_is_not_read_as_the_next_reply(pod, caplog):
    p, t = pod(["double"])
    assert t.command({"cmd": "double"}) == 1
    time.sleep(0.05)
    with caplog.at_level("WARNING"):
        assert t.command({"cmd": "ping"}) == 2  # not the stray -1
    assert p.accepted == 2


def test_drop_connection_closes_the_kept_socket_and_the_next_command_dials_again(pod):
    """What the sequence SDK does on Ctrl-C in a sync run: the pod must see the link close."""
    p, t = pod()
    assert t.command({"cmd": "x", "n": 1}) == 1
    t.drop_connection()
    t.drop_connection()                          # nothing left to drop: harmless
    assert t._cmd_sock is None
    assert t.command({"cmd": "x", "n": 2}) == 2
    assert p.accepted == 2
    t.close()


def test_ordered_writes_overlap_replies_and_release_on_failure(pod):
    release = threading.Event()
    p, t = pod([release])
    before, first, second = (threading.Event() for _ in range(3))
    replies = {}

    def push(n, prior, sent):
        with t._ordered_send(prior, sent):
            replies[n] = t.command({"cmd": "ping"})

    b = threading.Thread(target=push, args=(2, first, second))
    a = threading.Thread(target=push, args=(1, before, first))
    b.start()
    a.start()
    with pytest.raises(ValueError), t._ordered_send(None, before):
        raise ValueError("encode failed")
    try:
        assert second.wait(2)
        assert not replies
    finally:
        release.set()
    a.join(2)
    b.join(2)
    assert replies == {1: 1, 2: 2}
    assert p.accepted == 1
