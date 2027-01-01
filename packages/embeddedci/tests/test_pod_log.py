"""``BenchPod.log``: the pages of the firmware's ``log`` command joined into one text."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from embeddedci.benchpod import BenchPod, BenchPodError, UnsupportedFeatureError


class Pod:
    def __init__(self, pages: List[Dict[str, Any]], features_rev: int = 52) -> None:
        self.pages, self.features_rev = pages, features_rev
        self.sent: List[Dict[str, Any]] = []

    def status(self) -> Dict[str, Any]:
        return {"board": "stm32h563", "adc_bits": 16, "version": "4.2.9", "la_voltage": 3.3,
                "features_rev": self.features_rev, "gateware": 79, "fpga_image": "deep", "hw": []}

    def ping(self) -> Any:
        return "pong"

    def close(self) -> None:
        pass

    def command(self, req: dict) -> Any:
        if req.get("cmd") == "status":
            return self.status()
        if req["cmd"] != "log":
            return {}
        self.sent.append(req)
        return self.pages[min(len(self.sent), len(self.pages)) - 1]


def page(start: int, text: str, end: int) -> Dict[str, Any]:
    return {"from": start, "next": start + len(text), "end": end, "uptime_s": 9, "prev": False, "text": text}


def _bp(pod: Pod) -> BenchPod:
    return BenchPod(transport=pod, lease=False, wiring={"version": 2})


def test_pages_are_joined() -> None:
    pod = Pod([page(0, "0.1 a\n0.2 ", 13), page(10, "b\n", 12)])
    assert _bp(pod).log() == "0.1 a\n0.2 b\n"
    assert pod.sent == [{"cmd": "log", "from": 0}, {"cmd": "log", "from": 10}]


def test_lines_pushed_out_while_reading_do_not_join_two_lines() -> None:
    pod = Pod([page(100, "1.0 cut he", 200), page(150, "9.0 later\n", 160)])
    assert _bp(pod).log() == "1.0 cut he\n9.0 later\n"


def test_previous_boot() -> None:
    pod = Pod([page(0, "", 0)])
    assert _bp(pod).log(previous=True) == ""
    assert pod.sent == [{"cmd": "log", "from": 0, "boot": "prev"}]


def test_a_pod_that_logs_faster_than_we_read_ends() -> None:
    pod = Pod([page(0, "x\n", 99)])
    assert len(_bp(pod).log()) > 0
    assert len(pod.sent) == 32


def test_bad_reply() -> None:
    with pytest.raises(BenchPodError, match="unexpected reply"):
        _bp(Pod([{}])).log()


def test_old_firmware_is_unsupported() -> None:
    pod = Pod([], features_rev=51)
    with pytest.raises(UnsupportedFeatureError) as e:
        _bp(pod).log()
    assert e.value.feature == "pod_log"
    assert pod.sent == []
