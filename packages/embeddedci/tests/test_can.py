"""CAN client + CanBus session wiring (no hardware).

A stateful FakePod emulates the firmware's CAN command surface, including
loopback echo (a frame written in ``internal``/``external`` mode reappears on
``can_read``), so the round-trip logic in :class:`CanBus` is exercised end to
end over the real TCP transport.
"""

import json
import socket
import threading

import pytest

from embeddedci.benchpod.can import CanBus, CanFrame
from embeddedci.benchpod.client import BenchPod
from embeddedci.benchpod.errors import CanTimeout, FirmwareError
from embeddedci.benchpod.transport.tcp import TcpTransport

import wire


class FakeCanPod:
    """Minimal CAN pod: any number of commands per connection."""

    def __init__(self):
        self.requests = []
        self._enabled = False
        self._mode = "normal"
        self._bitrate = 0
        self._data_bitrate = 0
        self.caps = ["can", "can_fd"]
        self.read_cap = 8      # frames per can_read reply (the firmware caps FD-64 frames at ~5)
        self._term = False
        self._rx = []          # queued frames for can_read (loopback echo)
        self._overflow = 0
        self._rules = []       # autonomous-responder rules
        self._faults = []      # can_fault rules
        self._resp_hits = 0
        self.ts_schedule = None   # list of ts values to hand out, else a counter
        self._ts_i = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.addr = "127.0.0.1:%d" % self._sock.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _next_ts(self):
        if self.ts_schedule is not None and self._ts_i < len(self.ts_schedule):
            ts = self.ts_schedule[self._ts_i]
        else:
            ts = 1000 + self._ts_i
        self._ts_i += 1
        return ts

    def _reply(self, req):
        cmd = req.get("cmd")
        if cmd == "status":
            return {"status": "ok", "data": {"firmware_version": "3.10.2", "caps": list(self.caps)}}
        if cmd == "can_start":
            self._data_bitrate = int(req.get("data_bitrate", 0))
            self._enabled = True
            self._mode = req.get("mode", "normal")
            self._bitrate = int(req.get("bitrate", 0))
            self._term = bool(req.get("term", False))
            self._rx = []
            return {"status": "ok", "data": {
                "bitrate": self._bitrate, "mode": self._mode, "term": self._term}}
        if cmd == "can_write":
            if not self._enabled:
                return {"status": "error", "message": "can not enabled"}
            fd = bool(req.get("fd", self._data_bitrate > 0 and not req.get("rtr", False)))
            data = list(req.get("data", []))
            if len(data) > 8 and not fd:
                return {"status": "error", "message": "more than 8 data bytes needs CAN FD"}
            if fd:
                n = next(x for x in (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64) if x >= len(data))
                data += [0] * (n - len(data))
            brs = fd and bool(req.get("brs", True)) and self._data_bitrate > self._bitrate
            frame = {"id": int(req["id"]), "ext": bool(req.get("ext", False)),
                     "rtr": bool(req.get("rtr", False)), "fd": fd, "brs": brs,
                     "data": data, "ts_ms": self._next_ts()}
            frame["dlc"] = len(frame["data"])
            if self._mode in ("internal", "external"):
                self._rx.append(frame)          # loopback: echo back to RX
                # autonomous responder fires on the echoed (received) frame
                for r in self._rules:
                    if r["match_id"] == frame["id"] and r["ext"] == frame["ext"]:
                        self._rx.append({
                            "id": r["reply_id"], "ext": r["reply_ext"], "rtr": False,
                            "data": list(r["reply_data"]),
                            "dlc": len(r["reply_data"]), "ts_ms": self._next_ts()})
                        self._resp_hits += 1
                        break
            return {"status": "ok", "data": {
                "id": frame["id"], "ext": frame["ext"], "dlc": frame["dlc"]}}
        if cmd == "can_respond":
            if req.get("clear"):
                self._rules = []
                self._resp_hits = 0
                return {"status": "ok", "data": {"rules": 0}}
            self._rules.append({
                "match_id": int(req["match_id"]), "ext": bool(req.get("ext", False)),
                "reply_id": int(req["reply_id"]), "reply_ext": bool(req.get("reply_ext", False)),
                "reply_data": list(req.get("reply_data", []))})
            return {"status": "ok", "data": {"rule": len(self._rules) - 1, "rules": len(self._rules)}}
        if cmd == "can_fault":
            if req.get("clear"):
                self._faults = []
            elif req.get("remove"):
                self._faults = [f for f in self._faults if (f["id"], f["ext"], f["action"]) !=
                                (req["id"], bool(req.get("ext", False)), req["action"])]
            else:
                self._faults.append({"id": req["id"], "ext": bool(req.get("ext", False)), "action": req["action"]})
            return {"status": "ok", "data": {"rules": len(self._faults)}}
        if cmd == "can_read":
            want = min(int(req.get("max", 8)), self.read_cap)
            take, self._rx = self._rx[:want], self._rx[want:]
            return {"status": "ok", "data": {
                "frames": take, "overflow": self._overflow, "pending": len(self._rx)}}
        if cmd == "can_status":
            return {"status": "ok", "data": {
                "enabled": self._enabled, "mode": self._mode,
                "bitrate": self._bitrate, "term": self._term,
                "tec": 0, "rec": 0, "bus_off": False, "error_passive": False,
                "rx_pending": len(self._rx), "rx_overflow": self._overflow,
                "responder_rules": len(self._rules), "responder_hits": self._resp_hits}}
        if cmd == "can_term":
            self._term = bool(req.get("on", False))
            return {"status": "ok", "data": {"term": self._term}}
        if cmd == "can_stop":
            self._enabled = False
            return {"status": "ok", "data": {"enabled": False}}
        return {"status": "error", "message": "unknown cmd"}

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._conn, args=(conn,), daemon=True).start()

    def _conn(self, conn):
        """The transport keeps one connection and sends every command on it (a reused connection that
        drops is not resent for a command that may have run), so serve many lines per connection."""
        with conn:
            buf = b""
            while True:
                while b"\n" not in buf:
                    try:
                        c = conn.recv(4096)
                    except OSError:
                        return
                    if not c:
                        return
                    buf += c
                line, buf = buf.split(b"\n", 1)
                req = wire.request(line)
                self.requests.append(req)
                try:
                    conn.sendall(json.dumps(self._reply(req)).encode() + b"\n")
                except OSError:
                    return

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass


@pytest.fixture()
def pod():
    p = FakeCanPod()
    yield p
    p.close()


@pytest.fixture()
def bp(pod):
    return BenchPod(transport=TcpTransport(pod.addr, timeout=2), lease=False)


# -- CanFrame ---------------------------------------------------------------

def test_canframe_from_dict_roundtrip():
    f = CanFrame.from_dict({"id": 0x123, "data": [1, 2, 3], "ext": True, "ts_ms": 7})
    assert f.id == 0x123 and f.data == b"\x01\x02\x03" and f.dlc == 3 and f.ext
    assert "0x123" in str(f)


# -- command wiring ---------------------------------------------------------

def test_can_config_request_shape(bp, pod):
    bp.can_config(bitrate=250_000, mode="external", term=True)
    assert pod.requests[-1] == {
        "cmd": "can_start", "bitrate": 250_000, "mode": "external",
        "term": True}


def test_can_write_encodes_bytes(bp, pod):
    bp.can_config(mode="internal")
    bp.can_write(0x321, b"\xaa\xbb", ext=True)
    assert pod.requests[-1] == {
        "cmd": "can_write", "id": 0x321, "ext": True, "rtr": False,
        "data": [0xAA, 0xBB]}


def test_can_write_without_config_is_firmware_error(bp):
    with pytest.raises(FirmwareError):
        bp.can_write(0x1, [1])


def test_can_term_toggle(bp, pod):
    assert bp.can_term(True)["term"] is True
    assert bp.can_status()["term"] is True
    assert bp.can_term(False)["term"] is False


# -- CanBus session (loopback round trip) -----------------------------------

def test_open_can_loopback_roundtrip(bp):
    with bp.open_can(bitrate=500_000, mode="internal") as can:
        can.write(0x123, [0xDE, 0xAD])
        frame = can.expect(0x123, timeout=1.0)
        assert frame.data == b"\xde\xad"
        assert frame.id == 0x123


def test_open_can_expect_predicate(bp):
    with bp.open_can(mode="internal") as can:
        can.write(0x100, [1])
        can.write(0x200, [2, 2])
        f = can.expect(lambda fr: fr.dlc == 2, timeout=1.0)
        assert f.id == 0x200


def test_open_can_expect_times_out(bp):
    with bp.open_can(mode="internal") as can:
        with pytest.raises(CanTimeout):
            can.expect(0x7FF, timeout=0.1)


def test_open_can_disables_on_exit(bp, pod):
    with bp.open_can(mode="internal"):
        pass
    assert [r["cmd"] for r in pod.requests[-2:]] == ["can_stop", "can_term"]
    assert pod.requests[-1]["on"] is False
    assert pod._enabled is False


def test_close_switches_termination_off(bp, pod):
    """Closing a bus that had the 120 ohm termination in leaves it out (firmware before 3.10.6
    kept it on after can_disable)."""
    can = bp.open_can(mode="internal", term=True)
    assert pod._term is True
    can.close()
    assert pod._term is False and can.term is False


def test_canbus_rejects_bad_mode(bp):
    with pytest.raises(ValueError):
        bp.open_can(mode="bogus")


# -- read_until keeps un-consumed frames (regression) -----------------------

def test_read_until_does_not_drop_other_frames(bp):
    with bp.open_can(mode="internal") as can:
        can.write(0x111, [1])
        can.write(0x222, [2])
        # Ask for the SECOND id first; the first must not be lost.
        assert can.expect(0x222, timeout=1.0).id == 0x222
        assert can.expect(0x111, timeout=1.0).id == 0x111


# -- autonomous responder (ECU simulation) ----------------------------------

def test_responder_roundtrip(bp, pod):
    with bp.open_can(mode="internal") as can:
        can.add_responder(0x7DF, 0x7E8, [0x50, 0x03])
        can.write(0x7DF, [0x02, 0x10, 0x03])          # request
        reply = can.expect(0x7E8, timeout=1.0)  # firmware auto-reply
        assert reply.data == b"\x50\x03"
        assert pod._resp_hits == 1
        assert can.status()["responder_rules"] == 1


def test_simulate_ecu_table(bp):
    with bp.open_can(mode="internal") as can:
        can.simulate_ecu({0x100: (0x200, [0xAB]), 0x300: [0xCD]})  # 0x300 -> 0x301
        can.write(0x100, [0])
        can.write(0x300, [0])
        assert can.expect(0x200, timeout=1.0).data == b"\xab"
        assert can.expect(0x301, timeout=1.0).data == b"\xcd"


def test_clear_responders(bp, pod):
    with bp.open_can(mode="internal") as can:
        can.add_responder(0x1, 0x2, [9])
        can.clear_responders()
        assert pod._rules == []
        can.write(0x1, [0])
        with pytest.raises(CanTimeout):
            can.expect(0x2, timeout=0.1)


# -- timing helpers ---------------------------------------------------------

def test_collect_returns_matching_frames(bp):
    with bp.open_can(mode="internal") as can:
        can.write(0x10, [1])
        can.write(0x20, [2])
        can.write(0x10, [3])
        got = can.collect(0.05, match=0x10)
        assert [f.id for f in got] == [0x10, 0x10]


def test_assert_periodic_passes_for_even_spacing(bp, pod):
    pod.ts_schedule = [1000, 1100, 1200, 1300]   # 100 ms apart
    with bp.open_can(mode="internal") as can:
        for _ in range(4):
            can.write(0x100, [0])
        frames = can.assert_periodic(0x100, period=0.1, tol=0.2,
                                     min_count=4, duration=0.05)
        assert len(frames) == 4


def test_assert_periodic_flags_a_gap(bp, pod):
    pod.ts_schedule = [1000, 1100, 1400, 1500]   # third gap is 300 ms
    with bp.open_can(mode="internal") as can:
        for _ in range(4):
            can.write(0x100, [0])
        with pytest.raises(AssertionError):
            can.assert_periodic(0x100, period=0.1, tol=0.2,
                                min_count=4, duration=0.05)


def test_assert_periodic_flags_too_few(bp, pod):
    with bp.open_can(mode="internal") as can:
        can.write(0x100, [0])
        with pytest.raises(AssertionError):
            can.assert_periodic(0x100, period=0.1, min_count=3, duration=0.05)


def test_can_capability_flag_from_status_and_cloud_parameters():
    from embeddedci.benchpod.capabilities import Capabilities

    fw4 = Capabilities.from_status({"features_rev": 10, "gateware": 59})
    assert fw4.can and fw4.can_fd
    assert Capabilities.from_parameters({"cap.features_rev": "10"}).can
    assert not Capabilities.from_parameters({}).can


# -- CAN FD -----------------------------------------------------------------

def test_can_config_data_bitrate_means_fd(bp, pod):
    bp.can_config(bitrate=500_000, data_bitrate=2_000_000, mode="internal")
    assert pod.requests[-1] == {
        "cmd": "can_start", "bitrate": 500_000, "mode": "internal", "term": False,
        "data_bitrate": 2_000_000}


def test_can_config_fd_flag_is_fd_without_switching(bp, pod):
    bp.can_config(bitrate=1_000_000, fd=True)
    assert pod.requests[-1]["data_bitrate"] == 1_000_000


def test_can_config_data_bitrate_below_bitrate_rejected(bp):
    with pytest.raises(ValueError):
        bp.can_config(bitrate=1_000_000, data_bitrate=500_000)


def test_can_write_rejects_more_than_64(bp):
    with pytest.raises(ValueError):
        bp.can_write(0x1, bytes(65))


def test_can_write_fd_flags_only_when_given(bp, pod):
    bp.can_config(data_bitrate=5_000_000, mode="internal")
    bp.can_write(0x10, [1])
    assert "fd" not in pod.requests[-1] and "brs" not in pod.requests[-1]
    bp.can_write(0x10, [1], fd=False)
    assert pod.requests[-1]["fd"] is False
    bp.can_write(0x10, [1], brs=False)
    assert pod.requests[-1]["brs"] is False


def test_open_can_fd_loopback_64_bytes(bp):
    with bp.open_can(bitrate=500_000, data_bitrate=2_000_000, mode="internal") as can:
        assert can.fd and can.data_bitrate == 2_000_000
        can.write(0x123, bytes(range(64)))
        f = can.expect(0x123, timeout=1.0)
        assert f.fd and f.brs and f.data == bytes(range(64))
        assert "FD+BRS" in str(f)
        can.write(0x124, [1, 2], fd=False)
        g = can.expect(0x124, timeout=1.0)
        assert not g.fd and g.data == b"\x01\x02"


def test_canbus_pull_follows_pending(bp, pod):
    pod.read_cap = 5
    with bp.open_can(data_bitrate=2_000_000, mode="internal") as can:
        for i in range(12):
            can.write(0x200 + i, bytes(64))
        got = can.read(max_frames=100)
        assert [f.id for f in got] == [0x200 + i for i in range(12)]


def test_can_respond_fd_reply(bp, pod):
    bp.can_config(data_bitrate=2_000_000, mode="internal")
    bp.can_respond(0x7DF, 0x7E8, bytes(20), reply_brs=False)
    req = pod.requests[-1]
    assert req["reply_data"] == [0] * 20 and req["reply_brs"] is False and "reply_fd" not in req


def test_can_read_result_pending():
    from embeddedci.benchpod.can import CanReadResult
    r = CanReadResult.from_reply({"frames": [{"id": 1, "fd": True, "brs": True, "data": [1]}],
                                  "overflow": 0, "pending": 3})
    assert r.pending == 3 and r.frames[0].fd and r.frames[0].brs
    assert CanReadResult.from_reply({"frames": []}).pending == 0


def test_can_fault_rules(bp, pod):
    assert bp.can_fault(0x100, "corrupt", byte=7, xor=1, count=3) == {"rules": 1}
    assert pod.requests[-1] == {"cmd": "can_fault", "id": 0x100, "ext": False, "action": "corrupt", "byte": 7,
                                "xor": 1, "count": 3, "every": 1}
    bp.can_fault(0x200, "skip", ext=True, every=2, mask=0x7F0)
    assert pod.requests[-1]["mask"] == 0x7F0 and pod.requests[-1]["ext"] is True
    assert bp.can_fault_remove(0x100, "corrupt") == {"rules": 1}
    assert pod.requests[-1] == {"cmd": "can_fault", "remove": True, "id": 0x100, "ext": False, "action": "corrupt"}
    assert bp.can_fault_clear() == {"rules": 0}
    with pytest.raises(ValueError):
        bp.can_fault(0x100, "drop")


def test_canbus_fault_helpers(bp, pod):
    with bp.open_can(mode="internal") as can:
        assert can.add_fault(0x100, "skip", count=1) == {"rules": 1}
        assert can.remove_fault(0x100, "skip") == {"rules": 0}
        can.add_fault(0x101, "skip")
        assert can.clear_faults() == {"rules": 0}
