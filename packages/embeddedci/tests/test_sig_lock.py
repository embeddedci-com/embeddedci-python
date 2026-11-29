"""``BenchPod.sig_lock`` (firmware command ``sig_lock``): the wire forms, the confirm words and
local validation that keep a lock from happening by accident, and a pod refusal as an error."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from embeddedci.benchpod import SIG_LOCK_KINDS, BenchPod, SigLock
from embeddedci.benchpod.errors import FirmwareError, firmware_error

KEY = "b8941b336ef346a2"
READ = {"sig_policy": "format1-allowed",
        "keys": [{"kind": "ed25519", "key_id": "aa" * 8, "revoked": False},
                 {"kind": "lms", "key_id": KEY, "revoked": False}],
        "revoked_release_keys": []}


class Pod:
    def __init__(self, reply: Any = None, refuse: str = "") -> None:
        self.sent: List[Dict[str, Any]] = []
        self.reply = READ if reply is None else reply
        self.refuse = refuse

    def status(self) -> Dict[str, Any]:
        return {"board": "stm32h563", "adc_bits": 16, "version": "4.0.9", "la_voltage": 3.3,
                "features_rev": 25, "gateware": 68, "fpga_image": "deep", "hw": []}

    def ping(self) -> str:
        return "pong"

    def close(self) -> None:
        pass

    def command(self, req: dict) -> Any:
        if req["cmd"] == "status":
            return self.status()
        if req["cmd"] == "sig_lock":
            self.sent.append(req)
        else:
            return {}
        if self.refuse:
            raise firmware_error(self.refuse, cmd="sig_lock")
        return self.reply


def _pod(**kw):
    pod = Pod(**kw)
    return BenchPod(transport=pod, lease=False, wiring={"version": 2}), pod


def test_read() -> None:
    bp, pod = _pod()
    r = bp.sig_lock()
    assert pod.sent == [{"cmd": "sig_lock"}]
    assert isinstance(r, SigLock) and not r.pq_required
    assert r.sig_policy == "format1-allowed" and r.revoked_release_keys == ()
    assert [(k.kind, k.key_id, k.revoked) for k in r.keys] == [("ed25519", "aa" * 8, False), ("lms", KEY, False)]


def test_require_pq_with_confirm() -> None:
    bp, pod = _pod(reply={**READ, "sig_policy": "pq-required"})
    r = bp.sig_lock(require_pq=True, confirm="require-pq")
    assert pod.sent == [{"cmd": "sig_lock", "require_pq": True, "confirm": "require-pq"}]
    assert r.pq_required and r.warning == ""


def test_force_sends_force_and_returns_the_warning() -> None:
    bp, pod = _pod(reply={**READ, "sig_policy": "pq-required", "warning": "not installed from a .sig2"})
    r = bp.sig_lock(require_pq=True, confirm="require-pq", force=True)
    assert pod.sent == [{"cmd": "sig_lock", "require_pq": True, "confirm": "require-pq", "force": True}]
    assert r.warning == "not installed from a .sig2"


@pytest.mark.parametrize("kind", SIG_LOCK_KINDS)
def test_revoke(kind: str) -> None:
    bp, pod = _pod(reply={**READ, "revoked_release_keys": [KEY]})
    r = bp.sig_lock(revoke=KEY.upper(), kind=kind, confirm="revoke-key")
    assert pod.sent == [{"cmd": "sig_lock", "revoke": KEY, "kind": kind, "confirm": "revoke-key"}]
    assert r.revoked_release_keys == (KEY,)


@pytest.mark.parametrize("kwargs", [
    dict(require_pq=True),
    dict(require_pq=True, confirm="revoke-key"),
    dict(require_pq=True, confirm="yes"),
    dict(revoke=KEY, kind="lms"),
    dict(revoke=KEY, kind="lms", confirm="require-pq"),
    dict(revoke="abc", kind="lms", confirm="revoke-key"),
    dict(revoke="z" * 16, kind="lms", confirm="revoke-key"),
    dict(revoke=KEY + "00", kind="lms", confirm="revoke-key"),
    dict(revoke=KEY, kind="rsa", confirm="revoke-key"),
    dict(revoke=KEY, confirm="revoke-key"),
    dict(revoke=KEY, kind="lms", confirm="revoke-key", force=True),
    dict(require_pq=True, revoke=KEY, kind="lms", confirm="require-pq"),
    dict(require_pq=True, kind="lms", confirm="require-pq"),
    dict(confirm="require-pq"),
    dict(force=True),
])
def test_refused_locally_and_nothing_is_sent(kwargs: dict) -> None:
    bp, pod = _pod()
    with pytest.raises(ValueError, match="sig_lock"):
        bp.sig_lock(**kwargs)
    assert pod.sent == []


def test_pod_refusal_is_a_firmware_error() -> None:
    bp, pod = _pod(refuse="sig_lock: the running firmware was not installed from a format 2 manifest")
    with pytest.raises(FirmwareError, match="format 2 manifest"):
        bp.sig_lock(require_pq=True, confirm="require-pq")
    assert len(pod.sent) == 1
