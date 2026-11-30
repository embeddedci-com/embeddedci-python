"""Every write on a pod TLS socket is at most 4096 bytes of plaintext (transport/tls.py), so no
TLS record the pod receives is larger. A TCP proxy between the SDK and a TLS server reads the
record headers off the wire."""

import hashlib
import json
import shutil
import socket
import ssl
import subprocess
import threading

import pytest

from embeddedci.benchpod.transport import tls as T
from embeddedci.benchpod.transport.tcp import TcpTransport

# Record overhead on top of the plaintext: 5-byte header excluded; TLS 1.3 adds the inner type and
# a 16-byte tag, TLS 1.2 AES-GCM an 8-byte nonce and a 16-byte tag.
_OVERHEAD = 64


@pytest.fixture(autouse=True)
def pin_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("BENCHPOD_TLS", raising=False)
    monkeypatch.delenv("BENCHPOD_TLS_CA", raising=False)


class _Server:
    """A TLS server: JSON lines get an ok reply; ``load_bin`` reads ``total`` raw bytes and
    answers with their SHA-256. A TCP proxy in front of it records the client's TLS records."""

    def __init__(self, tmp_path):
        if not shutil.which("openssl"):
            pytest.skip("openssl not installed")
        key, crt = tmp_path / "k.key", tmp_path / "c.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-nodes", "-keyout", str(key), "-out", str(crt), "-days", "1", "-subj", "/CN=t"],
                       check=True, capture_output=True)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(crt), str(key))
        self.lines = []
        self.records = []          # (content type, length) of each client record, in order
        self.srv = self._listen(self._serve_tls)
        self.proxy = self._listen(self._serve_proxy)
        self.port = self.proxy.getsockname()[1]

    @staticmethod
    def _listen(fn):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()

        def accept_loop():
            while True:
                try:
                    c = s.accept()[0]
                except OSError:
                    return
                threading.Thread(target=fn, args=(c,), daemon=True).start()
        threading.Thread(target=accept_loop, daemon=True).start()
        return s

    def _serve_tls(self, c):
        try:
            t = self.ctx.wrap_socket(c, server_side=True)
            f = t.makefile("rb")
            for raw in f:
                req = json.loads(raw)
                self.lines.append(len(raw))
                if req["cmd"] == "load_bin":
                    t.sendall(b'{"status":"ok","data":{"ready":%d}}\n' % req["total"])
                    body = f.read(req["total"])
                    t.sendall(b'{"status":"ok","data":{"total":%d,"sha":"%s"}}\n'
                              % (len(body), hashlib.sha256(body).hexdigest().encode()))
                else:
                    t.sendall(b'{"status":"ok","data":"pong"}\n')
        except (OSError, ssl.SSLError, ValueError):
            pass
        finally:
            c.close()

    def _serve_proxy(self, c):
        up = socket.create_connection(("127.0.0.1", self.srv.getsockname()[1]))

        def back():
            try:
                while (d := up.recv(65536)):
                    c.sendall(d)
            except OSError:
                pass
            finally:
                c.close()
        threading.Thread(target=back, daemon=True).start()
        buf = b""
        try:
            while (d := c.recv(65536)):
                up.sendall(d)
                buf += d
                while len(buf) >= 5:
                    n = int.from_bytes(buf[3:5], "big")
                    if len(buf) < 5 + n:
                        break
                    self.records.append((buf[0], n))
                    buf = buf[5 + n:]
        except OSError:
            pass
        finally:
            up.close()

    def app_records(self):
        return [n for typ, n in self.records if typ == 23]

    def close(self):
        self.srv.close()
        self.proxy.close()


@pytest.fixture
def server(tmp_path):
    s = _Server(tmp_path)
    yield s
    s.close()


def test_a_50_kb_stage_psram_is_sent_in_records_of_at_most_4096_bytes(server):
    t = TcpTransport(f"127.0.0.1:{server.port}", tls="on", timeout=5, dial_timeout=2)
    data = bytes(range(256)) * 200            # 51,200 bytes
    assert t.stage_psram(data) == len(data)
    sizes = server.app_records()
    assert len(sizes) >= len(data) // 4096
    assert max(sizes) <= 4096 + _OVERHEAD, sizes
    t.close()


def test_the_data_arrives_intact(server):
    t = TcpTransport(f"127.0.0.1:{server.port}", tls="on", timeout=5, dial_timeout=2)
    data = bytes((i * 7) % 251 for i in range(50_000))
    with t._cmd_send_lock:
        s, _g, _r = t._kept_sock(5)
        s.sendall(t._encode({"cmd": "load_bin", "total": len(data)}))
        buf = t._cmd_buf
        t._recv_line(s, buf)
        s.sendall(data)
        reply = json.loads(t._recv_line(s, buf))
    assert reply["data"]["sha"] == hashlib.sha256(data).hexdigest()
    assert max(server.app_records()) <= 4096 + _OVERHEAD
    t.close()


def test_a_long_json_command_is_sent_in_records_of_at_most_4096_bytes(server):
    t = TcpTransport(f"127.0.0.1:{server.port}", tls="on", timeout=5, dial_timeout=2)
    assert t.command({"cmd": "ping"}) == "pong"
    assert t.command({"cmd": "echo", "pad": "x" * 20_000}) == "pong"
    assert max(server.lines) > 20_000          # the server read the whole line
    sizes = server.app_records()
    assert max(sizes) <= 4096 + _OVERHEAD, sizes
    assert sum(1 for n in sizes if n > 4000) >= 4
    t.close()


def test_send_and_write_take_at_most_one_record():
    assert T.MAX_RECORD_PLAINTEXT == 4096
    # send() reports the slice it wrote, so sendall() loops over the rest
    class Probe(T._PodSSLSocket):
        seen = []
    sent = []
    orig = ssl.SSLSocket.send
    try:
        ssl.SSLSocket.send = lambda self, data, flags=0: (sent.append(len(data)), len(data))[1]
        s = Probe.__new__(Probe)
        assert s.send(b"a" * 10_000) == 4096
        assert s.send(b"a" * 100) == 100
        assert s.send(memoryview(bytearray(9000))) == 4096
    finally:
        ssl.SSLSocket.send = orig
    assert sent == [4096, 100, 4096]
