"""Timeline mode (``benchpod.timeline()``) end to end against a fake pod that speaks the planned protocol."""

from __future__ import annotations

import sys
import time
import warnings
import weakref

import pytest

from embeddedci.benchpod import (BenchPod, BenchPodFaultWarning, SequenceBenchError, SequenceFaultError,
                                 TimelineError, ms, us)
from embeddedci.benchpod.errors import UnsupportedFeatureError
from embeddedci.benchpod.pod import at as pod_at, sleep as pod_sleep
from embeddedci.benchpod.sequences import timeline as tl_mod
from tl_fake import FakeTime, TlPod, install


def make(monkeypatch, **kw):
    t = FakeTime()
    install(monkeypatch, t)
    pod = TlPod(t, **kw)
    return t, pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def _line_of(text):
    """The line number in this file of the first line containing ``text``."""
    with open(__file__) as f:
        for i, line in enumerate(f, 1):
            if text in line and "_line_of" not in line:
                return i
    raise AssertionError(text)


def test_a_pod_without_the_feature_is_refused_before_anything_is_sent():
    t = FakeTime()
    pod = TlPod(t)
    bp = BenchPod(transport=pod, lease=False, api_key="", api_base="")
    with pytest.raises(UnsupportedFeatureError, match="pod firmware 4\.1\.0 or later"):
        with bp.timeline():
            bp.set_gpio(3, 1)
    assert not [q for q in pod.requests if q["cmd"] == "sequence"]
    assert bp._recorder is None and tl_mod.current() is None


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="requires reference counting")
def test_completed_timeline_releases_requests_without_cyclic_gc(monkeypatch):
    _, _, bp = make(monkeypatch)
    with bp.timeline() as tl:
        for i in range(100):
            bp.set_gpio(3, i % 2)
            tl.sleep(5 * ms)
    session = weakref.ref(tl)
    item = weakref.ref(tl._items[1])
    result = tl.result
    del tl
    assert session() is None
    assert item() is None
    assert result.items == len(result.sites) == 100


def test_a_pulse_is_stamped_on_the_pods_clock(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(lead=50 * ms) as tl:
        bp.set_gpio(3, 1)
        bp.sleep(1 * ms)
        bp.set_gpio(3, 0)
        assert tl.now == pytest.approx(1e-3)
    items = pod.pushed()
    assert [i["bi"] for i in items] == ["gpio.high", "gpio.low"]
    assert items[1]["t_ns"] - items[0]["t_ns"] == 1_000_000
    # the first command is at least the lead after the pod's clock when the timeline opened
    assert items[0]["t_ns"] / 1e3 >= 50_000
    assert items[0]["t_ns"] / 1e3 < 50_000 + 3_000            # and not much more (the clock bound is ~1 ms)
    ops = [o for o in pod.ops() if o not in ("status", "la_dir", "la_pins", "wiring_list", "wiring_get")]
    burst = tl_mod.SYNC_BURST_LOCAL
    assert ops[:1 + burst + 2] == ["compile"] + ["clock"] * burst + ["run", "tl_push"]
    assert ops[-3:] == ["tl_close", "result", "tl_poll"]
    assert [r["n"] for r in pod.ran] == [1, 2]
    r = tl.result
    assert r.verdict == "passed" and r.items == 2 and r.late_arrivals == 0
    assert r.clock.samples >= tl_mod.SYNC_BURST_LOCAL and abs(r.clock.drift_ppm) < 1000
    opts = pod.run_opts
    assert opts["timeline"] == {"lead_us": 50000, "report": "faults"}
    assert opts["link_timeout_ms"] == 2000
    assert "step_error" in opts["stop_on"] and "timing" not in opts["stop_on"]
    assert bp._recorder is None and tl_mod.current() is None


def test_the_pod_module_sleep_and_at_move_the_timeline(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline() as tl:
        bp.set_gpio(3, 1)
        pod_sleep(2 * ms)
        bp.set_gpio(3, 0)
        pod_at(10 * ms)
        bp.set_gpio(3, 1)
        with pytest.raises(ValueError, match="backwards"):
            tl.at(5 * ms)
        with pytest.raises(ValueError):
            tl.sleep(-1)
    ts = [i["t_ns"] for i in pod.pushed()]
    assert [x - ts[0] for x in ts] == [0, 2_000_000, 10_000_000]
    with pytest.raises(RuntimeError, match="@on_pod"):
        pod_sleep(1 * ms)                                       # outside a timeline: as before


def test_a_read_is_a_sync_point_and_returns_the_real_reply(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pod.read_replies["adc_read"] = lambda now: {"source": "ext", "mv": 3300, "uv": 3_301_000}
    with bp.timeline(lead=20 * ms) as tl:
        bp.set_gpio(3, 1)
        v = bp.adc_read("ext")
        host_after_read = t.now
        assert v.voltage == pytest.approx(3.301)
        bp.set_gpio(3, 0)
    items = pod.pushed()
    assert [i["bi"] for i in items] == ["gpio.high", "adc_read", "gpio.low"]
    # the read went out at once (it is a sync point), together with the command before it
    first_push = next(q for q in pod.requests if q.get("op") == "tl_push")
    assert [i["n"] for i in first_push["items"]] == [1, 2]
    # after the read the timeline restarts at the pod's clock plus the lead
    pod_at_read = (pod.pod_us(host_after_read) - pod.epoch_us) * 1000
    assert items[2]["t_ns"] >= pod_at_read + 20e6
    assert items[2]["t_ns"] < pod_at_read + 20e6 + 3e6
    assert tl.result.steps and tl.result.steps[0].cmd == "adc_read" and tl.result.steps[0].value["uv"] == 3_301_000


def test_a_bounded_read_gets_its_source_from_the_request(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pod.read_replies["adc_read"] = lambda now: {"mv": 1200, "uv": 1_200_400}   # a bounded read: the value alone
    with bp.timeline(lead=20 * ms):
        v = bp.adc_read("cal1")
    assert v.source == "cal1" and v.voltage == pytest.approx(1.2004)


def test_commands_are_batched_and_never_late(monkeypatch):
    t, pod, bp = make(monkeypatch, jitter=0.3e-3)
    with bp.timeline(lead=50 * ms):
        for k in range(40):
            bp.set_gpio(3, k % 2)
            bp.sleep(1 * ms)
    pushes = [q for q in pod.requests if q.get("op") == "tl_push"]
    assert sum(len(q["items"]) for q in pushes) == 40
    assert len(pushes) <= 40 // pod.batch_max + 1
    assert not any(e.get("late_arrival") for e in pod.outbox)
    assert [r["n"] for r in pod.ran] == list(range(1, 41))
    assert all(r["issued_ns"] == r["t_ns"] for r in pod.ran)


def test_a_full_queue_waits_for_the_pod(monkeypatch):
    t, pod, bp = make(monkeypatch, depth=4, batch_max=2)
    with bp.timeline(lead=10 * ms):
        for k in range(12):
            bp.set_gpio(3, k % 2)
            bp.sleep(10 * ms)
    assert pod.max_queue <= 4
    assert [r["n"] for r in pod.ran] == list(range(1, 13))
    assert any(s > 0 for s in t.sleeps)                          # the SDK waited for room


def test_a_push_the_pod_took_in_part_sends_the_rest_again(monkeypatch):
    t, pod, bp = make(monkeypatch, batch_max=4)
    pod.take_only = {1: 2}                                       # the first push: acc says 2 of its 4
    with bp.timeline(lead=50 * ms):
        for k in range(8):
            bp.set_gpio(3, k % 2)
            bp.sleep(1 * ms)
    assert [r["n"] for r in pod.ran] == list(range(1, 9))
    sent = [i["n"] for i in pod.pushed()]
    assert sent.count(3) == 2 and sent.count(4) == 2 and sent.count(1) == 1


def test_pipelined_pushes_out_of_order_are_sent_again(monkeypatch):
    t, pod, bp = make(monkeypatch, batch_max=2)
    monkeypatch.setattr(tl_mod, "_pipelined", lambda p: True)
    pod.reorder_first_push = True                                # push 2 reaches the pod before push 1
    with bp.timeline(lead=50 * ms):
        for k in range(8):
            bp.set_gpio(3, k % 2)
            bp.sleep(1 * ms)
    assert [r["n"] for r in pod.ran] == list(range(1, 9))
    pushes = [[i["n"] for i in q["items"]] for q in pod.requests if q.get("op") == "tl_push"]
    assert pushes[0] == [3, 4] and pushes[1] == [1, 2]           # refused whole (a gap), then sent again
    assert sum(p.count(3) for p in pushes) == 2


def test_pipelined_pushes_carry_full_batches_when_dense(monkeypatch):
    # bench #357 (USB): with both pipeline slots taken, each command was sent alone once a slot freed,
    # a round trip for two commands, and the host never caught up. A partial batch now waits for a slot.
    t, pod, bp = make(monkeypatch, batch_max=4)
    monkeypatch.setattr(tl_mod, "_pipelined", lambda p: True)
    with warnings.catch_warnings(), bp.timeline(lead=50 * ms):
        warnings.simplefilter("ignore", BenchPodFaultWarning)    # the fake clock runs ahead of the threads
        for k in range(64):
            bp.set_gpio(3, k % 2)
            bp.sleep(200 * us)
    assert [r["n"] for r in pod.ran] == list(range(1, 65))
    sizes = [len(q["items"]) for q in pod.requests if q.get("op") == "tl_push"]
    assert sum(sizes) / len(sizes) >= 3.0, sizes                 # (a push refused for a gap is sent again)


def test_the_shipped_catalog_names_the_timeline_codes():
    from embeddedci.benchpod.errors import firmware_error
    from embeddedci.benchpod.sequences.wire import TL_FULL, TL_GAP, TL_STOPPED, error_name

    for code, name in (("BP0118", TL_STOPPED), ("BP0119", TL_GAP), ("BP0120", TL_FULL)):
        assert error_name(firmware_error("x", code=code, values={})) == name


def test_the_cloud_is_never_pipelined(monkeypatch):
    from embeddedci.benchpod.transport.cloud import CloudTransport

    class P:
        _transport = CloudTransport.__new__(CloudTransport)

    assert not tl_mod._pipelined(P())


@pytest.mark.parametrize("spacing_ms", [50, 20])
def test_the_cloud_catches_up_after_a_slow_push_with_full_pushes(monkeypatch, spacing_ms):
    # bench #357 round 4 (cloud, 170 ms round trips): one push took 830 ms, and then the recording thread,
    # which pushed itself, sent one command a round trip and never caught up (86 pushes for 100 commands).
    # The cloud's pushes go from a thread of their own, one at a time: what is recorded meanwhile goes next.
    from embeddedci.benchpod.sequences import core

    monkeypatch.setattr(core, "_is_cloud", lambda bp: True)
    t, pod, bp = make(monkeypatch, rtt=(0.085, 0.085))
    with warnings.catch_warnings(), bp.timeline(lead=500 * ms):
        warnings.simplefilter("ignore", BenchPodFaultWarning)
        for k in range(100):
            if k == 16:
                pod.stall_next_push = 0.66                       # the slow push
            bp.set_gpio(3, k % 2)
            bp.sleep(spacing_ms * ms)
    assert [r["n"] for r in pod.ran] == list(range(1, 101))
    sizes = [len(q["items"]) for q in pod.requests if q.get("op") == "tl_push"]
    assert len(sizes) <= 25 and max(sizes) <= 8, sizes
    assert sum(1 for n in sizes[3:-1] if n == 1) <= 2, sizes


def test_a_late_arrival_is_a_timing_warning_at_the_line_of_the_command(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with bp.timeline(lead=10 * ms) as tl:
            bp.set_gpio(3, 1)
            tl.sync()
            pod.stall_next_push = 0.1                         # the next push takes 100 ms to get there
            bp.set_gpio(3, 0)  # LATE-LINE
    w = [x for x in caught if issubclass(x.category, BenchPodFaultWarning)]
    assert len(w) == 1 and "late_arrival" not in str(w[0].message) and "arrived" in str(w[0].message)
    assert w[0].filename == __file__ and w[0].lineno == _line_of("# LATE-LINE")
    r = tl.result
    assert r.late_arrivals == 1 and r.verdict == "passed"
    f = r.faults[0]
    assert f.category == "timing" and f.raw["late_arrival"] is True and f.raw["late_us"] > 50_000


def test_timing_fail_makes_a_late_arrival_fail_the_test(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with pytest.raises(SequenceBenchError) as ei:
        with bp.timeline(lead=10 * ms, faults={"timing": "fail"}):
            bp.set_gpio(3, 1)
            pod.stall_next_push = 0.1
            bp.set_gpio(3, 0)                                # stamped with the first: both go late
            bp.sleep(1 * ms)
    text = str(ei.value)
    assert "timeline error: a bench fault" in text and f"{__file__}:" in text and "timing" in text
    assert "timing" in pod.run_opts["stop_on"]
    assert ei.value.result.verdict == "error"


def test_tol_on_sleep_makes_the_next_commands_timing_fault_fail(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with pytest.raises(SequenceBenchError):
        with bp.timeline(lead=10 * ms) as tl:
            bp.set_gpio(3, 1)
            tl.sync()
            bp.sleep(1 * ms, tol=50 * us)
            pod.stall_next_push = 0.1
            bp.set_gpio(3, 0)


def test_a_refused_command_is_raised_at_the_next_sync_point_with_its_line(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pod.refuse[2] = ("BP0100", "seq_bad_argument")
    with pytest.raises(SequenceBenchError) as ei:
        with bp.timeline():
            bp.set_gpio(3, 1)
            bp.can_write(0x123, b"\x01")  # REFUSED-LINE
            bp.set_gpio(3, 0)
            bp.adc_read("ext")            # the sync point: raised here
            pytest.fail("not reached")
    assert f"{__file__}:{_line_of('# REFUSED-LINE')}" in str(ei.value)
    assert "BP0100" in str(ei.value)
    # the timeline stopped: the rest was dropped and finally ran
    assert "tl_close" in pod.ops() and pod.finally_ran


def test_a_dut_fault_the_policy_fails_stops_the_pod_at_once(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pod.inject[2] = {"cat": "bus", "code": "BP0042", "message": "I2C NACK"}
    with pytest.raises(SequenceFaultError) as ei:
        with bp.timeline():
            bp.set_gpio(3, 1)
            bp.can_write(0x55, b"\x00")
            for _ in range(5):
                bp.sleep(1 * ms)
                bp.set_gpio(3, 0)
    assert "bus" in pod.run_opts["stop_on"]
    assert ei.value.result.verdict == "failed"
    assert [r["n"] for r in pod.ran] == [1, 2]                 # the pod stopped at the fault


def test_ignored_faults_do_not_stop_the_timeline(monkeypatch):
    t, pod, bp = make(monkeypatch)
    pod.inject[2] = {"cat": "bus", "code": "BP0042", "message": "I2C NACK"}
    with bp.timeline(faults={"bus": "ignore"}) as tl:
        bp.set_gpio(3, 1)
        bp.can_write(0x55, b"\x00")
        bp.set_gpio(3, 0)
    assert "bus" not in pod.run_opts["stop_on"]
    assert [r["n"] for r in pod.ran] == [1, 2, 3]
    assert tl.result.verdict == "passed" and tl.result.faults[0].action == "ignore"


def test_finally_and_safe_state_are_declared_first(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline() as tl:
        with tl.safe_state():
            bp.set_gpio(3, 0)
        with tl.cleanup():
            bp.set_gpio(3, 0)
            bp.target_power("5v", on=False)
        bp.set_gpio(3, 1)
        with pytest.raises(TimelineError, match="before the first timed command"):
            with tl.cleanup():
                pass
    assert pod.source == "\n".join([
        "@on_pod", "def timeline_block(bp):",
        "    with safe_state():", "        bp.gpio(3).low()",
        "    try:", "        pass", "    finally:", "        bp.gpio(3).low()", "        bp.power_off(\"5v\")",
    ]) + "\n"
    assert [i["bi"] for i in pod.pushed()] == ["gpio.high"]


def test_setup_and_untimed_commands_are_refused(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline():
        with pytest.raises(TimelineError, match="setup command"):
            bp.command({"cmd": "fpga_image", "image": 1})
        with pytest.raises(TimelineError, match="not a timed command"):
            bp.command({"cmd": "capture_la", "samples": 100})
        bp.set_gpio(3, 1)


def test_an_exception_in_the_block_stops_the_pod_and_propagates(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with pytest.raises(KeyError):
        with bp.timeline():
            bp.set_gpio(3, 1)
            bp.sleep(100 * ms)
            bp.set_gpio(3, 0)
            raise KeyError("boom")
    close = [q for q in pod.requests if q.get("op") == "tl_close"]
    assert close and close[0]["drain"] is False
    assert pod.finally_ran and bp._recorder is None


def test_an_empty_block_sends_nothing(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline() as tl:
        pass
    assert not [q for q in pod.requests if q["cmd"] == "sequence"]
    assert tl.result.items == 0 and tl.result.verdict == "passed"


def test_a_silent_host_trips_the_link_check(monkeypatch):
    """Without the heartbeat (off in these tests), a host that goes quiet longer than link_timeout trips the
    timeline on the pod: finally runs and the next sync point fails with a connection fault."""
    t, pod, bp = make(monkeypatch)
    with pytest.raises(SequenceBenchError, match="connection"):
        with bp.timeline(link_timeout=0.5):
            bp.set_gpio(3, 1)
            t.sleep(1.0)                                      # the test computes something for 1 s
            bp.set_gpio(3, 0)
    assert pod.finally_ran and pod.reason == "link"


def test_report_all_lists_every_command_with_its_times(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(report="all") as tl:
        bp.set_gpio(3, 1)
        bp.sleep(1 * ms)
        bp.set_gpio(3, 0)
    body = [s for s in tl.result.steps if s.section == "body"]
    assert [s.cmd for s in body] == ["gpio.high", "gpio.low"]
    assert body[1].planned == pytest.approx(1e-3) and body[1].started == pytest.approx(1e-3, abs=1e-8)
    assert body[0].late == 0 and body[0].level == "bounded"


def test_options_are_checked(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with pytest.raises(ValueError, match="lead"):
        bp.timeline(lead=0)
    with pytest.raises(ValueError, match="report"):
        bp.timeline(report="some")
    with pytest.raises(ValueError, match="link_timeout"):
        bp.timeline(link_timeout=0)
    with pytest.raises(ValueError, match="timeout"):
        bp.timeline(timeout=601)
    with bp.timeline():
        with pytest.raises(TimelineError, match="already open"):
            with bp.timeline():
                pass
        with pytest.raises(ValueError, match="tol"):
            bp.sleep(1 * ms, tol=-1)


def test_benchpod_sleep_outside_a_timeline_sleeps(monkeypatch):
    t, pod, bp = make(monkeypatch)
    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    bp.sleep(0.01)
    assert slept == [0.01]
    with pytest.raises(ValueError, match="tol"):
        bp.sleep(0.01, tol=1e-3)


class RealTime(FakeTime):
    """The fake pod on the real clock: the heartbeat thread runs for real."""

    @property  # type: ignore[override]
    def now(self) -> float:
        return time.monotonic()

    @now.setter
    def now(self, value: float) -> None:
        pass


def test_the_heartbeat_keeps_a_busy_test_alive(monkeypatch):
    t = RealTime()
    monkeypatch.setattr(tl_mod, "pod_has_timeline", lambda bp: True)
    pod = TlPod(t)
    bp = BenchPod(transport=pod, lease=False, api_key="", api_base="")
    with warnings.catch_warnings():
        warnings.simplefilter("error", BenchPodFaultWarning)
        _busy(bp)
    assert pod.reason != "link"


def _busy(bp):
    pod = bp._transport
    with bp.timeline(lead=20 * ms, link_timeout=0.4) as tl:
        bp.set_gpio(3, 1)
        before = len(pod.requests)
        time.sleep(0.8)                                       # the test is busy for twice the link timeout
        polls = [q for q in pod.requests[before:] if q.get("op") == "tl_poll"]
        tl.sync()                                             # go on from the pod's clock, not from before the wait
        bp.set_gpio(3, 0)
    assert len(polls) >= 3                                    # every quarter of the link timeout
    assert tl.result.verdict == "passed"
    assert [r["n"] for r in pod.ran] == [1, 2]


def test_claiming_a_pin_again_in_the_block_adds_no_item(monkeypatch):
    # benchpod.gpio(...) claims the pin on every call. On a pin already in that mode the claim was an extra
    # item at the same time as the edge, which drove the pin low first and pushed the edge ~30 us late.
    t, pod, bp = make(monkeypatch)
    pod.pin_modes.update({3: "output"})              # claimed before the block
    with bp.timeline(lead=50 * ms):
        bp.gpio(3).high()
        bp.sleep(1 * ms)
        bp.gpio(3).low()
        bp.gpio(5).high()                            # a pin not claimed before: its claim is an item
        bp.gpio(5).low()                             # ... once
    assert [(i["bi"], i["req"]["la"]) for i in pod.pushed()] == [
        ("gpio.high", 3), ("gpio.low", 3), ("gpio.low", 5), ("gpio.high", 5), ("gpio.low", 5)]


def test_pipeline_coalesces_partial_batch_until_heartbeat_needs_it(monkeypatch):
    t, pod, bp = make(monkeypatch)
    with bp.timeline(lead=50 * ms) as tl:
        bp.set_gpio(3, 1)
        t.sleep(0.030)
        assert tl._due()    # no heartbeat to send it later
        with monkeypatch.context() as m:
            m.setattr(tl, "_slots", 2)
            m.setattr(tl, "_bg", object())  # simulate a running heartbeat on the fake clock
            assert not tl._due()
            t.sleep(0.017)
            assert tl._due()
    assert [r["n"] for r in pod.ran] == [1]


def test_dense_pipeline_under_pressure_waits_for_batch_or_heartbeat(monkeypatch):
    t, pod, bp = make(monkeypatch, batch_max=4)
    with bp.timeline(lead=50 * ms) as tl:
        for k in range(5):
            bp.set_gpio(3, k % 2)
            bp.sleep(1 * ms)
        t.sleep(0.049)
        with monkeypatch.context() as m:
            m.setattr(tl, "_slots", 2)
            m.setattr(tl, "_bg", object())
            assert not tl._due(recording=True)
            assert tl._due()  # the next heartbeat can send the partial batch
            for k in range(2):
                bp.set_gpio(3, k % 2)
            assert len(tl._pending) == 3
            bp.set_gpio(3, 1)
            assert not tl._pending
    assert [len(q["items"]) for q in pod.requests if q.get("op") == "tl_push"] == [4, 4]


def test_push_space_is_bounded_and_never_completes_a_command(monkeypatch):

    _, _, bp = make(monkeypatch)
    tl = bp.timeline()
    tl._state, tl._depth, tl._slots = "open", 8, 2
    tl._polled_at = 6
    tl._absorb_push(tl_mod.TimedReply({"acc": 10, "free": 6}, 0, 1), [])
    assert tl._done == 0
    tl._make_room(4)  # fits the reported free slots and the poll interval
    assert tl._done == 0
    # One outstanding batch also needs reserving. Even with enough reported
    # input space, drain it for the outbox after a ring's worth of pushes.
    tl._inflight = [(None, [None])]
    monkeypatch.setattr(tl, "_drain", lambda: setattr(tl, "_state", "stopped"))
    tl._make_room(4)
    assert tl._state == "stopped"


@pytest.mark.parametrize("report,free", [("all", 4), ("faults", None), ("faults", True), ("faults", 9)])
def test_ignore_unusable_push_space(monkeypatch, report, free):
    _, _, bp = make(monkeypatch)
    tl = bp.timeline(report=report)
    tl._depth, tl._slots = 8, 2
    tl._absorb_push(tl_mod.TimedReply({"acc": 6, "free": free}, 0, 1), [])
    assert tl._room_until == tl._done == 0


@pytest.mark.parametrize("usb,lead,queued", [(True, 50, 0), (True, 5, 1), (False, 50, 1)])
def test_usb_paces_full_batches_only_with_reserve(monkeypatch, usb, lead, queued):
    _, pod, bp = make(monkeypatch, batch_max=2)
    monkeypatch.setattr(tl_mod, "_pipelined", lambda p: True)
    pod.usb_net = usb
    with bp.timeline(lead=lead * ms) as tl:
        bp.set_gpio(3, 1)
        bp.sleep(1 * ms)
        bp.set_gpio(3, 0)
        assert len(tl._inflight) == queued
    assert [r["n"] for r in pod.ran] == [1, 2]


@pytest.mark.parametrize("usb,lead,report,hint,depth", [
    (True, 300, "faults", 256, 32),
    (True, 250, "faults", 256, 256),
    (True, 249, "faults", None, 32),
    (True, 300, "all", None, 32),
    (False, 300, "faults", None, 32),
])
def test_usb_long_lead_uses_advertised_depth(monkeypatch, usb, lead, report, hint, depth):
    _, pod, bp = make(monkeypatch, depth=depth)
    pod.usb_net = usb
    with bp.timeline(lead=lead * ms, report=report) as tl:
        for _ in range(300):
            bp.set_gpio(3, 1)
            tl.sleep(1 * ms)
    assert pod.run_opts["timeline"].get("depth") == hint
    assert tl._depth == depth
    assert tl.result.items == 300


@pytest.mark.parametrize("usb,depth,size", [(True, 256, 8), (True, 64, 5), (False, 64, 5)])
def test_usb_queue_uses_advertised_batch_size(monkeypatch, usb, depth, size):
    _, pod, bp = make(monkeypatch, batch_max=size, depth=depth)
    monkeypatch.setattr(tl_mod, "_pipelined", lambda p: True)
    pod.usb_net = usb
    with bp.timeline(lead=300 * ms) as tl:
        for _ in range(size):
            bp.set_gpio(3, 1)
            bp.sleep(1 * ms)
        if usb:
            assert not tl._inflight
    assert [r["n"] for r in pod.ran] == list(range(1, size + 1))
    assert tl._batch_max == size
