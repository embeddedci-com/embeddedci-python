"""The LAN API over TLS (transport/tls.py): dial plan, trust on first use, pin mismatch, re-trust,
and the pin file the CLI shares (firmware 3.9.3+)."""

import json
import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest

from embeddedci.benchpod import TlsPinMismatchError, forget_lan_tls, trust_lan_tls
from embeddedci.benchpod.transport import tls as T
from embeddedci.benchpod.transport.tcp import TcpTransport


@pytest.fixture(autouse=True)
def pin_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("BENCHPOD_TLS", raising=False)
    monkeypatch.delenv("BENCHPOD_TLS_CA", raising=False)
    return tmp_path


def test_plan():
    # 8443 (the default port of a LAN address) is TLS; a port given explicitly is plaintext, with
    # no fallback either way.
    assert T.plan("192.168.1.5", 8443, "auto") == T.DialPlan(("192.168.1.5", 8443), None)
    assert T.plan("192.168.1.5", 8080, "auto") == T.DialPlan(None, ("192.168.1.5", 8080))
    assert T.plan("192.168.1.5", 9000, "auto") == T.DialPlan(None, ("192.168.1.5", 9000))
    assert T.plan("10.237.8.85", 8080, "auto") == T.DialPlan(None, ("10.237.8.85", 8080))
    assert T.plan("192.168.1.5", 8443, "off") == T.DialPlan(None, ("192.168.1.5", 8080))
    assert T.plan("192.168.1.5", 8080, "on") == T.DialPlan(("192.168.1.5", 8443), None)
    assert T.plan("10.237.8.85", 8080, "on") == T.DialPlan(("10.237.8.85", 8443), None)
    assert T.tls_mode("ON") == "on" and T.tls_mode("") == "auto"
    with pytest.raises(ValueError):
        T.tls_mode("maybe")


def _make_cert(tmp_path, name):
    if not shutil.which("openssl"):
        pytest.skip("openssl not installed")
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-nodes", "-keyout", str(key), "-out", str(crt), "-days", "1", "-subj", f"/CN={name}"],
                   check=True, capture_output=True)
    return crt, key


class _TlsPod:
    """A TLS JSON server answering every line with an ok reply; its certificate can change."""

    def __init__(self, tmp_path, reply_delay=0.0):
        self.tmp = tmp_path
        self.reply_delay = reply_delay
        self.n = 0
        self.reused = []  # (version, session_reused) of each connection the server accepted
        self.rotate()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def rotate(self):
        self.n += 1
        crt, key = _make_cert(self.tmp, f"benchpod-test{self.n}")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))
        self.ctx = ctx
        self.der = ssl.PEM_cert_to_DER_cert(crt.read_text())

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            # One thread per connection, like the pod (several at once: a kept command
            # connection next to a one-off one).
            threading.Thread(target=self._conn, args=(c, self.ctx), daemon=True).start()

    def _conn(self, c, ctx):
        try:
            t = ctx.wrap_socket(c, server_side=True)
            self.reused.append((t.version(), t.session_reused))
            f = t.makefile("rb")
            for _ in f:
                if self.reply_delay:
                    time.sleep(self.reply_delay)
                t.sendall(b'{"status":"ok","data":"pong"}\n')
        except (OSError, ssl.SSLError):
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()


def test_pin_on_first_use_mismatch_and_trust(tmp_path, pin_dir):
    pod = _TlsPod(tmp_path)
    try:
        t = TcpTransport(f"127.0.0.1:{pod.port}", tls="on", timeout=5, dial_timeout=2)
        assert t.command({"cmd": "ping"}) == "pong"
        assert t.last_tls
        assert T.get_pin("127.0.0.1", pod.port) == T.fingerprint(pod.der)
        # The CLI's file format: version + pods keyed by host:port.
        data = json.loads((pin_dir / "benchpod-cli" / "known_pods.json").read_text())
        assert data["pods"][f"127.0.0.1:{pod.port}"]["sha256"] == T.fingerprint(pod.der)

        assert t.command({"cmd": "ping"}) == "pong"
        old = pod.der
        pod.rotate()
        t.close()  # the pin is checked when a connection is made
        with pytest.raises(TlsPinMismatchError) as ei:
            t.command({"cmd": "ping"})
        assert ei.value.pinned == T.fingerprint(old)
        assert ei.value.got == T.fingerprint(pod.der)

        with pytest.raises(ValueError):
            trust_lan_tls("127.0.0.1", pod.port, sha256="00" * 32)
        assert trust_lan_tls("127.0.0.1", pod.port, sha256=ei.value.got) == ei.value.got
        t.close()
        assert t.command({"cmd": "ping"}) == "pong"
        assert t.command_sequence([{"cmd": "ping"}, {"cmd": "ping"}]) == ["pong", "pong"]

        assert forget_lan_tls("127.0.0.1", pod.port)
        assert not forget_lan_tls("127.0.0.1", pod.port)
        assert T.get_pin("127.0.0.1", pod.port) is None
    finally:
        pod.close()


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_2])
def test_later_connections_resume(tmp_path, pin_dir, version):
    # Every command is a connection; the second and later ones resume the session. A TLS 1.3
    # ticket arrives after the handshake, with the first reply (firmware with TLS 1.3).
    T.forget_sessions()
    pod = _TlsPod(tmp_path)
    pod.ctx.maximum_version = version
    name = {ssl.TLSVersion.TLSv1_3: "TLSv1.3", ssl.TLSVersion.TLSv1_2: "TLSv1.2"}[version]
    try:
        t = TcpTransport(f"127.0.0.1:{pod.port}", tls="on", timeout=5, dial_timeout=2)
        for _ in range(3):
            assert t.command({"cmd": "ping"}) == "pong"
            t.close()  # a new connection each time (the transport keeps one otherwise)
        assert pod.reused == [(name, False), (name, True), (name, True)]
    finally:
        pod.close()
        T.forget_sessions()


def test_pin_key_for_the_default_port_is_the_tls_port():
    T.set_pin("192.168.1.5", "AB" * 32)
    assert T.get_pin("192.168.1.5", 8080) == "ab" * 32
    assert T.get_pin("192.168.1.5", 8443) == "ab" * 32


def test_a_lan_address_is_tls_on_8443_with_no_fallback(monkeypatch):
    """A LAN address without a port goes to 8443 over TLS; when 8443 does not answer, the SDK
    never falls back to plaintext 8080."""
    from embeddedci.benchpod.connection import parse_connection
    from embeddedci.benchpod.errors import TransportError

    dialed = []

    def fake_create_connection(addr, timeout=None):
        dialed.append(addr[1])
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    t = TcpTransport(parse_connection("192.0.2.10").addr, dial_timeout=0.05)
    with pytest.raises(TransportError):
        t._dial()
    assert set(dialed) == {8443}


def test_an_explicit_8080_is_plaintext_and_says_what_to_do(monkeypatch):
    from embeddedci.benchpod.errors import TransportError

    def fake_create_connection(addr, timeout=None):
        raise ConnectionResetError("reset")

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    with pytest.raises(TransportError, match="over TLS only: connect without :8080"):
        TcpTransport("192.0.2.10:8080", dial_timeout=0.05)._dial()
    with pytest.raises(TransportError) as e:           # the USB link: no such hint
        TcpTransport("10.237.8.85:8080", dial_timeout=0.05)._dial()
    assert "TLS only" not in str(e.value)


def test_commands_share_one_tls_connection(tmp_path, pin_dir):
    # One handshake for many commands (the pod's TLS 1.3 resumption still repeats the key
    # exchange, about 0.15 s, so the transport keeps its command connection).
    T.forget_sessions()
    pod = _TlsPod(tmp_path)
    try:
        t = TcpTransport(f"127.0.0.1:{pod.port}", tls="on", timeout=5, dial_timeout=2)
        for _ in range(5):
            assert t.command({"cmd": "ping"}) == "pong"
        assert len(pod.reused) == 1 and t.command_dials == 1
    finally:
        pod.close()
        T.forget_sessions()


def test_threads_share_the_tls_connection_without_breaking_it(tmp_path, pin_dir):
    # Several threads pipelining on the kept TLS connection: one thread sends while another waits
    # for its reply. Reading and writing one SSL object from two threads at once used to turn "no
    # data yet" into EAGAIN and drop the connection mid-run (seen on the bench with 2 threads).
    T.forget_sessions()
    pod = _TlsPod(tmp_path, reply_delay=0.001)
    try:
        t = TcpTransport(f"127.0.0.1:{pod.port}", tls="on", timeout=5, dial_timeout=2)
        errors = []

        def work():
            try:
                for _ in range(100):
                    assert t.command({"cmd": "ping"}) == "pong"
            except Exception as exc:  # noqa: BLE001 - collected for the assert below
                errors.append(repr(exc))

        threads = [threading.Thread(target=work) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert errors == [] and t.command_dials == 1
    finally:
        pod.close()
        T.forget_sessions()


def test_a_next_pin_is_accepted_then_becomes_the_pin(tmp_path, pin_dir):
    T.forget_sessions()
    pod = _TlsPod(tmp_path)
    try:
        t = TcpTransport(f"127.0.0.1:{pod.port}", tls="on", timeout=5, dial_timeout=2)
        assert t.command({"cmd": "ping"}) == "pong"
        old = T.get_pin("127.0.0.1", pod.port)
        pod.rotate()
        new = T.fingerprint(pod.der)
        assert trust_lan_tls("127.0.0.1", pod.port, sha256=new, keep_old=True) == new
        assert T.get_pin("127.0.0.1", pod.port) == old  # announced, not in use yet
        t.close()
        assert t.command({"cmd": "ping"}) == "pong"  # the next certificate is accepted
        assert T.get_pin("127.0.0.1", pod.port) == new  # and is the pin now
        data = json.loads((pin_dir / "benchpod-cli" / "known_pods.json").read_text())
        assert "sha256_next" not in data["pods"][f"127.0.0.1:{pod.port}"]
    finally:
        pod.close()
        T.forget_sessions()


def test_a_pod_that_spoke_tls13_may_not_fall_back(tmp_path, pin_dir):
    from embeddedci.benchpod import TlsDowngradeError

    T.forget_sessions()
    pod = _TlsPod(tmp_path)
    try:
        t = TcpTransport(f"127.0.0.1:{pod.port}", tls="on", timeout=5, dial_timeout=2)
        assert t.command({"cmd": "ping"}) == "pong"
        data = json.loads((pin_dir / "benchpod-cli" / "known_pods.json").read_text())
        assert data["pods"][f"127.0.0.1:{pod.port}"]["tls"] == "1.3"
        pod.ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        t.close()
        T.forget_sessions()
        with pytest.raises(TlsDowngradeError):
            t.command({"cmd": "ping"})
        assert trust_lan_tls("127.0.0.1", pod.port) == T.fingerprint(pod.der)  # a deliberate downgrade
        t.close()
        assert t.command({"cmd": "ping"}) == "pong"
    finally:
        pod.close()
        T.forget_sessions()


def test_a_refused_handshake_is_retried_then_named(monkeypatch, pin_dir):
    from embeddedci.benchpod.errors import ConnectionClosedError
    import embeddedci.benchpod.transport.tcp as tcp_mod

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    accepted = []

    def serve():  # the pod with every TLS connection busy: reset at once
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            accepted.append(1)
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(tcp_mod.time, "sleep", lambda s: None)
    t = TcpTransport(f"127.0.0.1:{port}", tls="on", timeout=2, dial_timeout=2)
    try:
        with pytest.raises(ConnectionClosedError, match="refused the TLS connection"):
            t.command({"cmd": "ping"})
        # The first try and 3 retries. A reset that lands during the TCP connect itself is
        # retried by the dialer too, so one more accept is possible.
        assert 4 <= len(accepted) <= 5
    finally:
        srv.close()
