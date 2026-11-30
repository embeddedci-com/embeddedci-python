"""UartSession.close() waits for the pod's EOF even when the DUT keeps sending (a chatty console),
over plain TCP and TLS, and half-closing a TLS link keeps its SSL object."""

import select
import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest

from embeddedci.benchpod.transport.tcp import _SocketRawLink
from embeddedci.benchpod.uart import UartSession

_CLOSE_DELAY = 0.3


class _ChattyPod:
    """Sends a byte every 5 ms; after the client's FIN it keeps sending and closes
    ``_CLOSE_DELAY`` seconds later, like a pod that frees the session a moment after it sees the
    client leave."""

    def __init__(self, tmp_path, use_tls):
        self.ctx = None
        if use_tls:
            if not shutil.which("openssl"):
                pytest.skip("openssl not installed")
            key, crt = tmp_path / "k.key", tmp_path / "c.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                            "-nodes", "-keyout", str(key), "-out", str(crt), "-days", "1", "-subj", "/CN=t"],
                           check=True, capture_output=True)
            self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.ctx.load_cert_chain(str(crt), str(key))
        self.closed_at = None
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        c = self.sock.accept()[0]
        if self.ctx is not None:
            c = self.ctx.wrap_socket(c, server_side=True)
        peer_gone = None
        while True:
            # The client sends nothing, so a readable socket means its FIN. (Not read through
            # the SSL object: a read error would break the writes that follow.)
            if peer_gone is None and select.select([c], [], [], 0.005)[0]:
                peer_gone = time.monotonic()
            else:
                time.sleep(0.005)
            try:
                c.sendall(b"x")
            except OSError:
                break
            if peer_gone is not None and time.monotonic() - peer_gone >= _CLOSE_DELAY:
                break
        self.closed_at = time.monotonic()
        c.close()


def _client(pod, use_tls):
    raw = socket.create_connection(("127.0.0.1", pod.port))
    if not use_tls:
        return raw
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx.wrap_socket(raw)


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain", "tls"])
def test_close_waits_for_the_pods_eof_with_a_chatty_dut(tmp_path, use_tls):
    pod = _ChattyPod(tmp_path, use_tls)
    sock = _client(pod, use_tls)
    uart = UartSession(_SocketRawLink(sock))
    time.sleep(0.1)                   # output is flowing
    start = time.monotonic()
    uart.close()
    end = time.monotonic()
    assert pod.closed_at is not None, "close() returned before the pod closed its side"
    assert pod.closed_at <= end
    assert end - start < 1.0          # bounded
    assert end - start >= _CLOSE_DELAY - 0.05


def test_half_close_keeps_the_ssl_object(tmp_path):
    pod = _ChattyPod(tmp_path, True)
    sock = _client(pod, True)
    assert isinstance(sock, ssl.SSLSocket)
    _SocketRawLink(sock).shutdown_write()
    assert sock._sslobj is not None
    assert sock.recv(1) == b"x"       # still decrypted, not raw ciphertext
    sock.close()
