"""Request ids (pod firmware with ``request_ids``, features revision 38): every command above the read-only
tier carries a fresh ``req_id``; a connection lost before the reply makes the transport send the same line
again with the same id, and the pod's ``repeat`` reply becomes the normal result. A fake pod drops the
connection at chosen points. Pods without the feature keep the old rule (a lost command may have run)."""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from embeddedci.benchpod.errors import ConnectionClosedError, FirmwareError
from embeddedci.benchpod.transport.tcp import TcpTransport

RESULT = '{"ok":true,"run_id":7,"status":"done","steps":[]}'


class IdPod:
    """A pod that records ``req_id`` like the firmware: a repeat is answered, not run again.

    ``drops`` maps (cmd, n) to where the n-th copy of that command loses its connection:
    ``"before"`` (closed on receipt, not run), ``"after"`` (run, outcome recorded, closed with no reply) or
    ``"mid"`` (like after, for a run that takes ``run_s`` seconds: the connection goes while it runs)."""

    def __init__(self, features_rev=38, drops=None, run_s=0.0, running_repeat=False):
        self.features_rev = features_rev
        self.drops = dict(drops or {})
        self.run_s = run_s
        self.running_repeat = running_repeat
        self.lines = []            # every request line received
        self.executed = []         # commands that ran
        self.table = {}            # req_id -> (state, ok, run_id, code)
        self.seen = {}
        self.accepted = 0
        self.lock = threading.Lock()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.sock.close()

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
                with self.lock:
                    self.lines.append(req)
                    reply = self._handle(req)
                if reply is None:
                    return
                c.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass
        finally:
            c.close()

    def _handle(self, req):
        cmd, rid = req["cmd"], req.get("req_id")
        key = (cmd, self.seen[cmd] + 1 if (cmd in self.seen) else 1)
        self.seen[cmd] = key[1]
        where = self.drops.get(key)
        if cmd == "status":
            return {"status": "ok", "data": {"features_rev": self.features_rev}}
        if cmd == "ping":
            return {"status": "ok", "data": "pong"}
        if cmd == "sequence" and req["op"] == "status":
            return {"status": "ok", "data": {"done": True, "run_id": req["run_id"], "status": "done"}}
        if cmd == "sequence" and req["op"] == "result":
            return {"status": "ok", "data": {"total": len(RESULT), "offset": 0, "data": RESULT}}
        if rid is not None and rid in self.table:
            state, ok, run_id, code = self.table[rid]
            if self.running_repeat and state == "running":
                state, ok = "running", None
            d = {"repeat": True, "state": state, "ok": ok, "run_id": run_id}
            if code:
                d["code"] = code
            return {"status": "ok", "data": d}
        if where == "before":
            return None
        self.executed.append(req)
        run_id = 7 if cmd == "sequence" else 0
        if cmd == "bad":
            outcome = {"status": "error", "code": "BP0005", "args": {}}
            if rid:
                self.table[rid] = ("done", False, 0, "BP0005")
        else:
            outcome = {"status": "ok", "data": None}
            if cmd == "sequence":
                outcome = ({"status": "ok", "data": {"started": True, "run_id": 7}} if req.get("async")
                           else {"status": "ok", "data": {"total": len(RESULT), "offset": 0, "data": RESULT}})
            if rid:
                self.table[rid] = ("running" if where == "mid" and self.running_repeat else "done", True, run_id, "")
        if where in ("after", "mid"):
            return None
        return outcome


@pytest.fixture
def make():
    pods = []

    def _make(**kw):
        p = IdPod(**kw)
        pods.append(p)
        t = TcpTransport(f"127.0.0.1:{p.port}", tls="off", timeout=5, dial_timeout=2)
        t.command({"cmd": "status"})          # learns request_ids from features_rev
        return p, t

    yield _make
    for p in pods:
        p.close()


def ids(p, cmd):
    return [r.get("req_id") for r in p.lines if r["cmd"] == cmd]


def test_every_write_carries_a_fresh_id_and_reads_do_not(make):
    p, t = make()
    t.command({"cmd": "gpio", "pin": 1})
    t.command({"cmd": "gpio", "pin": 1})
    t.command({"cmd": "ping"})
    t.command({"cmd": "status"})
    a, b = ids(p, "gpio")
    assert a and b and a != b and len(a) <= 64 and " " not in a
    assert ids(p, "ping") == [None] and ids(p, "status") == [None, None]


@pytest.mark.parametrize("where", ["before", "after"])
def test_a_lost_connection_sends_the_same_line_again_and_the_command_runs_once(make, where):
    p, t = make(drops={("gpio", 1): where})
    assert t.command({"cmd": "gpio", "pin": 3}) is None
    first, second = ids(p, "gpio")
    assert first == second
    assert len(p.executed) == 1 and p.accepted == 2 and t.request_resends == 1


def test_the_resend_is_the_same_line_as_the_first_send(make):
    """The pod gates every line by what it carries (client fields, lease, id) and by the connection it
    arrives on, never by a handshake of ours: a resend must be byte-for-byte the first line."""
    p, t = make(drops={("gpio", 1): "after"})
    t.command({"cmd": "gpio", "pin": 3})
    first, second = [r for r in p.lines if r["cmd"] == "gpio"]
    assert first == second and first["req_id"] and "client_api" in first


def test_a_lost_connection_on_a_fresh_connection_is_resent_too(make):
    p, t = make(drops={("gpio", 1): "after"})
    t._break_cmd_sock(t._cmd_gen)           # nothing reused: the first send is on a new connection
    t.command({"cmd": "gpio", "pin": 3})
    assert len(p.executed) == 1


def test_an_error_outcome_stays_an_error_after_a_resend(make):
    p, t = make(drops={("bad", 1): "after"})
    with pytest.raises(FirmwareError) as info:
        t.command({"cmd": "bad"})
    assert info.value.code == "BP0005" and len(p.executed) == 1


def test_a_sync_sequence_run_lost_mid_run_is_read_by_its_run_id(make):
    p, t = make(drops={("sequence", 1): "mid"})
    reply = t.command({"cmd": "sequence", "op": "run", "async": False, "args": {}})
    assert reply["data"] == RESULT and reply["total"] == len(RESULT)
    assert len(p.executed) == 1
    first, second = ids(p, "sequence")[:2]
    assert first == second


def test_a_running_repeat_is_polled_until_the_run_is_done(make):
    p, t = make(drops={("sequence", 1): "mid"}, running_repeat=True)
    reply = t.command({"cmd": "sequence", "op": "run", "async": False, "args": {}})
    assert reply["data"] == RESULT
    ops = [r["op"] for r in p.lines if r["cmd"] == "sequence"]
    assert ops == ["run", "run", "status", "result"] and len(p.executed) == 1


def test_an_async_run_lost_before_its_reply_returns_the_started_run(make):
    p, t = make(drops={("sequence", 1): "after"})
    reply = t.command({"cmd": "sequence", "op": "run", "async": True, "args": {}})
    assert reply == {"started": True, "run_id": 7, "status": "running"} and len(p.executed) == 1


def test_the_resends_are_bounded(make):
    p, t = make(drops={("gpio", n): "before" for n in range(1, 10)})
    with pytest.raises(ConnectionClosedError):
        t.command({"cmd": "gpio", "pin": 1})
    assert 3 <= len(ids(p, "gpio")) <= 8 and len(set(ids(p, "gpio"))) == 1 and not p.executed


def test_a_pod_without_the_feature_gets_no_id_and_no_resend_of_a_write(make):
    p, t = make(features_rev=37, drops={("gpio", 1): "after"})
    t.command({"cmd": "ping"})
    with pytest.raises(ConnectionClosedError, match="may have run"):
        t.command({"cmd": "gpio", "pin": 3})
    assert all("req_id" not in r for r in p.lines) and len(p.executed) == 1


def test_a_read_is_sent_again_on_any_pod(make):
    p, t = make(features_rev=37)
    assert t.command({"cmd": "ping"}) == "pong"


def test_a_sequence_run_lost_in_one_thread_does_not_disturb_another(make):
    p, t = make(drops={("gpio", 1): "after"})
    out = []
    th = [threading.Thread(target=lambda: out.append(t.command({"cmd": "gpio", "pin": 1}))) for _ in range(3)]
    [x.start() for x in th]
    [x.join(10) for x in th]
    assert len(out) == 3 and len(p.executed) == 3 and len(set(ids(p, "gpio"))) == 3


# -- the cloud command channel -------------------------------------------------------------------

class _Resp:
    def __init__(self, obj):
        self.body = json.dumps(obj).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _cloud(monkeypatch, outcomes):
    """A cloud transport whose HTTP calls follow ``outcomes`` (an exception to raise, or a reply object)."""
    from embeddedci import _http
    from embeddedci.benchpod.transport import cloud
    from embeddedci.benchpod.transport.cloud import CloudTransport

    t = CloudTransport("dev-a", api_base="https://example.test", token="x")
    t.request_ids = True
    sent = []

    def fake(request, timeout=None):
        sent.append(json.loads(request.data)["command"])
        out = outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return _Resp(out)

    monkeypatch.setattr(_http, "urlopen", fake)
    monkeypatch.setattr(cloud.time, "sleep", lambda s: None)
    return t, sent


def test_cloud_resends_a_lost_write_with_the_same_id(monkeypatch):
    t, sent = _cloud(monkeypatch, [ConnectionResetError("reset"), {"status": "ok", "data": {"v": 1}}])
    assert t.command({"cmd": "dac_out", "mv": 1}) == {"v": 1}
    assert len(sent) == 2 and sent[0]["req_id"] == sent[1]["req_id"]


def test_cloud_repeat_replies_become_the_result(monkeypatch):
    rep = {"status": "ok", "data": {"repeat": True, "state": "done", "ok": True, "run_id": 0}}
    t, sent = _cloud(monkeypatch, [ConnectionResetError("reset"), rep])
    assert t.command({"cmd": "dac_out", "mv": 1}) is None
    bad = {"status": "ok", "data": {"repeat": True, "state": "done", "ok": False, "run_id": 0, "code": "BP0005"}}
    t, sent = _cloud(monkeypatch, [ConnectionResetError("reset"), bad])
    with pytest.raises(FirmwareError) as info:
        t.command({"cmd": "dac_out", "mv": 1})
    assert info.value.code == "BP0005"


def test_cloud_sequence_run_repeat_is_read_by_run_id(monkeypatch):
    rep = {"status": "ok", "data": {"repeat": True, "state": "done", "ok": True, "run_id": 7}}
    res = {"status": "ok", "data": {"total": 2, "offset": 0, "data": "{}"}}
    t, sent = _cloud(monkeypatch, [ConnectionResetError("reset"), rep, res])
    assert t.command({"cmd": "sequence", "op": "run", "async": False})["data"] == "{}"
    assert sent[2]["op"] == "result" and sent[2]["run_id"] == 7 and "req_id" not in sent[2]


def test_cloud_without_the_feature_has_no_id_and_does_not_resend_a_write(monkeypatch):
    t, sent = _cloud(monkeypatch, [ConnectionResetError("reset")])
    t.request_ids = False
    with pytest.raises(ConnectionClosedError):
        t.command({"cmd": "dac_out", "mv": 1})
    assert len(sent) == 1 and "req_id" not in sent[0]


def test_cloud_busy_retry_uses_a_new_id(monkeypatch):
    busy = {"status": "error", "error": "BP0052", "code": "BP0052"}
    t, sent = _cloud(monkeypatch, [busy, {"status": "ok", "data": None}])
    t.command({"cmd": "dac_out", "mv": 1})
    assert sent[0]["req_id"] != sent[1]["req_id"]


def test_a_command_no_attempt_got_an_answer_to_says_it_is_unknown_whether_it_started(make):
    p, t = make(drops={("gpio", n): "before" for n in range(1, 20)})
    with pytest.raises(ConnectionClosedError) as info:
        t.command({"cmd": "gpio", "pin": 1})
    assert info.value.unacknowledged and info.value.tries >= 4
    assert "unknown whether the pod got the command" in str(info.value) and "may have run" not in str(info.value)


def test_a_run_whose_start_never_reached_the_pod_does_not_claim_finally_runs():
    from embeddedci.benchpod import BenchPod, on_pod, sleep, ms
    from seq_fake import SeqPod

    pod = SeqPod(features_rev=38)
    exc = ConnectionClosedError("x")
    exc.unacknowledged, exc.tries = True, 4

    pod.run_error = exc

    @on_pod
    def f(bp):
        bp.gpio(13).high()
        sleep(1 * ms)
        bp.gpio(13).low()

    bp = BenchPod(transport=pod, lease=False, api_key="", api_base="")
    try:
        res = f(bp)
    except Exception as e:      # a connection fault under the default policy raises with the result
        res = getattr(e, "result", None)
    msgs = " ".join(x.message for x in res.faults)
    assert "did not reach the pod" in msgs and "finally" not in msgs
