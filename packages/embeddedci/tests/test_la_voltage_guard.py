"""An LA operation never runs at an I/O voltage other than the one of the profile this connection uses.

The firmware takes a missing voltage from the pod's DEFAULT profile on the first LA operation, so a
connection on another profile (wiring_profile=, wiring=, load_wiring) would drive the wrong voltage."""

from __future__ import annotations

from typing import Any, Iterator, List

import pytest

from embeddedci.benchpod import BenchPod
from embeddedci.benchpod.errors import BenchPodError

from test_wiring_profiles import ProfilePod

LOW = {"version": 2, "la_mv": 1800, "supply": "5v", "uart_rx": 3, "uart_tx": 2}     # the DUT is 1.8 V
HIGH = {"version": 2, "la_mv": 3300, "uart_rx": 3, "uart_tx": 2}    # the pod's default profile
NO_V = {"version": 2, "uart_rx": 3}


class StreamPod(ProfilePod):
    """ProfilePod plus the transport methods a capture and the UART proxy use."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.streams: List[dict] = []
        self.proxies: List[tuple] = []

    def stream_chunks(self, req: dict) -> Iterator[dict]:
        self.streams.append(req)
        yield {"status": "ok", "data": [], "more": False}

    def uart_proxy_start(self, rx, tx, baud, **kw):
        self.proxies.append((rx, tx, baud))
        return object()

    def dap_start(self, *a: Any, **kw: Any):
        self.commands.append({"cmd": "dap_start"})
        return object()


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for var in ("BENCHPOD_WIRING", "BENCHPOD_WIRING_PROFILE", "BENCHPOD_WIRING_SOURCE", "BENCHPOD_LA_VOLTAGE"):
        monkeypatch.delenv(var, raising=False)


def test_a_named_profile_sets_its_voltage_before_the_first_la_operation():
    pod = ProfilePod({"dflt": HIGH, "low": LOW}, default="dflt")
    bp = BenchPod(transport=pod, lease=False, wiring_profile="low")
    assert not pod.la_mv   # connecting never drives the voltage of a profile that is not active
    bp.set_pull(1, "up")
    assert pod.la_mv == 1800     # not the default profile's 3300
    assert [c for c in pod.commands if c["cmd"] == "la_voltage" and "mv" in c][0]["mv"] == 1800
    first_pull = next(i for i, c in enumerate(pod.commands) if c["cmd"] == "la_pull")
    set_at = next(i for i, c in enumerate(pod.commands) if c["cmd"] == "la_voltage" and "mv" in c)
    assert set_at < first_pull
    n = len(pod.commands)
    bp.set_pull(2, "up")    # checked once per profile
    assert [c["cmd"] for c in pod.commands[n:]] == ["la_pull"]


def test_a_voltage_that_differs_from_the_profile_is_refused_not_driven():
    pod = StreamPod({"dflt": HIGH, "low": LOW}, default="dflt")
    pod.la_mv = 3300    # set earlier: by the default profile, another client or a restored selection
    bp = BenchPod(transport=pod, lease=False, wiring_profile="low")
    with pytest.raises(BenchPodError, match=r"3\.3 V.*1\.8 V"):
        bp.set_pull(1, "up")
    assert pod.sent("la_pull") == [] and pod.la_mv == 3300
    with pytest.raises(BenchPodError):
        bp.command({"cmd": "gpio", "la": 1, "mode": "output"})
    with pytest.raises(BenchPodError):
        bp.capture_la(samples=16)          # streams on its own: no bp.command
    with pytest.raises(BenchPodError):
        bp.open_uart()                     # the UART proxy takes its own socket
    assert pod.streams == [] and pod.proxies == []


def test_set_la_voltage_on_purpose_and_power_on_clear_the_refusal():
    pod = ProfilePod({"dflt": HIGH, "low": LOW}, default="dflt")
    pod.la_mv = 3300
    bp = BenchPod(transport=pod, lease=False, wiring_profile="low")
    with pytest.raises(BenchPodError):
        bp.set_pull(1, "up")
    bp.power_on()           # an unpowered board: the profile's voltage is applied
    assert pod.la_mv == 1800
    bp.set_pull(1, "up")
    bp.load_wiring("low")   # loaded again: checked again, and it matches
    bp.set_pull(1, "up")
    pod.la_mv = 3300        # something else changed it behind this connection's back
    bp.load_wiring("low")
    with pytest.raises(BenchPodError):
        bp.set_pull(1, "up")
    bp.set_la_voltage(3.3)  # chosen on purpose for this profile
    bp.set_pull(1, "up")
    assert pod.la_mv == 3300


def test_la_voltage_given_to_the_constructor_wins_over_the_profile():
    pod = ProfilePod({"dflt": HIGH, "low": LOW}, default="dflt")
    bp = BenchPod(transport=pod, lease=False, wiring_profile="low", la_voltage=3.3)
    bp.set_pull(1, "up")
    assert pod.la_mv == 3300


def test_a_profile_without_la_mv_and_other_commands_are_left_alone():
    pod = ProfilePod({"dflt": HIGH, "bare": NO_V}, default="dflt")
    bp = BenchPod(transport=pod, lease=False, wiring_profile="bare")
    bp.set_pull(1, "up")
    assert not [c for c in pod.commands if c["cmd"] == "la_voltage" and "mv" in c]
    pod2 = ProfilePod({"dflt": HIGH, "low": LOW}, default="dflt")
    bp2 = BenchPod(transport=pod2, lease=False, wiring_profile="low")
    bp2.command({"cmd": "adc_read"})
    bp2.target_status()
    assert not [c for c in pod2.commands if c["cmd"] == "la_voltage"]


def test_a_profile_that_is_the_pods_default_needs_no_check():
    pod = StreamPod({"dflt": HIGH}, default="dflt")
    pod.la_mv = 1800     # the firmware keeps what is set; nothing here to second-guess for the default
    bp = BenchPod(transport=pod, lease=False)
    _ = bp.wiring
    n = len(pod.commands)
    bp.set_pull(1, "up")
    assert [c["cmd"] for c in pod.commands[n:]] == ["la_pull"]


class NoStorePod(StreamPod):
    """A pod that stores no wiring profiles (the simulator, firmware before 4.0): it has no profile to
    take a missing I/O voltage from, so it refuses LA operations until one is set (BP0001)."""

    def command(self, req: dict) -> Any:
        if req["cmd"].startswith("wiring_"):
            self.commands.append(req)
            self._fail("BP0002", "unknown command", req["cmd"])
        if req["cmd"] == "la_pull" and not self.la_mv:
            self.commands.append(req)
            self._fail("BP0001", "The I/O voltage is not set", req["cmd"])
        return super().command(req)

    def uart_proxy_start(self, rx, tx, baud, **kw):
        if not self.la_mv:
            self._fail("BP0001", "The I/O voltage is not set", "uart_proxy_start")
        return super().uart_proxy_start(rx, tx, baud, **kw)


def test_a_pod_without_a_profile_store_gets_the_voltage_of_the_connections_profile():
    pod = NoStorePod()
    bp = BenchPod(transport=pod, lease=False, wiring=HIGH)
    assert not pod.la_mv
    bp.open_uart()                     # failed with BP0001: nothing set the voltage
    assert pod.la_mv == 3300 and len(pod.proxies) == 1
    n = len(pod.commands)
    bp.set_pull(1, "up")               # checked once per profile
    assert [c["cmd"] for c in pod.commands[n:]] == ["la_pull"]


def test_a_pod_without_a_profile_store_keeps_a_voltage_that_is_already_set():
    pod = NoStorePod()
    pod.la_mv = 1800                   # set earlier, for example by another client
    bp = BenchPod(transport=pod, lease=False, wiring=HIGH)
    bp.set_pull(1, "up")
    assert pod.la_mv == 1800
    assert not [c for c in pod.commands if c["cmd"] == "la_voltage" and "mv" in c]


def test_a_timeline_checks_the_voltage_before_it_records(monkeypatch):
    # Timed commands are queued, so BenchPod.command's check never sees them, and the pod's sequence
    # code takes a missing voltage from its default profile: the block checks it on entry instead.
    from embeddedci.benchpod.sequences import timeline as tl_mod
    monkeypatch.setattr(tl_mod, "pod_has_timeline", lambda pod, feature=None: True)

    pod = ProfilePod({"dflt": HIGH, "low": LOW}, default="dflt")
    bp = BenchPod(transport=pod, lease=False, wiring_profile="low")
    with bp.timeline():
        assert pod.la_mv == 1800     # set before anything was recorded, not the default's 3300

    pod = ProfilePod({"dflt": HIGH, "low": LOW}, default="dflt")
    pod.la_mv = 3300
    bp = BenchPod(transport=pod, lease=False, wiring_profile="low")
    with pytest.raises(BenchPodError, match=r"3\.3 V.*1\.8 V"):
        bp.timeline().__enter__()
    assert getattr(bp, "_recorder", None) is None
