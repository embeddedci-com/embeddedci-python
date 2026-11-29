"""Keep-alive connections to the cloud API (embeddedci._http.ConnectionPool)."""

import http.client
import urllib.error
import urllib.request

import pytest

from embeddedci import _http


class _Hdrs(dict):
    pass


class _Sock:
    def settimeout(self, t):
        pass


class _FakeResp:
    def __init__(self, status=200, body=b"{}", will_close=False):
        self.status, self.reason, self.headers = status, "x", _Hdrs()
        self._body, self.will_close = body, will_close

    def read(self):
        return self._body


class _FakeConn:
    made = []
    script = []   # per request: a response, or an exception to raise

    def __init__(self, host, port, timeout=None):
        self.host, self.timeout, self.sock = host, timeout, _Sock()
        self.closed, self.sent = False, 0
        _FakeConn.made.append(self)

    def request(self, method, target, body=None, headers=None):
        self.sent += 1
        item = _FakeConn.script[0]
        if isinstance(item, BaseException):
            _FakeConn.script.pop(0)
            raise item

    def getresponse(self):
        return _FakeConn.script.pop(0)

    def close(self):
        self.closed = True


@pytest.fixture()
def pool(monkeypatch):
    _FakeConn.made, _FakeConn.script = [], []
    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeConn)
    monkeypatch.setattr(_http, "_dropped", lambda conn: getattr(conn, "gone", False))
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    return _http.ConnectionPool()


def _req():
    return urllib.request.Request("https://example.test/api/x?d=1", data=b"{}", method="POST")


def test_second_request_reuses_the_connection(pool):
    _FakeConn.script = [_FakeResp(body=b"a"), _FakeResp(body=b"b")]
    assert pool.request(_req(), 5).read() == b"a"
    assert pool.request(_req(), 5).read() == b"b"
    assert len(_FakeConn.made) == 1 and _FakeConn.made[0].sent == 2 and pool.reused == 1


def test_closed_idle_connection_is_replaced_without_resending(pool):
    _FakeConn.script = [_FakeResp(), _FakeResp()]
    pool.request(_req(), 5)
    _FakeConn.made[0].gone = True
    pool.request(_req(), 5)
    assert len(_FakeConn.made) == 2 and _FakeConn.made[0].closed


def test_stale_connection_is_retried_only_when_asked(pool):
    _FakeConn.script = [_FakeResp()]
    pool.request(_req(), 5)
    _FakeConn.script = [http.client.RemoteDisconnected("closed"), _FakeResp(body=b"ok")]
    assert pool.request(_req(), 5, retry_stale=True).read() == b"ok"
    _FakeConn.script = [_FakeResp()]
    pool.request(_req(), 5)  # the kept connection again
    _FakeConn.script = [http.client.RemoteDisconnected("closed")]
    with pytest.raises(urllib.error.URLError):
        pool.request(_req(), 5)


def test_http_error_status_raises_and_connection_is_kept(pool):
    _FakeConn.script = [_FakeResp(status=502, body=b"bad"), _FakeResp()]
    with pytest.raises(urllib.error.HTTPError) as err:
        pool.request(_req(), 5)
    assert err.value.code == 502 and err.value.read() == b"bad"
    pool.request(_req(), 5)
    assert len(_FakeConn.made) == 1


def test_will_close_connection_is_not_kept(pool):
    _FakeConn.script = [_FakeResp(will_close=True), _FakeResp()]
    pool.request(_req(), 5)
    pool.request(_req(), 5)
    assert len(_FakeConn.made) == 2
