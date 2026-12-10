"""TcpTransport tested against an in-process fake firmware server."""

import socket
import threading

import pytest

from embeddedci.benchpod.errors import FirmwareError
from embeddedci.benchpod.transport.tcp import TcpTransport

import wire


class _Spy:
    """The connection a handler sees: it notes whether the handler sent a reply."""

    def __init__(self, conn, replied):
        self._conn, self._replied = conn, replied

    def sendall(self, data):
        self._replied.append(len(data))
        return self._conn.sendall(data)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class FakePod:
    """A minimal JSON/TCP server that mimics the pod: any number of commands per connection."""

    def __init__(self, handler):
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.addr = "127.0.0.1:%d" % self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._conn, args=(conn,), daemon=True).start()

    def _conn(self, conn):
        """The transport keeps one connection and sends every command on it: answer each line."""
        with conn:
            buf = b""
            while True:
                while b"\n" not in buf:
                    try:
                        chunk = conn.recv(4096)
                    except OSError:
                        return
                    if not chunk:
                        return
                    buf += chunk
                line, _, buf = buf.partition(b"\n")
                if line:
                    replied = []
                    spy = _Spy(conn, replied)
                    self._handler(spy, line)
                    if not replied:          # a handler that says nothing closes the connection
                        return

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass


def test_ping_roundtrip():
    def handler(conn, line):
        assert b'"cmd":"ping"' in line
        conn.sendall(b'{"status":"ok","data":"pong"}\n')

    pod = FakePod(handler)
    try:
        t = TcpTransport(pod.addr, timeout=2)
        assert t.ping() == "pong"
    finally:
        pod.close()


def test_target_power_request_shape():
    seen = {}

    def handler(conn, line):
        import json

        seen.update(wire.request(line))
        conn.sendall(b'{"status":"ok","data":null}\n')

    pod = FakePod(handler)
    try:
        t = TcpTransport(pod.addr, timeout=2)
        t.target_power(1, True)
        assert seen == {"cmd": "target_power", "efuse": 1, "enabled": True}
    finally:
        pod.close()


def test_firmware_error_raised():
    def handler(conn, line):
        conn.sendall(b'{"status":"error","message":"invalid la channel"}\n')

    pod = FakePod(handler)
    try:
        t = TcpTransport(pod.addr, timeout=2)
        with pytest.raises(FirmwareError):
            t.command({"cmd": "la", "la": 99, "pullup": "on"})
    finally:
        pod.close()


def test_dap_start_ack_does_not_swallow_dap_bytes():
    """The ack reader must leave everything after the newline for the bridge."""

    def handler(conn, line):
        assert b'"cmd":"dap_start"' in line
        # ack line immediately followed by raw framed CMSIS-DAP bytes
        conn.sendall(b'{"status":"ok","data":"dap ready"}\nRAWDAP0')
        # keep the connection open so the link can read the trailing bytes
        import time

        time.sleep(0.5)

    pod = FakePod(handler)
    try:
        t = TcpTransport(pod.addr, timeout=2)
        link = t.dap_start(1, 2)
        try:
            assert link.read(7) == b"RAWDAP0"
        finally:
            link.close()
    finally:
        pod.close()


def test_client_la_voltage_round_trips_over_tcp():
    seen = []

    def handler(conn, line):
        seen.append(line)
        if b'"mv"' in line:
            conn.sendall(b'{"status":"ok","data":{"mv":3300,"st":1,"readback_mv":3298}}\n')
        else:
            conn.sendall(b'{"status":"ok","data":{"mv":0,"st":1}}\n')

    from embeddedci.benchpod.client import BenchPod

    pod = FakePod(handler)
    try:
        bp = BenchPod(transport=TcpTransport(pod.addr, timeout=2), la_voltage=3.3)
        # The capabilities come first (does the pod take a lease?), then the voltage.
        sent = [line for line in seen if b'"cmd":"la_voltage"' in line]
        assert sent and b'"mv":3300' in sent[0]
        state = bp.get_la_voltage()
        assert b'"mv"' not in seen[-1]  # query form omits mv
        assert state.voltage is None
    finally:
        pod.close()


def test_stage_psram_uploads_raw_bytes_on_one_connection():
    import json

    payload = bytes(range(256)) * 300                # 76.8 KB: several TCP segments
    got = {}

    def handler(conn, line):
        got["begin"] = wire.request(line)
        conn.sendall(b'{"status":"ok","data":{"ready":%d}}\n' % len(payload))
        data = b""
        while len(data) < len(payload):
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        got["data"] = data
        conn.sendall(b'{"status":"ok","data":{"total":%d}}\n' % len(data))

    pod = FakePod(handler)
    try:
        t = TcpTransport(pod.addr, timeout=2)
        assert t.stage_psram(payload) == len(payload)
        assert got["begin"] == {"cmd": "load_bin", "total": len(payload), "psram": True}
        assert got["data"] == payload
    finally:
        pod.close()


def test_stage_psram_raises_when_the_pod_refuses():
    def handler(conn, line):
        conn.sendall(b'{"status":"error","message":"busy"}\n')

    pod = FakePod(handler)
    try:
        with pytest.raises(FirmwareError):
            TcpTransport(pod.addr, timeout=2).stage_psram(b"abc")
    finally:
        pod.close()


# -- socket failures become BenchPodErrors (timeout distinct from EOF) ------------------------

def _serve(handler):
    pod = FakePod(handler)
    return pod, TcpTransport(pod.addr, timeout=0.3, dial_timeout=1)


def test_a_silent_pod_is_a_timeout_not_eof():
    import time

    from embeddedci.benchpod.errors import TransportTimeout

    pod, t = _serve(lambda conn, line: time.sleep(1.0))
    try:
        with pytest.raises(TransportTimeout, match="did not answer within 0.3 s"):
            t.command({"cmd": "status"})
    finally:
        pod.close()


def test_a_closed_connection_is_eof_not_a_timeout():
    from embeddedci.benchpod.errors import ConnectionClosedError, TransportTimeout

    pod, t = _serve(lambda conn, line: None)  # closes without a reply
    try:
        with pytest.raises(ConnectionClosedError) as info:
            t.command({"cmd": "status"})
        assert not isinstance(info.value, TransportTimeout)
    finally:
        pod.close()


def test_a_reset_connection_is_a_transport_error():
    import struct

    from embeddedci.benchpod.errors import ConnectionClosedError

    def reset(conn, line):
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

    pod, t = _serve(reset)
    try:
        with pytest.raises(ConnectionClosedError):
            t.command({"cmd": "status"})
    finally:
        pod.close()


def test_a_timeout_is_still_a_builtin_timeout_error():
    import time

    pod, t = _serve(lambda conn, line: time.sleep(1.0))
    try:
        with pytest.raises(TimeoutError):  # what the raw socket used to raise
            t.command({"cmd": "status"})
    finally:
        pod.close()


def test_a_blocking_power_profile_gets_its_duration_on_top_of_the_timeout():
    import time

    def slow(conn, line):
        time.sleep(0.6)
        conn.sendall(b'{"status":"ok","data":{"n":1},"more":false}\n')

    pod, t = _serve(slow)
    try:
        chunks = list(t.stream_chunks({"cmd": "power_profile", "duration_ms": 500}))
        assert chunks[0]["data"] == {"n": 1}
    finally:
        pod.close()


def test_the_raw_mode_handshake_is_bounded():
    import time

    from embeddedci.benchpod.errors import TransportTimeout

    pod, t = _serve(lambda conn, line: time.sleep(1.5))
    try:
        start = time.monotonic()
        with pytest.raises(TransportTimeout):
            t.uart_proxy_start(rx=5, tx=4, baud=115200)
        assert time.monotonic() - start < 1.2
    finally:
        pod.close()


def test_request_timeout_adds_the_pods_own_wait():
    from embeddedci.benchpod.transport.base import request_timeout

    assert request_timeout({"cmd": "status"}, 30) == 30
    assert request_timeout({"cmd": "power_profile", "duration_ms": 90000}, 30) == 120
    # a running profile's start returns at once: max_duration_ms is not waited for
    assert request_timeout({"cmd": "power_profile", "max_duration_ms": 90000}, 30) == 30
    assert request_timeout({"cmd": "capture", "trigger_timeout_ms": 60000}, 30) == 90
    assert request_timeout({"cmd": "dap_start", "wait_ms": 2000}, 30) == 32
    assert request_timeout({"cmd": "sensor_la", "trigger": "start", "timeout_ms": 2000}, 30) == 32
    assert request_timeout({"cmd": "sensor_status", "timeout_ms": 2000}, 30) == 30
    assert request_timeout({"cmd": "generate", "duration_ms": 10_000_000}, 30) == 30


def test_a_staged_image_and_the_command_that_uses_it_share_one_connection():
    # The pod lends the PSRAM bus after an upload to the connection that made it: prog_flash,
    # esp_flash, usb_flash and spi_stream sent on another connection right after were refused as
    # busy (BP0047) until the pod noticed the upload's connection close.
    import json

    conns = []
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            conns.append([])
            threading.Thread(target=one, args=(c, conns[-1]), daemon=True).start()

    def one(c, log):
        f = c.makefile("rb")
        with c:
            for line in f:
                req = json.loads(line)
                log.append(req["cmd"])
                if req["cmd"] == "load_bin":
                    c.sendall(b'{"status":"ok","data":{"ready":%d}}\n' % req["total"])
                    f.read(req["total"])
                    c.sendall(b'{"status":"ok","data":{"total":%d}}\n' % req["total"])
                else:
                    c.sendall(b'{"status":"ok","data":{"started":true}}\n')

    threading.Thread(target=serve, daemon=True).start()
    try:
        t = TcpTransport("127.0.0.1:%d" % srv.getsockname()[1], timeout=2)
        t.command({"cmd": "ping"})
        assert t.stage_psram(b"\x01" * 5000) == 5000
        t.command({"cmd": "prog_flash", "op": "start"})
        assert conns == [["ping", "load_bin", "prog_flash"]] and t.command_dials == 1
    finally:
        srv.close()
