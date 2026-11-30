"""Captures on the TCP transport's kept command connection (transport/tcp.py): a command, a
capture and another command share one connection; a capture holds the connection exclusively and a
command from another thread meanwhile takes a connection of its own; a
firmware error reply leaves it usable; a connection lost mid-capture is dropped and dialed again."""

import json
import socket
import threading
import time

import pytest

from embeddedci.benchpod.errors import ConnectionClosedError, FirmwareError, TransportTimeout
from embeddedci.benchpod.transport.tcp import TcpTransport


class _Pod:
    """A plaintext JSON server. ``capture`` answers three chunks (0.1 s apart); ``capture_err``
    an error reply; ``capture_drop`` one chunk, then closes the connection; ``capture_hang`` one
    chunk, then nothing. Any other command answers ``{"status":"ok","data":n}``."""

    def __init__(self):
        self.accepted = 0
        self.commands = []
        self.interleaved = 0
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
                req = json.loads(raw)
                cmd = req["cmd"]
                self.commands.append(cmd)
                if cmd == "capture":
                    for i in range(3):
                        time.sleep(0.1)
                        more = b"true" if i < 2 else b"false"
                        c.sendall(b'{"status":"ok","data":[%d,%d],"more":%s}\n' % (i, i + 10, more))
                    # a command another thread sent mid-capture would be waiting on the socket now
                    try:
                        if c.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT):
                            self.interleaved += 1
                    except BlockingIOError:
                        pass
                elif cmd == "capture_err":
                    c.sendall(b'{"status":"error","message":"capture failed: no trigger"}\n')
                elif cmd == "capture_drop":
                    c.sendall(b'{"status":"ok","data":[1],"more":true}\n')
                    return
                elif cmd == "capture_hang":
                    c.sendall(b'{"status":"ok","data":[1],"more":true}\n')
                    time.sleep(5)
                else:
                    c.sendall(b'{"status":"ok","data":%d}\n' % len(self.commands))
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()


@pytest.fixture
def pod():
    pods = []

    def make(timeout=5):
        p = _Pod()
        pods.append(p)
        return p, TcpTransport(f"127.0.0.1:{p.port}", tls="off", timeout=timeout, dial_timeout=2)

    yield make
    for p in pods:
        p.close()


def test_a_command_a_capture_and_a_command_use_one_connection(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    assert t.samples({"cmd": "capture"}) == [0, 10, 1, 11, 2, 12]
    chunks = list(t.stream_chunks({"cmd": "capture"}))
    assert [c["data"] for c in chunks] == [[0, 10], [1, 11], [2, 12]]
    assert t.command({"cmd": "ping"}) == 4
    assert p.accepted == 1 and t.command_dials == 1
    assert p.commands == ["ping", "capture", "capture", "ping"]


def test_nothing_interleaves_with_a_capture_on_the_kept_connection(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    got = {}
    started = threading.Event()

    def capture():
        started.set()
        got["capture"] = t.samples({"cmd": "capture"})

    th = threading.Thread(target=capture)
    th.start()
    started.wait()
    time.sleep(0.05)             # the capture is under way
    got["ping"] = t.command({"cmd": "ping"})
    th.join()
    assert got["capture"] == [0, 10, 1, 11, 2, 12]
    assert got["ping"] == 3
    assert p.interleaved == 0                       # the other thread's command took its own connection
    assert p.accepted == 2 and t.command_dials == 1 and t.overlap_dials == 1


def test_a_firmware_error_reply_keeps_the_connection(pod):
    p, t = pod()
    with pytest.raises(FirmwareError, match="no trigger"):
        t.samples({"cmd": "capture_err"})
    with pytest.raises(FirmwareError, match="no trigger"):
        list(t.stream_chunks({"cmd": "capture_err"}))
    assert t.command({"cmd": "ping"}) == 3
    assert t.samples({"cmd": "capture"}) == [0, 10, 1, 11, 2, 12]
    assert p.accepted == 1 and t.command_dials == 1


def test_a_connection_lost_mid_capture_raises_and_the_next_command_dials_again(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    with pytest.raises(ConnectionClosedError):
        t.samples({"cmd": "capture_drop"})      # a chunk arrived: not retried
    assert p.commands.count("capture_drop") == 1
    assert t.command({"cmd": "ping"}) == 3
    assert p.accepted == 2 and t.command_dials == 2
    with pytest.raises(ConnectionClosedError):
        list(t.stream_chunks({"cmd": "capture_drop"}))
    assert t.samples({"cmd": "capture"}) == [0, 10, 1, 11, 2, 12]
    assert p.accepted == 3


def test_a_timeout_mid_capture_drops_the_connection(pod):
    p, t = pod(timeout=0.5)
    t.command({"cmd": "ping"})
    with pytest.raises(TransportTimeout):
        t.samples({"cmd": "capture_hang"})
    assert t.command({"cmd": "ping"}) == 3
    assert p.accepted == 2


def test_a_capture_waits_for_pipelined_replies(pod):
    p, t = pod()
    results = []
    threads = [threading.Thread(target=lambda: results.append(t.command({"cmd": "ping"})))
               for _ in range(4)]
    for th in threads:
        th.start()
    assert t.samples({"cmd": "capture"}) == [0, 10, 1, 11, 2, 12]
    for th in threads:
        th.join()
    assert len(results) == 4
    # A ping sent before the capture took the kept connection is pipelined on it; one that comes
    # while the capture holds it takes a one-off connection (overlap_dials). Which one each thread
    # hits is up to the scheduler, so count both instead of expecting no overlap at all.
    assert t.command_dials == 1
    assert p.accepted == 1 + t.overlap_dials


def test_a_reused_connection_lost_before_the_capture_reply_is_retried_once(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    # the pod closes the kept connection silently: the capture dials again, once
    t._cmd_sock.shutdown(socket.SHUT_RDWR)      # our end gone: noticed before the send
    assert t.samples({"cmd": "capture"}) == [0, 10, 1, 11, 2, 12]
    assert p.accepted == 2


def test_a_triggered_capture_dials_its_own_connection(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    req = {"cmd": "capture", "trigger": {"la": 1, "edge": "rising"}, "trigger_timeout_ms": 1000}
    assert t.samples(req) == [0, 10, 1, 11, 2, 12]
    assert len(list(t.stream_chunks(req))) == 3
    assert p.accepted == 3 and t.command_dials == 1     # one per capture, the kept one untouched
    assert t.command({"cmd": "ping"}) == 4
    assert p.accepted == 3


def test_a_power_profile_and_a_long_timeout_dial_their_own_connection(pod):
    p, t = pod()
    assert not t._capture_on_kept({"cmd": "power_profile", "action": "stop"}, 5)
    assert not t._capture_on_kept({"cmd": "power_profile", "duration_ms": 2000}, 7)
    assert not t._capture_on_kept({"cmd": "capture", "trigger_timeout_ms": 60000}, 65)
    assert t._capture_on_kept({"cmd": "capture"}, 5)
    assert t._capture_on_kept({"cmd": "capture_dual"}, 5)
    assert t._capture_on_kept({"cmd": "capture", "trigger_timeout_ms": 3000}, 8)


def test_a_status_poll_is_not_blocked_by_a_triggered_capture(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    req = {"cmd": "capture", "trigger": {"la": 1, "edge": "rising"}, "trigger_timeout_ms": 1000}
    th = threading.Thread(target=lambda: t.samples(req))
    th.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    t.command({"cmd": "ping"})
    assert time.monotonic() - t0 < 0.15                 # the capture takes 0.3 s
    th.join()


def test_a_command_during_a_capture_does_not_wait_for_it(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    got = {}
    th = threading.Thread(target=lambda: got.update(capture=t.samples({"cmd": "capture"})))
    th.start()
    time.sleep(0.1)                        # the capture (0.3 s) is under way
    t0 = time.monotonic()
    got["ping"] = t.command({"cmd": "ping"})
    took = time.monotonic() - t0
    done_before_capture_ended = th.is_alive()
    th.join()
    assert done_before_capture_ended and took < 0.15
    assert got["capture"] == [0, 10, 1, 11, 2, 12]       # the capture is unaffected
    assert p.accepted == 2 and t.overlap_dials == 1 and t.command_dials == 1
    # back on the kept connection
    assert t.command({"cmd": "ping"}) > 0
    assert t.command({"cmd": "ping"}) > 0
    assert p.accepted == 2 and t.overlap_dials == 1 and t.command_dials == 1


def test_a_firmware_error_on_the_overlap_connection_is_raised(pod):
    p, t = pod()
    t.command({"cmd": "ping"})
    th = threading.Thread(target=lambda: t.samples({"cmd": "capture"}))
    th.start()
    time.sleep(0.1)
    with pytest.raises(FirmwareError, match="no trigger"):
        t.command({"cmd": "capture_err"})
    th.join()
    assert t.overlap_dials == 1 and t.command_dials == 1
