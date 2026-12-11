"""Review fixes on the TCP transport's kept connection (transport/tcp.py), against a fake pod:
a staged PSRAM image's consumer stays on the kept connection, an interrupted wait for a reply
turn does not wedge the connection, a refused overlap dial waits instead of failing, and so on."""

import json
import socket
import threading
import time

import pytest

from embeddedci.benchpod.transport.tcp import TcpTransport


class _Pod:
    """A plaintext JSON server that records the connection (1, 2, ...) each command arrived on.
    ``capture`` answers two chunks 0.15 s apart, ``slow_capture`` 0.6 s; ``load_bin`` reads
    ``total`` raw bytes. ``max_conns`` > 0 refuses (closes at once) connections past it."""

    def __init__(self, max_conns=0):
        self.accepted = 0
        self.live = 0
        self.max_conns = max_conns
        self.commands = []          # (conn number, cmd)
        self.lock = threading.Lock()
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
            with self.lock:
                self.accepted += 1
                n = self.accepted
                refuse = self.max_conns and self.live >= self.max_conns
                if not refuse:
                    self.live += 1
            if refuse:
                c.close()
                continue
            threading.Thread(target=self._conn, args=(c, n), daemon=True).start()

    def _conn(self, c, n):
        f = c.makefile("rb")
        try:
            for raw in f:
                req = json.loads(raw)
                cmd = req["cmd"]
                self.commands.append((n, cmd))
                if cmd in ("capture", "slow_capture"):
                    d = 0.15 if cmd == "capture" else 0.3
                    for i in range(2):
                        time.sleep(d)
                        c.sendall(b'{"status":"ok","data":[%d],"more":%s}\n'
                                  % (i, b"true" if i == 0 else b"false"))
                elif cmd == "load_bin":
                    c.sendall(b'{"status":"ok","data":{"ready":%d}}\n' % req["total"])
                    body = f.read(req["total"])
                    c.sendall(b'{"status":"ok","data":{"total":%d}}\n' % len(body))
                elif cmd == "slow":
                    time.sleep(0.4)
                    c.sendall(b'{"status":"ok","data":"slow"}\n')
                else:
                    c.sendall(b'{"status":"ok","data":"%s"}\n' % cmd.encode())
        except OSError:
            pass
        finally:
            with self.lock:
                self.live -= 1
            c.close()

    def on_conn(self, cmd):
        return [n for n, c in self.commands if c == cmd]

    def close(self):
        self.sock.close()


@pytest.fixture
def pod():
    pods = []

    def make(timeout=5, max_conns=0):
        p = _Pod(max_conns)
        pods.append(p)
        return p, TcpTransport(f"127.0.0.1:{p.port}", tls="off", timeout=timeout, dial_timeout=2)

    yield make
    for p in pods:
        p.close()


def _during_capture(t, cmd, name="capture"):
    """Run the capture ``name`` in a thread and ``cmd`` on this one while it runs."""
    th = threading.Thread(target=lambda: t.samples({"cmd": name}))
    th.start()
    time.sleep(0.05)
    try:
        return t.command({"cmd": cmd})
    finally:
        th.join()


def test_a_staged_images_consumer_waits_for_the_kept_connection_during_a_capture(pod):
    p, t = pod()
    t.stage_psram(b"x" * 100)
    _during_capture(t, "prog_flash")
    assert p.on_conn("prog_flash") == p.on_conn("load_bin") == [1]
    assert p.accepted == 1 and t.overlap_dials == 0


def test_the_overlap_path_is_back_once_the_staged_image_is_used(pod):
    p, t = pod()
    t.stage_psram(b"x" * 100)
    t.command({"cmd": "prog_flash"})
    _during_capture(t, "ping")
    assert t.overlap_dials == 1


def test_an_interrupt_while_waiting_for_a_turn_does_not_wedge_the_connection(pod):
    p, t = pod()
    t.command({"cmd": "ping"})

    class Interruptible(threading.Condition):
        def wait(self, timeout=None):
            if threading.current_thread().name == "victim":
                raise KeyboardInterrupt()
            return super().wait(timeout)

    t._cmd_turn = Interruptible()
    results = {}

    def run(name, cmd):
        try:
            results[name] = t.command({"cmd": cmd})
        except BaseException as exc:   # noqa: BLE001 - KeyboardInterrupt too
            results[name] = exc

    first = threading.Thread(target=run, args=("first", "slow"))
    first.start()
    time.sleep(0.1)                    # the slow command is on the wire, its reply pending
    victim = threading.Thread(target=run, args=("victim", "ping"), name="victim")
    victim.start()
    victim.join(2)
    assert isinstance(results["victim"], KeyboardInterrupt)
    first.join(5)
    nxt = threading.Thread(target=run, args=("next", "ping"))
    nxt.start()
    nxt.join(3)
    assert not nxt.is_alive(), "a later command hangs on the interrupted ticket"
    assert results["next"] == "ping"


def test_a_refused_overlap_dial_waits_for_the_kept_connection(pod):
    from embeddedci.benchpod.transport.tcp import _TlsRefused

    p, t = pod()
    t.command({"cmd": "ping"})
    real = t._dial

    def refuse(*a, **k):
        raise _TlsRefused("refused the TLS connection")

    t._dial = refuse
    try:
        got = _during_capture(t, "ping2")
    finally:
        t._dial = real
    assert got == "ping2"
    assert p.on_conn("ping2") == [1]          # waited, then used the kept connection
    assert t.overlap_dials == 0 and p.accepted == 1


@pytest.mark.parametrize("req, kept", [
    ({"cmd": "capture", "samples": 1000, "sample_rate_hz": 100_000}, True),          # 10 ms
    ({"cmd": "capture", "samples": 1_000_000, "sample_rate_hz": 100_000}, False),    # 10 s
    ({"cmd": "la_capture", "samples": 1_000_000, "sample_rate_hz": 100_000}, False),
    ({"cmd": "la_capture", "samples": 1_000_000}, True),                             # rate unknown
    ({"cmd": "capture_dual", "adc_samples": 100, "adc_sample_rate_hz": 1e5,
      "la_samples": 2_000_000, "la_sample_rate_hz": 1e5}, False),
    ({"cmd": "capture_dual", "adc_samples": 100, "adc_sample_rate_hz": 1e5,
      "la_samples": 100, "la_sample_rate_hz": 1e5}, True),
])
def test_a_long_acquisition_goes_on_its_own_connection(pod, req, kept):
    p, t = pod()
    assert t._capture_on_kept(req, t.timeout) is kept


def test_dropping_the_connection_wakes_a_reader_as_a_lost_connection(pod):
    p, t = pod(timeout=5)
    t.command({"cmd": "ping"})
    out = {}

    def reader():
        try:
            out["reply"] = t.command({"cmd": "slow"})
        except BaseException as exc:   # noqa: BLE001
            out["exc"] = exc

    th = threading.Thread(target=reader)
    th.start()
    time.sleep(0.1)                    # the reader waits for its reply (0.4 s away)
    t._break_cmd_sock(t._cmd_gen)
    th.join(3)
    assert not th.is_alive()
    # Woken as a lost connection with no reply byte. "slow" is not a read-only command, so it is not
    # sent again (it may have run): a clear ConnectionClosedError, not a plain error and no resend.
    from embeddedci.benchpod.errors import ConnectionClosedError

    assert isinstance(out.get("exc"), ConnectionClosedError), repr(out)
    assert "may have run" in str(out["exc"])
    assert p.on_conn("slow") == [1]


def test_a_dead_descriptor_in_the_reader_is_a_lost_connection(pod):
    from embeddedci.benchpod.errors import ConnectionClosedError

    p, t = pod()
    t.command({"cmd": "ping"})
    sock = t._cmd_sock
    t._break_cmd_sock(t._cmd_gen)      # closed; the transport has dropped it
    with pytest.raises(ConnectionClosedError):
        t._kept_recv(sock, 1.0)


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs os.fork (POSIX)")
def test_a_forked_child_gets_fresh_locks_and_its_own_connection(pod):
    import os
    import warnings

    p, t = pod()
    assert t.command({"cmd": "ping"}) == "ping"           # the kept connection, number 1
    held, release = threading.Event(), threading.Event()

    def hold_the_lock():
        with t._cmd_send_lock, t._cmd_io_lock:             # held by a thread the child will not have
            held.set()
            release.wait(10)

    th = threading.Thread(target=hold_the_lock)
    th.start()
    held.wait(2)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)   # fork with threads
        pid = os.fork()
    if pid == 0:                                            # child
        code = 1
        try:
            done = []
            runner = threading.Thread(target=lambda: done.append(t.command({"cmd": "child"})))
            runner.start()
            runner.join(3)
            code = 0 if done == ["child"] and t.command_dials == 2 else 2
        finally:
            os._exit(code)
    release.set()
    th.join()
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0, "the child hung on an inherited lock or reused the socket"
    assert t.command({"cmd": "ping"}) == "ping"             # the parent's connection is intact
    assert p.on_conn("child") == [2]
    assert p.on_conn("ping") == [1, 1]


def test_a_break_between_send_and_count_does_not_leave_a_command_in_flight(pod):
    """Another thread drops the connection after this command's send but before it is counted:
    the count must not stay at 1, or the next connection loses its peer-closed check and the
    lone-command retry."""
    p, t = pod()
    t.command({"cmd": "ping"})
    real_sock = t._cmd_sock

    class BreakAfterSend:
        def __getattr__(self, name):
            return getattr(real_sock, name)

        def sendall(self, data):
            real_sock.sendall(data)
            # A drop on another thread: it moves the connection on at once, then waits for the
            # I/O lock this send holds to close the socket.
            gen = t._cmd_gen
            threading.Thread(target=t.drop_connection, daemon=True).start()
            while t._cmd_gen == gen:
                time.sleep(0.001)

    t._cmd_sock = BreakAfterSend()
    with pytest.raises(Exception):
        t.command({"cmd": "ping"})
    assert t._cmd_inflight == 0
    assert t.command({"cmd": "ping"}) == "ping"     # a new connection, nothing in flight
    assert t._cmd_inflight == 0
