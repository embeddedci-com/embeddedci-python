"""Tier "pod": LA pin ownership, GPIO, bias-resistor conflicts, capture triggers and wiring names.

    pytest packages/embeddedci/tests/e2e/test_e2e_gpio.py --benchpod-connection=<pod host>

Uses the unwired channels from the ``bench`` fixture (LA9/LA10 by default), the biased channel
``free_pull_la`` (LA6) and ``free_pulldown_la`` (LA7's pull-down) with nothing attached; each test
skips on a bench that sets its channels to ``none`` (README.md, "Bench profiles"). Needs firmware
with LA pin modes (``la_pins``); the trigger tests need gateware v35+ (``capture_trigger``).
"""

from __future__ import annotations

import threading
import time

import pytest

from embeddedci.benchpod import (
    PinConflictError,
    PullConflictError,
    PullDirectionError,
    Signal,
    Trigger,
    TriggerTimeout,
    Wiring,
)

from e2e_bench import FREE_LA, FREE_PULL_LA, FREE_PULLDOWN_LA
from e2e_helpers import ANALOG

pytestmark = pytest.mark.hardware


@pytest.fixture
def gpio_pod(pod):
    if not pod.capabilities.la_pins:
        pytest.skip("the pod firmware has no LA pin modes (capability la_pins)")
    pod.release_gpio()
    yield pod
    pod.release_gpio()


@pytest.fixture
def trigger_pod(gpio_pod):
    if not gpio_pod.capabilities.capture_trigger:
        pytest.skip("the pod gateware has no capture triggers (capability capture_trigger)")
    return gpio_pod


def _function(pod, la):
    return next(p for p in pod.la_pins() if p.la == la)


# -- GPIO + ownership ---------------------------------------------------------------------

@FREE_LA
def test_gpio_output_drives_and_reads_back(gpio_pod, bench):
    out = bench.free_la[0]
    pin = gpio_pod.gpio(out, "output", level=1)
    assert pin.read() == 1 and _function(gpio_pod, out).function == "gpio"
    pin.low()
    assert gpio_pod.pin_levels()[out] == 0
    pin.release()
    state = _function(gpio_pod, out)
    assert state.function == "none" and not state.in_use


@FREE_PULL_LA
def test_open_drain_releases_to_the_pull_up(gpio_pod, bench):
    ch = bench.free_pull_la
    gpio_pod.enable_pullup(ch)
    try:
        pin = gpio_pod.gpio(ch, "open_drain")
        assert pin.read() == 1                      # released: the pod's pull-up holds it high
        pin.low()
        assert pin.read() == 0
    finally:
        gpio_pod.release_gpio(ch)
        gpio_pod.disable_pullup(ch)


@FREE_PULLDOWN_LA
def test_pull_down_conflicts_with_open_drain_both_ways(gpio_pod, bench):
    ch = bench.free_pulldown_la
    gpio_pod.enable_pulldown(ch)
    try:
        with pytest.raises(PullConflictError) as ei:
            gpio_pod.gpio(ch, "open_drain")
        assert ei.value.la == ch and "pull-down" in str(ei.value)
    finally:
        gpio_pod.disable_pulldown(ch)
    gpio_pod.gpio(ch, "open_drain")
    try:
        with pytest.raises(PullConflictError):
            gpio_pod.enable_pulldown(ch)
    finally:
        gpio_pod.release_gpio(ch)
    gpio_pod.gpio(ch, "output", level=1)               # a push-pull output may sit on a pull-down
    gpio_pod.enable_pulldown(ch)
    gpio_pod.disable_pulldown(ch)


@FREE_PULL_LA
@FREE_PULLDOWN_LA
@FREE_LA
def test_pull_by_direction(gpio_pod, bench):
    """set_pull(la, "up" | "down" | "off"): the line follows, the other direction is refused with
    BP0024, a channel without a resistor with BP0023. Firmware with la_pull_dir answers itself;
    older firmware gets pullup on/off and the SDK refuses the same way."""
    up, down, bare = bench.free_pull_la, bench.free_pulldown_la, bench.free_la[0]
    if gpio_pod.supports("la_pull_strength"):
        for la in (up, down, bare):
            try:
                for direction, level in (("up", 1), ("down", 0)):
                    st = gpio_pod.set_pull(la, direction)
                    assert st.supported == ("up", "down") and st.state == direction
                    assert st.strength == "10k" and not st.held
                    assert gpio_pod.gpio(la, "input").read() == level
                    gpio_pod.release_gpio(la)
            finally:
                gpio_pod.release_gpio(la)
                gpio_pod.command({"cmd": "la_pull", "la": la, "pull": "auto"})
            assert la not in gpio_pod.enabled_pulls()
        return
    new_fw = gpio_pod.supports("la_pull_dir")
    try:
        st = gpio_pod.set_pull(up, "up")
        assert st.state == "up" and st.supported == ("up",) and st.ohms
        assert gpio_pod.gpio(up, "input").read() == 1
        gpio_pod.release_gpio(up)
        st = gpio_pod.set_pull(down, "down")
        assert st.state == "down" and st.supported == ("down",)
        assert gpio_pod.gpio(down, "input").read() == 0
        gpio_pod.release_gpio(down)
        if new_fw:
            assert gpio_pod.pull_state(up).raw.get("dirs") == ["up"]
        for la, want, have in ((down, "up", "down"), (up, "down", "up")):
            with pytest.raises(PullDirectionError) as ei:
                gpio_pod.set_pull(la, want)
            assert (ei.value.code, ei.value.la, ei.value.want, ei.value.have) == ("BP0024", la, want, have)
            assert f"LA{la} supports pull-{have} only on this board" in str(ei.value)
        with pytest.raises(PullDirectionError) as ei:
            gpio_pod.set_pull(bare, "up")
        assert ei.value.code == "BP0023" and ei.value.la == bare
        assert gpio_pod.set_pull(bare, "off").supported == ()
        assert gpio_pod.pull_state(bare).state == "off"
        assert sorted(gpio_pod.enabled_pulls()) == sorted([up, down])
    finally:
        gpio_pod.release_gpio(up, down)
        gpio_pod.set_pull(up, "off")
        gpio_pod.set_pull(down, "off")
    assert up not in gpio_pod.enabled_pulls() and down not in gpio_pod.enabled_pulls()


@FREE_LA
def test_uart_is_refused_on_a_gpio_pin_until_released(gpio_pod, bench):
    rx, tx = bench.free_la
    gpio_pod.gpio(tx)
    with pytest.raises(PinConflictError) as ei:
        gpio_pod.open_uart(rx=rx, tx=tx)
    assert (ei.value.code, ei.value.la, ei.value.function) == ("BP0031", tx, "gpio")
    assert ei.value.owner == "gpio"
    gpio_pod.release_gpio(tx)
    with gpio_pod.open_uart(rx=rx, tx=tx):
        assert {_function(gpio_pod, rx).function, _function(gpio_pod, tx).function} == {"uart_rx", "uart_tx"}
        with pytest.raises(PinConflictError) as ei:
            gpio_pod.gpio(tx)
        assert ei.value.function == "uart_tx"
    assert not _function(gpio_pod, tx).in_use            # the session released its pins


@FREE_LA
def test_step_train_on_a_gpio_output_keeps_it_gpio(gpio_pod, bench):
    ch = bench.free_la[0]
    pin = gpio_pod.gpio(ch, "output", level=0)
    pin.pulse(0.002, count=5)
    time.sleep(0.1)
    state = _function(gpio_pod, ch)
    assert state.function == "gpio" and state.level == 0


@FREE_LA
def test_la_voltage_cannot_change_while_pins_are_in_use(gpio_pod, bench, rev3):
    if not rev3:
        pytest.skip("switching the LA bank needs a rev3 pod")
    gpio_pod.gpio(bench.free_la[0])
    with pytest.raises(Exception, match="in use"):
        gpio_pod.set_la_voltage(1.8)
    gpio_pod.set_la_voltage(3.3)                          # the current voltage is always fine


@FREE_LA
def test_wiring_signal_names(gpio_pod, bench):
    out, inp = bench.free_la
    previous = gpio_pod.wiring
    gpio_pod.wiring = Wiring(uart_rx=None, uart_tx=None, i2c_sda=None, i2c_scl=None,
                             swd_swclk=None, swd_swdio=None,
                             signals=[Signal("E2E_OUT", out, "output", active_low=True),
                                      Signal("E2E_IN", inp)])
    try:
        sig = gpio_pod.signal("e2e_out")
        sig.configure()                                   # inactive = high for an active-low output
        assert sig.read() == 1 and not sig.is_active()
        sig.activate()
        assert sig.read() == 0 and gpio_pod.read_gpio("E2E_OUT") == 0
    finally:
        gpio_pod.wiring = previous


# -- triggers ---------------------------------------------------------------------------

def _capture_in_thread(pod, **kwargs):
    result = {}

    def run():
        try:
            result["capture"] = pod.capture_la(**kwargs)
        except BaseException as exc:  # re-raised on the test thread
            result["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result


@FREE_LA
def test_rising_trigger_starts_the_capture_at_the_edge(trigger_pod, bench):
    ch = bench.free_la[0]
    pin = trigger_pod.gpio(ch, "output", level=0)
    thread, result = _capture_in_thread(trigger_pod, samples=20_000, sample_rate_hz=1_000_000,
                                        trigger=Trigger(ch, "rising"), trigger_timeout=5.0)
    time.sleep(0.5)                                       # the capture is waiting for the edge
    pin.high()
    thread.join()
    if "error" in result:
        raise result["error"]
    la = result["capture"]
    assert la.trigger == Trigger(ch, "rising")
    assert la.level_at(ch, 0.002) == 1                    # high from (almost) the first sample
    assert la.first_edge(ch, "falling") is None


@FREE_LA
def test_level_trigger_fires_at_once(trigger_pod, bench):
    ch = bench.free_la[0]
    trigger_pod.gpio(ch, "output", level=1)
    start = time.monotonic()
    la = trigger_pod.capture_la(4096, sample_rate_hz=1_000_000, trigger=Trigger(ch, "high"),
                                trigger_timeout=5.0)
    assert time.monotonic() - start < 4.0 and la.duty_cycle(ch) == 1.0


@FREE_LA
def test_trigger_timeout_aborts_and_later_captures_are_untriggered(trigger_pod, bench):
    quiet = bench.free_la[1]
    with pytest.raises(TriggerTimeout) as ei:
        trigger_pod.capture_la(4096, sample_rate_hz=1_000_000, trigger=Trigger(quiet, "rising"),
                               trigger_timeout=0.5)
    assert ei.value.la == quiet and ei.value.edge == "rising"
    start = time.monotonic()
    assert len(trigger_pod.capture_la(4096, sample_rate_hz=1_000_000)) == 4096
    assert time.monotonic() - start < 5.0


@FREE_LA
@ANALOG
def test_triggered_adc_capture(trigger_pod, bench):
    ch = bench.free_la[0]
    pin = trigger_pod.gpio(ch, "output", level=0)
    result = {}

    def run():
        result["capture"] = trigger_pod.capture_adc(8192, sample_rate_hz=100_000,
                                                    trigger=Trigger(ch, "rising"), trigger_timeout=5.0)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.5)
    pin.high()
    thread.join()
    assert len(result["capture"]) == 8192 and result["capture"].trigger.la == ch


@FREE_LA
@ANALOG
def test_triggered_capture_of_the_current_input(trigger_pod, bench):
    """An LA edge starts a capture of the 4-20 mA input (J8) like any other: amps, t = 0 on the
    edge, alone and together with the logic channels."""
    if not trigger_pod.capabilities.calibrate:
        pytest.skip("this pod's firmware does not report its current_in fit")
    ch = bench.free_la[0]
    pin = trigger_pod.gpio(ch, "output", level=0)
    result = {}

    def run_adc():
        result["adc"] = trigger_pod.capture_adc(4096, sample_rate_hz=100_000, source="current_in",
                                                trigger=Trigger(ch, "rising"), trigger_timeout=5.0)

    def run_both():
        result["both"] = trigger_pod.capture_correlated(
            adc_samples=2048, adc_sample_rate_hz=100_000, la_samples=2048, la_sample_rate_hz=1_000_000,
            source="current_in", trigger=Trigger(ch, "rising"), trigger_timeout=5.0)

    for run in (run_adc, run_both):
        pin.low()
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.5)
        pin.high()
        thread.join()
    trigger_pod.analog_path("off")
    adc, both = result["adc"], result["both"]
    assert len(adc.currents) == 4096 and adc.trigger.la == ch and adc.source == "current_in"
    assert len(both.adc.currents) == 2048 and both.adc.trigger.la == ch
    assert both.la.channel(ch)[-1] == 1                 # the edge that started it is in the logic half


@FREE_LA
def test_step_train_is_timed_from_the_trigger(trigger_pod, bench):
    ch = bench.free_la[0]
    pin = trigger_pod.gpio(ch, "output", level=0)
    thread, result = _capture_in_thread(trigger_pod, samples=100_000, sample_rate_hz=1_000_000,
                                        trigger=Trigger(ch, "rising"), trigger_timeout=5.0)
    time.sleep(0.5)
    pin.pulse(0.002, count=10)                            # 2 ms high, 2 ms low
    thread.join()
    la = result["capture"]
    widths = la.pulse_widths(ch, level=1)
    assert len(widths) >= 8 and all(abs(w - 0.002) < 0.0002 for w in widths), widths
    assert la.frequency(ch) == pytest.approx(250.0, rel=0.02)


@FREE_LA
@pytest.mark.parametrize("async_", [False, True])
def test_on_pod_supply_capture_keeps_hard_uart_edges(gpio_pod, bench, async_):
    """Generate 8N1 'U' on an unwired pin, with enough idle time to sample either side.
    No DUT UART or power switching required. Check both scheduled timing and measured bits."""
    from embeddedci.benchpod import on_pod_source, us

    if not all(gpio_pod.supports(f) for f in ("sequence_hard", "sequence_power_capture")):
        pytest.skip("requires hard steps and sequence power capture")
    pin = bench.free_la[0]
    high, low = f"    bp.gpio({pin}).high()\n", f"    bp.gpio({pin}).low()\n"
    bit = "    sleep(50 * us)\n"
    src = "def send(bp):\n" + high + "    sleep(20 * ms)\n" + (low + bit + high + bit) * 5
    src += "    sleep(20 * ms)\n" + low
    send = on_pod_source(src, require="hard", async_=async_, capture={
        "rate": 1_000_000, "power": "5v", "uart": {"rx": pin, "baud": 20000, "parity": "none", "stop_bits": 1}})
    run = send(gpio_pod)
    writes = [s for s in run.steps if s.cmd.startswith("gpio")]
    assert len(writes) == 12
    assert all(s.hard and not s.ran_bounded and not s.guarantee_broken for s in writes)
    cap = run.capture
    assert cap.has_la and not cap.truncated and cap.power and not cap.power.truncated
    frames = cap.uart_frames()
    assert frames[0].ok and frames[0].value == 0x55
    assert frames[0].start_us == pytest.approx(20000, abs=2)
    times, _, _ = cap.power_trace()
    assert min(times) < 20000 * us and max(times) > 20500 * us
