import json

import pytest

from embeddedci.benchpod import protocol
from embeddedci.benchpod.errors import FirmwareError, TransportError


def test_encode_request_is_one_json_line():
    raw = protocol.encode_request({"cmd": "ping"})
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 1
    req = json.loads(raw)
    assert req["cmd"] == "ping" and set(req) == {"cmd", "client_api", "client"}


def test_parse_ok_reply():
    r = protocol.parse_reply(b'{"status":"ok","data":"pong"}')
    assert r.status == "ok"
    assert r.data == "pong"
    assert r.more is False


def test_parse_chunked_reply():
    r = protocol.parse_reply(b'{"status":"chunk","data":[1,2,3],"more":true}')
    assert r.status == "chunk"
    assert r.data == [1, 2, 3]
    assert r.more is True


def test_parse_rejects_garbage():
    with pytest.raises(TransportError):
        protocol.parse_reply(b"not json")
    with pytest.raises(TransportError):
        protocol.parse_reply(b"")


def test_raise_for_status_on_error():
    r = protocol.parse_reply(b'{"status":"error","message":"invalid la channel"}')
    with pytest.raises(FirmwareError) as exc:
        protocol.raise_for_status(r, cmd="la")
    assert "invalid la channel" in str(exc.value)
    assert exc.value.cmd == "la"


def test_raise_for_status_passes_ok():
    r = protocol.parse_reply(b'{"status":"ok","data":null}')
    assert protocol.raise_for_status(r) is r


def test_a_reply_cut_inside_a_character_keeps_its_bytes():
    """A sequence result slice can end in the middle of a character; the bytes must survive."""
    from embeddedci.benchpod.protocol import parse_reply

    line = b'{"status":"ok","data":{"data":"a\xc2"}}\n'
    got = parse_reply(line).data["data"]
    assert "\ufffd" not in got and got.encode("utf-8", "surrogateescape") == b"a\xc2"
    assert parse_reply('{"status":"ok","data":"\u00b1"}\n'.encode()).data == "\u00b1"       # valid text is untouched


def test_a_push_s_items_go_after_the_stamps():
    # the pod's dispatcher stops at each short field it looks up; the ~1 KB list comes last
    line = protocol.encode_request({"cmd": "sequence", "op": "tl_push", "run_id": 3, "items": [{"n": 1}], "req_id": "ab"})
    text = line.decode()
    assert text.index('"items"') > max(text.index('"client_api"'), text.index('"req_id"'))
    assert json.loads(text)["items"] == [{"n": 1}]
