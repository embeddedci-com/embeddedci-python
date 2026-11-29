"""``BenchPod.loader_update`` (firmware command ``loader_update``): check, write, the local confirm
check and a pod refusal as an error. Also the new ``sig_lock`` loader fields."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from embeddedci.benchpod import BenchPod, LoaderUpdate, SigLock
from embeddedci.benchpod.errors import FirmwareError, firmware_error

WOULD = {"result": "would-update", "loader_version": 1, "release_loader_version": 2}
DONE = {"result": "done", "loader_version": 2, "release_loader_version": 2, "sectors": 3, "us": 91000}
SAME = {"result": "same", "loader_version": 2, "release_loader_version": 2,
        "reason": "the running loader is the one in this firmware's release file already"}


class Pod:
    def __init__(self, reply: Any = None, refuse: str = "") -> None:
        self.sent: List[Dict[str, Any]] = []
        self.reply = reply
        self.refuse = refuse

    def status(self) -> Dict[str, Any]:
        return {"board": "stm32h563", "adc_bits": 16, "version": "4.0.9", "la_voltage": 3.3,
                "features_rev": 26, "gateware": 68, "fpga_image": "deep", "hw": []}

    def ping(self) -> str:
        return "pong"

    def close(self) -> None:
        pass

    def command(self, req: dict) -> Any:
        if req["cmd"] == "status":
            return self.status()
        if req["cmd"] != "loader_update":
            return {}
        self.sent.append(req)
        if self.refuse:
            raise firmware_error(self.refuse, cmd="loader_update")
        return self.reply


def _pod(**kw):
    pod = Pod(**kw)
    return BenchPod(transport=pod, lease=False, wiring={"version": 2}), pod


def test_check_would_update() -> None:
    bp, pod = _pod(reply=WOULD)
    r = bp.loader_update()
    assert pod.sent == [{"cmd": "loader_update"}]
    assert isinstance(r, LoaderUpdate) and r.would_update and not r.done
    assert (r.loader_version, r.release_loader_version) == (1, 2)
    assert r.reason == "" and r.us is None and r.sectors is None


def test_check_same() -> None:
    bp, pod = _pod(reply=SAME)
    r = bp.loader_update()
    assert pod.sent == [{"cmd": "loader_update"}]
    assert r.result == "same" and not r.would_update and "already" in r.reason


def test_check_refusal_word_is_a_result() -> None:
    bp, _ = _pod(reply={"result": "busy", "reason": "an update is being staged"})
    r = bp.loader_update()
    assert r.result == "busy" and r.reason == "an update is being staged" and r.loader_version is None


def test_write_with_confirm() -> None:
    bp, pod = _pod(reply=DONE)
    r = bp.loader_update(confirm="update-loader")
    assert pod.sent == [{"cmd": "loader_update", "confirm": "update-loader"}]
    assert r.done and r.us == 91000 and r.sectors == 3 and r.loader_version == 2


@pytest.mark.parametrize("confirm", ["", "yes", "update_loader", "UPDATE-LOADER", "require-pq"])
def test_wrong_confirm_is_refused_locally(confirm: str) -> None:
    bp, pod = _pod(reply=DONE)
    with pytest.raises(ValueError, match="loader_update"):
        bp.loader_update(confirm=confirm)
    assert pod.sent == []


def test_pod_refusal_is_a_firmware_error() -> None:
    bp, pod = _pod(refuse="loader_update: the running firmware is not confirmed")
    with pytest.raises(FirmwareError, match="not confirmed"):
        bp.loader_update(confirm="update-loader")
    assert len(pod.sent) == 1


def test_sig_lock_loader_fields() -> None:
    r = SigLock.from_reply({"sig_policy": "format1-allowed", "loader_version": 1,
                            "keys": [{"kind": "ed25519", "key_id": "aa" * 8, "revoked": False, "in_loader": True},
                                     {"kind": "lms", "key_id": "bb" * 8, "revoked": False, "in_loader": False}]})
    assert r.loader_version == 1
    assert [k.in_loader for k in r.keys] == [True, False]


def test_sig_lock_loader_fields_absent_are_none() -> None:
    r = SigLock.from_reply({"sig_policy": "format1-allowed", "keys": [{"kind": "lms", "key_id": "bb" * 8}]})
    assert r.loader_version is None and r.keys[0].in_loader is None
