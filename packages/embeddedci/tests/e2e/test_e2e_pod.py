"""Tier "pod": every 2.x SDK feature that needs the pod but no DUT.

    pytest packages/embeddedci/tests/e2e/test_e2e_pod.py --benchpod-connection=<pod host>

Analog tests loop the DAC back into the ADC through the pod's internal calibration relays. DAC
outputs stay at or below BENCHPOD_E2E_DAC_MAX_V (3.3 V); the bipolar 12v output is only driven with
BENCHPOD_E2E_ALLOW_12V=1. Each test leaves the pod quiet.
"""

from __future__ import annotations

import datetime
import os
import time

import pytest

from embeddedci.benchpod import BenchPod, Trigger

from embeddedci.benchpod import (
    BenchPodError,
    CanReadResult,
    DacOutput,
    FirmwareError,
    FpgaImage,
    FpgaImageInfo,
    LoopInputMap,
    PowerStatus,
    ResetState,
    TargetStatus,
    UsbCcStatus,
    build_constant_curve,
    build_linear_curve,
    curve_output_at,
    dsp,
)
from embeddedci.benchpod.constants import ANALOG_PATHS
from embeddedci.benchpod.control_loop import CURVE_POINTS
from embeddedci.benchpod.decode import decode_uart

from e2e_bench import FREE_LA, FREE_PULL_LA, UART_SENSOR_TX
from e2e_helpers import (ANALOG, HOST_CLOCK_REL, SETTLE, adc_levels, events_during, host_clock_rate, p2p,
                         split_levels, has_dac_mux, require_shared_dac,
)

pytestmark = pytest.mark.hardware


# -- identity, state, errors ---------------------------------------------------------

def test_status_and_capabilities(pod):
    status = pod.status()
    assert isinstance(status, dict) and status.get("board"), status
    caps = pod.refresh_capabilities()
    assert caps.board == status["board"]
    if caps.board == "stm32h563":
        assert caps.analyzer
        if pod.can_analog:
            assert caps.adc_bits == 16 and caps.scope


def test_la_voltage_is_selected_from_conftest(pod):
    state = pod.get_la_voltage()
    assert state.voltage == 3.3 and state.is_set


def test_1v8_bank(pod, rev3):
    try:
        if rev3:
            assert pod.set_la_voltage(1.8).voltage == 1.8
        else:
            with pytest.raises(FirmwareError, match="v3"):
                pod.set_la_voltage(1.8)
    finally:
        pod.set_la_voltage(3.3)
    assert pod.get_la_voltage().voltage == 3.3


def test_target_and_power_status_are_typed(pod, bench):
    ts, ps = pod.target_status(), pod.power_status()
    assert isinstance(ts, TargetStatus) and isinstance(ps, PowerStatus)
    rail = ps.supply(bench.supply)
    assert rail.ok and isinstance(rail.bus_voltage, float) and isinstance(rail.current, float)


def test_reset_line_and_usb_cc(pod, rev3):
    if rev3:
        assert isinstance(pod.reset_state(), ResetState)
        assert isinstance(pod.usb_cc(), UsbCcStatus)
    else:
        with pytest.raises(FirmwareError, match="v3"):
            pod.reset_target(pulse=0.01)
        with pytest.raises(FirmwareError, match="v3"):
            pod.usb_cc()


@pytest.mark.parametrize("bad_call", [
    lambda p: p.analog_path("5v"),
    lambda p: p.dac_output("off", volts=1.0),
    lambda p: p.adc_read("sma"),
    lambda p: p.enable_pullup(15),
    lambda p: p.enable_pulldown(0),
    lambda p: p.set_la_voltage(2.5),
    lambda p: p.generate("sine", freq_hz=100, amplitude=0.0),
    lambda p: p.capture_adc(0),
    lambda p: p.capture_la(64, sample_rate_hz=0),
    lambda p: p.replay([1.0], dac_path="24v"),
    lambda p: p.fpga_image(3),
    lambda p: p.la_step(9, steps=0, delay=0.001),
    lambda p: p.can_write(0x10, list(range(65))),
    lambda p: p.decode([0, 1], "jtag"),     # not a decoder (can, usb, modbus... are)
    lambda p: p.control_loop(vmin=50000, vmax=1000),
], ids=["analog_path alias", "volts on off", "adc source", "pullup on LA15", "pulldown on LA0",
        "la voltage", "zero amplitude", "zero samples", "zero rate", "dac path", "fpga image",
        "zero steps", "65 CAN bytes", "protocol", "inverted clamp"])
def test_invalid_arguments_raise_before_touching_the_pod(pod, bad_call):
    with pytest.raises(ValueError):
        bad_call(pod)


def test_firmware_errors_surface_as_firmware_error(pod):
    with pytest.raises(FirmwareError):
        pod.command({"cmd": "no_such_command"})


# -- analog ----------------------------------------------------------------------------

@ANALOG
@pytest.mark.parametrize("path", [p for p in ANALOG_PATHS if p != "dac_12v"])
def test_analog_path_applies(pod, path):
    state = pod.analog_path(path)
    assert state.path == path
    # `path` alone is the pod echoing the string we sent. The mux and relay registers are what the
    # hardware was actually set to, so assert on those — and that re-reading returns the same thing
    # rather than only reflecting the last write.
    assert (state.dac_mux_register, state.cal_relay_register) == \
        (pod.analog_path(path).dac_mux_register, pod.analog_path(path).cal_relay_register)


@ANALOG
def test_analog_paths_are_not_all_the_same_switch_setting(pod):
    """Distinct paths must drive distinct hardware, not just return distinct names."""
    settings = {p: (s.dac_mux_register, s.cal_relay_register)
                for p in ANALOG_PATHS if p != "dac_12v"
                for s in [pod.analog_path(p)]}
    assert len(set(settings.values())) > 1, f"every path set the same registers: {settings}"


@ANALOG
def test_dac_output_codes_match_the_sdk_volts_mapping(pod, bench):
    rows = []
    points = [("3v3", 0.5), ("3v3", 1.5), ("5v", 1.0), ("5v", min(2.5, bench.dac_max_v))]
    if bench.allow_12v:
        points += [("12v", -1.0), ("12v", 0.0), ("12v", 1.0)]
    for path, volts in points:
        out = pod.dac_output(path, volts=volts)
        lo, hi = dsp.dac_path_range_v(path)
        rows.append((path, volts, out.voltage, out.code, round((volts - lo) / (hi - lo) * 255)))
        assert isinstance(out, DacOutput) and out.path == path
    pod.dac_output("off")
    assert all(abs(fw - sdk) <= 2 for *_, fw, sdk in rows), f"(path, V, achieved, fw code, sdk code): {rows}"
    assert all(abs(achieved - volts) < 0.06 for _, volts, achieved, _, _ in rows), rows


@ANALOG
def test_dac_output_reads_back_through_the_adc(pod):
    for volts in (1.0, 2.5):
        pod.dac_output("5v", volts=volts)
        time.sleep(0.1)
        reading = pod.adc_read("cal1")
        assert abs(reading.voltage - volts) < 0.1, (volts, reading)


@ANALOG
def test_current_out_holds_a_current_and_the_dac_follows(pod):
    """The 4-20 mA output (J9) with nothing wired: the replies, and the DAC behind them.

    No loop supply is needed. The DAC is read back through the internal 5 V loopback, which is
    the voltage the transmitter's input gets. That readback routes the 5 V output for a moment,
    so it is only done at 12 mA (2.5 V there). Whether loop current flows needs the bench fixture
    in embeddedci-server/hwe2e.
    """
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    try:
        rng = pod.current_out_range()
        assert rng.current is None and rng.code is None
        assert 0.0039 < rng.min_current < 0.0042 and 0.0199 < rng.max_current < 0.0202, rng

        low = pod.current_out(0.004)                      # under the live zero: the lowest it does
        assert low.code == 0 and low.current == pytest.approx(rng.min_current)

        # The pod's line (a fit per board revision) from two of its own replies above the floor.
        # min_current is not the line's zero: the lowest codes all give a floor above it.
        q, top = pod.current_out(0.008), pod.current_out(0.020)
        per_code = (top.current - q.current) / (top.code - q.code)
        assert per_code == pytest.approx(0.016 / 65535, rel=0.03), per_code

        mid = pod.current_out(0.012)
        # Good to a few codes, because the replies are in whole microamps.
        want_code = q.code + (0.012 - q.current) / per_code
        assert mid.current == pytest.approx(0.012, abs=2e-6) and abs(mid.code - want_code) <= 4, mid
        time.sleep(0.1)
        if has_dac_mux(pod):
            readback = pod.adc_read("cal1").voltage       # routes the 5 V output: about 2.49 V
            assert abs(readback - mid.code / 65536 * 4.99) < 0.06, (mid, readback)

        top = pod.current_out(0.020)                      # switches the 5 V output off again
        assert top.current == pytest.approx(0.020, abs=2e-6)
        assert pod.analog_path("current_out").dac_mux_register & 0x09 == 0   # both mux enables off

        with pytest.raises(BenchPodError, match="out of range"):
            pod.current_out(0.002)                        # there is no level below the live zero
        with pytest.raises(ValueError, match="amps"):
            pod.current_out(12)                           # milliamps by mistake
    finally:
        pod.current_out(0.004)                            # dac_stop would leave the loop where it was
        pod.analog_path("off")


@ANALOG
def test_waveforms_on_the_current_output_reach_the_dac(pod):
    """generate and replay on ``current_out`` with nothing wired: the levels asked for in amps are
    what the DAC holds, read back through the internal 5 V loopback (up to 2.5 V on the 5 V
    output while it is read). Stopping returns the DAC to the live zero."""
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    require_shared_dac(pod)
    rng = pod.current_out_range()

    def dac_volts(amps: float) -> float:
        code = (amps - rng.min_current) / (rng.max_current - rng.min_current) * 65535
        return code / 65536 * 4.99

    def check(readings) -> None:
        hi, lo = split_levels(readings, dac_volts(0.009))
        assert hi is not None and lo is not None, readings
        assert abs(hi - dac_volts(0.012)) < 0.15 and abs(lo - dac_volts(0.006)) < 0.15, (hi, lo)

    try:
        with pod.generate("square", freq_hz=2, amplitude=0.003, offset=0.009, dac_path="current_out"):
            check(adc_levels(pod, "cal1", 1.3))
        time.sleep(0.1)
        assert pod.adc_read("cal1").voltage < 0.1          # the handle went back to the live zero

        wave = [0.006] * 1000 + [0.012] * 1000             # 1 s at each level, shallow replay
        with pod.replay(wave, dac_path="current_out", sample_rate_hz=1000) as h:
            assert h.samples == 2000 and not h.deep
            check(adc_levels(pod, "cal1", 2.6))
        time.sleep(0.1)
        assert pod.adc_read("cal1").voltage < 0.1
    finally:
        pod.current_out(0.004)
        pod.analog_path("off")


@ANALOG
def test_capture_of_the_current_input_is_in_amps(pod):
    """A capture of J8 with nothing wired: amps, about zero, from the pod's own fit."""
    if os.environ.get("BENCHPOD_E2E_J8_WIRED") == "1":
        pytest.skip("BENCHPOD_E2E_J8_WIRED=1: something is connected to J8")
    if not pod.capabilities.calibrate:
        pytest.skip("this pod's firmware does not report its current_in fit")
    cap = pod.capture_adc(2048, sample_rate_hz=400_000, source="current_in")
    pod.analog_path("off")
    assert len(cap.currents) == len(cap.volts) == 2048
    mean = sum(cap.currents) / len(cap.currents)
    assert abs(mean) < 100e-6, f"J8 open captures {mean * 1e6:.0f} uA: is something connected?"


# The 4-20 mA terminals are the pod's one DAC and one ADC on another analog path, so every FPGA
# timing feature has to work on them as on the voltage paths. These need nothing wired: the DAC
# is watched through the internal 5 V loopback (`cal1`), which is the voltage the transmitter's
# input gets. That routes the 5 V output, so the levels stay at or below 12 mA (2.5 V there).

def _loop_dac_volts(pod, amps: float) -> float:
    """What the 5 V loopback reads while the 4-20 mA output holds ``amps``."""
    rng = pod.current_out_range()
    return (amps - rng.min_current) / (rng.max_current - rng.min_current) * 65535 / 65536 * 4.99


def _mean(values) -> float:
    return sum(values) / len(values)


@ANALOG
def test_current_input_is_captured_with_the_logic_channels(pod):
    """ADC + LA off one trigger, with the analog half on J8: amps next to the logic words."""
    if os.environ.get("BENCHPOD_E2E_J8_WIRED") == "1":
        pytest.skip("BENCHPOD_E2E_J8_WIRED=1: something is connected to J8")
    if not pod.capabilities.calibrate:
        pytest.skip("this pod's firmware does not report its current_in fit")
    cc = pod.capture_correlated(adc_samples=2048, adc_sample_rate_hz=400_000, la_samples=4096,
                                la_sample_rate_hz=1_000_000, source="current_in")
    pod.analog_path("off")
    assert cc.adc.source == "current_in" and len(cc.adc.currents) == 2048 and len(cc.la) == 4096
    assert abs(_mean(cc.adc.currents)) < 100e-6, cc.adc.currents[:8]
    # One ADC: the next capture of the SMA is volts again, with no current.
    ext = pod.capture_adc(256, source="ext")
    assert ext.source == "ext" and ext.currents == []


@ANALOG
def test_slow_captures_of_the_open_input_stay_within_the_documented_shift(pod):
    """Below 400 kS/s the input stage reads a little higher. The docs say 10 to 20 uA; this pins
    it under 60 uA at the slowest rate the Capture tab offers."""
    if os.environ.get("BENCHPOD_E2E_J8_WIRED") == "1":
        pytest.skip("BENCHPOD_E2E_J8_WIRED=1: something is connected to J8")
    if not pod.capabilities.calibrate:
        pytest.skip("this pod's firmware does not report its current_in fit")
    means = {rate: _mean(pod.capture_adc(4096, sample_rate_hz=rate, source="current_in").currents)
             for rate in (400_000, 200_000, 80_000)}
    pod.analog_path("off")
    assert all(abs(m) < 60e-6 for m in means.values()), means
    assert -10e-6 < means[80_000] - means[400_000] < 40e-6, means


@ANALOG
def test_a_current_waveform_starts_on_the_capture_t0(pod):
    """The DAC co-trigger on the 4-20 mA output: armed, the waveform's first sample lands on the
    capture's t0, so the capture opens on the first level and steps to the second."""
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    require_shared_dac(pod)
    if not pod.capabilities.dac_cotrig:
        pytest.skip("the running gateware has no DAC co-trigger")
    hi, lo = _loop_dac_volts(pod, 0.012), _loop_dac_volts(pod, 0.006)
    try:
        pod.current_out(0.004)
        wave = [0.012] * 200 + [0.006] * 200             # 20 ms at each level
        with pod.replay(wave, dac_path="current_out", sample_rate_hz=10_000, on_capture=True) as h:
            assert h.cotrig
            pod.analog_path("cal1")                      # watch the DAC; the waveform is not running yet
            time.sleep(SETTLE)
            cc = pod.capture_correlated(adc_samples=3600, adc_sample_rate_hz=100_000, la_samples=1024)
        first, second = _mean(cc.adc.volts[200:1700]), _mean(cc.adc.volts[2300:3600])
        assert abs(first - hi) < 0.15 and abs(second - lo) < 0.15, (first, second, hi, lo)
    finally:
        pod.current_out(0.004)
        pod.analog_path("off")


@ANALOG
def test_stop_dac_after_freezes_the_loop_current(pod):
    """The capture-timed DAC cut on the 4-20 mA output: the waveform runs, then the DAC freezes,
    so the loop HOLDS a current from the waveform. It does not fall back to 4 mA by itself."""
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    require_shared_dac(pod)
    lo, hi = _loop_dac_volts(pod, 0.006), _loop_dac_volts(pod, 0.012)
    try:
        handle = pod.generate("square", freq_hz=200, amplitude=0.003, offset=0.009, dac_path="current_out")
        pod.analog_path("cal1")
        time.sleep(SETTLE)
        cc = pod.capture_correlated(adc_samples=8192, adc_sample_rate_hz=20_000, la_samples=1024,
                                    stop_dac_after=0.1)
        early, late = cc.adc.volts[200:1800], cc.adc.volts[-1600:]
        assert max(early) - min(early) > (hi - lo) * 0.7, "the current waveform was not running at the start"
        assert max(late) - min(late) < 0.15, "the DAC was still toggling after stop_dac_after"
        held = _mean(late)
        assert min(abs(held - lo), abs(held - hi)) < 0.15, (held, lo, hi)   # one of the two levels, held
        handle.stop()                                    # this is what returns the loop to its live zero
        time.sleep(0.1)
        assert pod.adc_read("cal1").voltage < 0.1
    finally:
        pod.current_out(0.004)
        pod.analog_path("off")


@ANALOG
def test_dac_stop_alone_leaves_the_loop_where_it_was(pod):
    """`dac_stop` stops the DAC engine and nothing else: a held current stays. Going back to
    4 mA takes `current_out(0.004)`, which is what the handles and the web Stop do."""
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    require_shared_dac(pod)
    try:
        pod.current_out(0.012)
        pod.dac_stop()
        time.sleep(0.1)
        assert abs(pod.adc_read("cal1").voltage - _loop_dac_volts(pod, 0.012)) < 0.1
        pod.current_out(0.004)
        time.sleep(0.1)
        assert pod.adc_read("cal1").voltage < 0.1
    finally:
        pod.current_out(0.004)
        pod.analog_path("off")


@ANALOG
def test_a_current_switches_the_voltage_outputs_off(pod):
    """One DAC: the voltage outputs would follow the current, so setting one switches them off,
    and it leaves the ADC relays alone (J8 stays routed)."""
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    require_shared_dac(pod)
    try:
        pod.dac_output("5v", volts=0.0)
        pod.analog_path("current_in")
        assert pod.command({"cmd": "dac_mux"})["ctrl1_en"] == 1
        pod.current_out(0.004)
        mux = pod.command({"cmd": "dac_mux"})
        assert mux["ctrl1_en"] == 0 and mux["ctrl2_en"] == 0, mux
        assert pod.lowlevel.cal_switch_status()["current_in"] == 1
    finally:
        pod.analog_path("off")


@ANALOG
def test_a_current_leaves_the_voltage_outputs_alone_on_the_quad_dac(pod):
    """Quad DAC: the 4-20 mA output has its own channel, so a current does not move the 5 V output."""
    if not pod.capabilities.current_out:
        pytest.skip("this pod's firmware has no current_out command")
    if has_dac_mux(pod):
        pytest.skip("one shared DAC: a current switches the voltage outputs off")
    try:
        pod.dac_output("5v", volts=2.0)
        before = pod.adc_read("cal1").voltage
        assert abs(before - 2.0) < 0.06, before
        pod.current_out(0.012)
        time.sleep(0.1)
        assert abs(pod.adc_read("cal1").voltage - before) < 0.01
    finally:
        pod.current_out(0.004)
        pod.dac_stop()
        pod.analog_path("off")


@ANALOG
def test_current_in_reads_zero_with_j8_open(pod):
    """The 4-20 mA input (J8) with nothing wired: about 0 mA, and the current matches the voltage."""
    if os.environ.get("BENCHPOD_E2E_J8_WIRED") == "1":
        pytest.skip("BENCHPOD_E2E_J8_WIRED=1: something is connected to J8")
    reading = pod.adc_read("current_in")
    pod.analog_path("off")
    if reading.current is None:
        pytest.skip("this pod's firmware does not report the loop current")
    # 249 ohm up to analog module v3r4; from v4 the pod reports about 100 ohm (firmware 3.10.13+).
    ohms = reading.sense_ohms or 249.0
    assert reading.current == pytest.approx(reading.voltage / ohms, abs=4e-6)
    limit = 30e-6 if pod.capabilities.calibrate and pod.calibration().calibrated else 100e-6
    assert abs(reading.current) < limit, f"J8 open reads {reading.current * 1e6:.0f} uA: is something connected?"


@ANALOG
def test_generate_levels_are_volts(pod):
    pod.analog_path("cal1")
    with pod.generate("square", freq_hz=2, amplitude=0.8, offset=1.5, dac_path="5v", route=False):
        readings = adc_levels(pod, "cal1", 1.3)
    hi, lo = split_levels(readings, 1.5)
    # offset ± amplitude, within one 8-bit step (~20 mV) plus DAC/ADC calibration error
    assert hi is not None and lo is not None, readings
    assert abs(hi - 2.3) < 0.15 and abs(lo - 0.7) < 0.15, (hi, lo, readings)


@ANALOG
def test_generate_on_the_bipolar_12v_path_centres_on_zero(pod, bench):
    if not bench.allow_12v:
        pytest.skip("set BENCHPOD_E2E_ALLOW_12V=1 when nothing is wired to the 12v output")
    pod.analog_path("cal2")
    with pod.generate("square", freq_hz=2, amplitude=1.0, dac_path="12v", route=False):
        readings = adc_levels(pod, "cal2", 1.3)
    hi, lo = split_levels(readings, 0.0)
    assert hi is not None and lo is not None, readings
    assert abs(hi - 1.04) < 0.2 and abs(lo + 1.0) < 0.2, (hi, lo)


@ANALOG
def test_route_false_keeps_a_loopback_and_route_true_reroutes(pod):
    pytest.importorskip("numpy")
    pod.analog_path("cal1")
    with pod.generate("sine", freq_hz=200, amplitude=0.8, offset=1.5, route=False):
        assert pod.lowlevel.cal_switch_status()["cal1"] == 1
        time.sleep(SETTLE)
        cap = pod.capture_adc(8192, sample_rate_hz=20_000)
    assert abs(cap.dominant_frequency() - 200) < 5 and p2p(cap) > 800, (cap.dominant_frequency(), p2p(cap))
    pod.analog_path("cal1")
    with pod.generate("sine", freq_hz=200, amplitude=0.8, offset=1.5, dac_path="5v"):
        assert pod.lowlevel.cal_switch_status()["cal1"] == 0  # dac_out re-routed the output


@ANALOG
def test_capture_adc_source_routes_the_input(pod):
    pod.analog_path("off")
    cap = pod.capture_adc(256, source="cal1")
    assert cap.source == "cal1" and len(cap) == 256
    assert pod.lowlevel.cal_switch_status()["cal1"] == 1


@ANALOG
def test_replay_volts_on_the_loopback(pod):
    pytest.importorskip("numpy")
    pod.analog_path("cal1")
    with pod.replay([0.8] * 50 + [2.2] * 50, dac_path="5v", sample_rate_hz=10_000, route=False) as h:
        time.sleep(SETTLE)
        cap = pod.capture_adc(8192, sample_rate_hz=20_000)
    assert h.samples == 100 and not h.deep
    assert abs(cap.dominant_frequency() - 100) < 5 and p2p(cap) > 800


@ANALOG
def test_co_triggered_replay_arms_on_the_capture(pod):
    if not pod.capabilities.dac_cotrig:
        pytest.skip("the running gateware has no DAC co-trigger")
    pod.analog_path("cal1")
    with pod.replay([0.8] * 50 + [2.2] * 50, sample_rate_hz=10_000, route=False, on_capture=True) as h:
        assert h.cotrig
        cc = pod.capture_correlated(adc_samples=4096, adc_sample_rate_hz=20_000, la_samples=1024)
    assert p2p(cc.adc) > 800


@ANALOG
def test_stop_dac_after_cuts_the_output_mid_capture(pod):
    pod.analog_path("cal1")
    pod.generate("square", freq_hz=200, amplitude=0.8, offset=1.5, route=False)
    time.sleep(SETTLE)
    cc = pod.capture_correlated(adc_samples=8192, adc_sample_rate_hz=20_000, la_samples=1024,
                                stop_dac_after=0.1)
    early, late = cc.adc.counts[200:1800], cc.adc.counts[-1600:]
    assert max(early) - min(early) > 800, "the DAC was not running at the start of the capture"
    assert max(late) - min(late) < 300, "the DAC was still toggling after stop_dac_after"


@ANALOG
def test_a_restarted_dac_plays_the_new_waveform_from_its_first_sample(pod):
    # Gateware <= v32 ran the first pass of a DAC start at the PREVIOUS waveform's length, so a
    # 5 kHz square (181 samples) after a 200 Hz one (2034) played ~2 ms of stale 200 Hz levels.
    # The co-trigger puts DAC sample 0 on the capture's t0, so that first pass is in the window.
    np = pytest.importorskip("numpy")
    if not pod.capabilities.dac_cotrig:
        pytest.skip("the running gateware has no DAC co-trigger")
    pod.analog_path("cal1")
    with pod.generate("square", freq_hz=200, amplitude=0.8, offset=1.5, route=False):
        time.sleep(0.05)
    with pod.generate("square", freq_hz=5000, amplitude=0.8, offset=1.5, route=False,
                      on_capture=True) as h:
        assert h.cotrig
        cap = pod.capture_adc(4000, sample_rate_hz=400_000)
    blocks = np.asarray(cap.counts, dtype=np.int64)[:4000].reshape(-1, 100)   # 0.25 ms each
    spread = blocks.max(axis=1) - blocks.min(axis=1)
    flat = np.flatnonzero(spread[1:] <= 800) + 1
    assert flat.size == 0, f"the square stalled in blocks {flat.tolist()} (spreads {spread.tolist()})"


@ANALOG
def test_generated_frequency_matches_the_adc_clock(pod):
    # The firmware picks the DAC divider and period from its model of what one DAC sample costs
    # in the gateware (max(divider, 3) + 51 clk48).  If the gateware's frame sequencing drifts
    # from that model, every generated frequency is off by ~2% per clock of difference.  The ADC
    # shares the FPGA clock and its own rate is held to the host clock below, so it is the ruler.
    np = pytest.importorskip("numpy")
    pod.analog_path("cal1")
    freq = 1000.0
    with pod.generate("square", freq_hz=freq, amplitude=0.8, offset=1.5, route=False):
        time.sleep(SETTLE)
        cap = pod.capture_adc(400_000, sample_rate_hz=400_000)
    counts = np.asarray(cap.counts, dtype=np.int64)
    high = counts > (counts.max() + counts.min()) // 2
    rises = np.flatnonzero(~high[:-1] & high[1:]) + 1
    rises = rises[np.insert(np.diff(rises) > 100, 0, True)]      # one per 400-sample period
    assert len(rises) > 900, f"only {len(rises)} rising edges in 1 s of a {freq:.0f} Hz square"
    measured = (len(rises) - 1) * cap.sample_rate_hz / (rises[-1] - rises[0])
    assert measured == pytest.approx(freq, rel=0.002), (
        f"generate({freq:.0f} Hz) plays {measured:.2f} Hz — the firmware's DAC rate model and the "
        f"gateware disagree")


def _measure(pod, waveform: str, samples: int):
    """Volts of one firmware ``measure``: one DAC period of ``samples`` points, captured by the ADC
    phase-locked to it. The SDK does not wrap it, so this goes through the raw command."""
    np = pytest.importorskip("numpy")
    counts = pod.command({"cmd": "measure", "waveform": waveform, "freq_hz": 1000,
                          "samples": samples, "enc": "dec"})   # decimal: the default is base64
    assert len(counts) == samples, (waveform, samples, len(counts))
    return np.array([pod.capabilities.counts_to_volts(c) for c in counts])


@ANALOG
def test_measure_captures_one_period_of_the_played_waveform(pod):
    # measure ties the DAC period to the capture count (gateware MEASURE), so the capture holds
    # exactly one period. It does not route the analog path: without cal1 it reads the idle SMA.
    # The second square uses a different length, so a stale period from the first run shows up.
    np = pytest.importorskip("numpy")
    lat = 4                                   # lead-in: the previous DAC level + 2-3 samples of latency
    pod.analog_path("cal1")
    try:
        runs = [(w, n, _measure(pod, w, n))
                for w, n in (("square", 256), ("sine", 256), ("square", 128))]
    finally:
        pod.analog_path("off")
    for wave, n, v in runs:
        assert v.max() - v.min() > 2.0, (wave, n, v.round(2).tolist())
        if wave == "square":
            # The capture opens on whatever level the DAC held before (a previous test's), and the
            # first played sample reaches the ADC 2-3 samples in (where the DAC update falls against
            # the ADC's sample clock varies by one).  So measure that lead-in: a rise within the
            # first few samples, then exactly one fall half a period after it.
            mid = (np.median(v[4:n // 2]) + np.median(v[n // 2 + 4:])) / 2
            high = v > mid
            edges = np.flatnonzero(high[1:] != high[:-1]) + 1
            lead = 0
            if edges.size and edges[0] <= 4 and high[edges[0]]:
                lead, edges = int(edges[0]), edges[1:]
            assert edges.size == 1, (n, lead, edges.tolist(), v.round(2).tolist())
            fall = int(edges[0])
            if lead:   # the lead-in was visible: the fall is exactly half a period after it
                assert abs(fall - (lead + n // 2)) <= 1, (n, lead, fall)
            else:      # the DAC already sat high: no lead-in to measure, so the fall lands half a
                # period in, give or take the latency and where the edge crosses the midpoint
                # (seen at 128-131 for n=256).  A stale period would put it tens of samples off.
                assert n // 2 - 1 <= fall <= n // 2 + 4, (n, fall)
        else:
            ac = v[lat:] - v[lat:].mean()
            phase = 2 * np.pi * np.arange(lat, n) / n
            fit = np.hypot(ac @ np.sin(phase), ac @ np.cos(phase)) * 2 / len(ac)
            rms_fit, rms = fit / np.sqrt(2), np.sqrt((ac ** 2).mean())
            assert rms_fit > 0.97 * rms, f"not one sine period: fit {rms_fit:.3f} V of {rms:.3f} V rms"
            # peak and trough half a period apart, both past the lead-in (the capture can open on
            # the previous test's DAC level, e.g. 5 V from a square, which would outrank the peak)
            peak, trough = int(np.argmax(v[lat:])) + lat, int(np.argmin(v[lat:])) + lat
            assert abs(abs(peak - trough) - n // 2) <= 8, (peak, trough)


# -- captures ----------------------------------------------------------------------------

@ANALOG
def test_capture_adc_shallow_and_deep(pod):
    shallow = pod.capture_adc(4096, sample_rate_hz=100_000)
    deep = pod.capture_adc(100_000, sample_rate_hz=400_000)   # above 32768: streams from PSRAM
    assert len(shallow) == 4096 and shallow.sample_rate_hz > 0
    assert len(deep) == 100_000 and deep.duration == pytest.approx(100_000 / deep.sample_rate_hz)


def test_capture_la(pod):
    la = pod.capture_la(65536, sample_rate_hz=1_000_000)
    assert len(la) == 65536 and la.sample_rate_hz == pytest.approx(1e6, rel=0.05)


@ANALOG
def test_capture_correlated(pod):
    cc = pod.capture_correlated(adc_samples=4096, adc_sample_rate_hz=100_000,
                                la_samples=4096, la_sample_rate_hz=1_000_000)
    assert len(cc.adc) == 4096 and len(cc.la) == 4096


@FREE_LA
def test_la_step_pulses_show_up_in_a_logic_capture(pod, bench):
    ch = bench.free_la[0]
    steps, delay = 400, 0.002
    t0 = time.monotonic()
    pod.la_step(ch, steps=steps, delay=delay)
    try:
        la = pod.capture_la(200_000, sample_rate_hz=1_000_000)
        # 200k samples at 1 MS/s = 0.2 s of a train pulsing every 2 * delay (4 ms) = ~50 pulses,
        # so ~100 edges. `> 0` would pass on a single spurious edge; bound it on both sides and
        # check the measured pulse width matches the delay we asked for.
        edges = la.edges(ch)
        assert 60 < edges < 140, f"expected ~100 edges on LA{ch} in 0.2 s, saw {edges}"
        widths = la.pulse_widths(ch)
        assert widths, f"no complete pulses on LA{ch}"
        median = sorted(widths)[len(widths) // 2]
        assert median == pytest.approx(delay, rel=0.15), \
            f"pulse width {median * 1e3:.2f} ms, asked for {delay * 1e3:.2f} ms"
    finally:
        # la_step returns at once but the FPGA keeps pulsing (one pulse per 2 * delay: ~1.6 s here)
        # and refuses another train as "busy" until it ends, so wait it out for the next test.
        time.sleep(max(0.0, t0 + steps * 2 * delay + 0.1 - time.monotonic()))


# The step train is timed by the pod's own 24 MHz clock, so its frequency read through the
# capture's reported rate is exact only when that rate is the one the pod really ran. 1 MHz is
# 24 MHz / 24 and shallow, so the tests above can't tell; these rates are rounded down to a whole
# divider (2.304 MHz -> 24/11 = 2.18 MHz), or, with no rate given, the fastest that fits the burst
# ring (100K samples -> 4.8 MHz, 300K -> 3.43 MHz). Firmware that reports the request instead fails
# by 5-25%.
@FREE_LA
@pytest.mark.parametrize("samples,rate_hz", [(20_000, 2_304_000), (20_000, 12_000_000),
                                             (100_000, None), (300_000, None)])
def test_la_reports_the_rate_it_achieved(pod, bench, samples, rate_hz):
    ch = bench.free_la[0]
    delay = 10e-6                                           # 10 us high, 10 us low: 50 kHz
    top = rate_hz or 12_000_000
    steps = min(65535, int((samples / 3_000_000 + 0.15) / (2 * delay)) + 1)
    t0 = time.monotonic()
    pod.la_step(ch, steps=steps, delay=delay)
    try:
        la = pod.capture_la(samples, sample_rate_hz=rate_hz)
        assert la.sample_rate_hz <= top
        assert la.frequency(ch) == pytest.approx(50_000, rel=0.002), (
            f"a 50 kHz train reads {la.frequency(ch):.0f} Hz at the reported "
            f"{la.sample_rate_hz:.0f} Hz: the capture ran at another rate")
        widths = la.pulse_widths(ch)
        assert min(widths) > 0.9 * delay, "samples were dropped"
    finally:
        time.sleep(max(0.0, t0 + steps * 2 * delay + 0.1 - time.monotonic()))


# Firmware 3.10.0+ refuses an explicit rate a capture cannot run at (it used to slow it down), and
# says what would work: the most samples at that rate and the fastest rate for that depth.
def test_la_rate_that_does_not_fit_is_refused(pod):
    fw = str(pod.status().get("firmware") or pod.status().get("version") or "0")
    if tuple(int(x) for x in (fw.split(".") + ["0", "0"])[:3] if x.isdigit()) < (3, 10, 0):
        pytest.skip(f"firmware {fw} slows such a capture down instead of refusing it")
    with pytest.raises(FirmwareError, match=r"does not fit 100000 samples: at most 65536 samples at 12.0 MS/s"):
        pod.capture_la(100_000, sample_rate_hz=12_000_000)


# Above 12 MS/s (gateware v50+) the pod records the changes at 48 MS/s and replies in the same form:
# FPGA-timed 4 us pulses must measure exactly 4 us in samples at 48, 24 and 16 MS/s.
def _needs_v50(pod):
    if int(pod.status().get("gateware") or 0) < 50:
        pytest.skip("needs gateware v50 (LA above 12 MS/s)")


@FREE_LA
@pytest.mark.parametrize("rate_hz,width", [(48_000_000, 192), (24_000_000, 96), (16_000_000, 64)])
def test_la_above_12_msps_reads_exact_pulse_widths(pod, bench, rate_hz, width):
    _needs_v50(pod)
    ch = bench.free_la[0]
    delay = 4e-6
    pod.la_step(ch, steps=20_000, delay=delay)                # 160 ms of 4 us / 4 us
    try:
        la = pod.capture_la(100_000, sample_rate_hz=rate_hz)
        assert la.sample_rate_hz == rate_hz and len(la) == 100_000 and not la.truncated
        bits = la.channel(ch)
        runs, n = [], 1
        for a, b in zip(bits, bits[1:]):
            if a == b:
                n += 1
            else:
                runs.append(n)
                n = 1
        runs = runs[1:]
        assert len(runs) > 100 and set(runs) == {width}, f"pulse widths {sorted(set(runs))}, want {width}"
    finally:
        time.sleep(0.2)


@FREE_LA
def test_la_pre_trigger_returns_the_samples_before_it(pod, bench, benchpod_connection):
    # The line is held low (an undriven LA pin may read high) and the pulse train starts from a
    # second connection 100 ms after the arm, so 2000 samples of history exist when it fires.
    import threading

    _needs_v50(pod)
    ch = bench.free_la[0]
    pin = pod.gpio(ch, "output", level=0)
    errors = []

    def train():
        try:
            time.sleep(0.1)
            with BenchPod(benchpod_connection, la_voltage=None) as other:
                other.la_step(ch, steps=2_000, delay=4e-6)
        except Exception as e:                                # pragma: no cover - reported below
            errors.append(e)

    th = threading.Thread(target=train)
    th.start()
    try:
        la = pod.capture_la(10_000, sample_rate_hz=48_000_000,
                            trigger=Trigger(ch, "rising", pre_samples=2_000), trigger_timeout=5.0)
    finally:
        th.join()
        time.sleep(0.1)
        pin.release()
    assert not errors, errors
    assert la.pre_samples == 2_000 and len(la) == 12_000
    bits = la.channel(ch)
    assert set(bits[:la.pre_samples]) == {0}, "the line was not low before the trigger"
    assert bits[la.pre_samples] == 1, "the trigger index is not on the rising edge"


# The host clock is the independent reference for the capture clock: events sent at known host
# times land at sample indices, and the fitted slope is the real sample rate. The drift a wrong
# rate causes grows with the capture length (samples / 24 MHz regardless of rate: ~170 ms for
# the LA test, ~80 ms for the ADC test), far above the few ms of wired network jitter; Wi-Fi
# needs the wider HOST_CLOCK_REL (e2e_helpers).
@FREE_LA
def test_la_sample_rate_matches_the_host_clock(pod, bench):
    np = pytest.importorskip("numpy")
    ch = bench.free_la[0]
    # Every event must land inside the 4 s acquisition: one sent after it queues behind the
    # read-back, and the queued ones then go out back to back, where a fast link (the USB
    # network) can send a step while the previous 1 ms train still holds the pin. 18 events
    # end at ~3.8 s.
    la, stamps = events_during(lambda: pod.capture_la(4_000_000, sample_rate_hz=1_000_000),
                               lambda k: pod.la_step(ch, steps=1, delay=0.001),
                               count=18, interval=0.2)
    bits = np.asarray(la.channel(ch), dtype=np.int8)
    rate = host_clock_rate(np.flatnonzero(np.diff(bits) == 1) + 1, stamps)
    assert rate == pytest.approx(la.sample_rate_hz, rel=HOST_CLOCK_REL), (
        f"the LA really samples at {rate:.0f} Hz ({rate / la.sample_rate_hz:.4f}x the reported "
        f"{la.sample_rate_hz:.0f} Hz)")


@ANALOG
def test_adc_sample_rate_matches_the_host_clock(pod):
    np = pytest.importorskip("numpy")
    pod.analog_path("cal1")

    def toggle_dac(k):  # a 5 kHz burst on even events, flat on odd ones
        if k % 2 == 0:
            pod.generate("square", freq_hz=5000, amplitude=0.8, offset=1.5, route=False)
        else:
            pod.dac_stop()

    # Every event must land inside the 5 s acquisition (the fire loop starts ~0.4 s in): a command
    # sent after it ends queues behind the read-back (~4 s as base64, ~30 s as decimal text on
    # firmware without capture_b64) and can time out.  18 events end at ~4.7 s; the fit needs 8.
    cap, stamps = events_during(lambda: pod.capture_adc(2_000_000, sample_rate_hz=400_000),
                                toggle_dac, count=18, interval=0.25)
    block = 100
    counts = np.asarray(cap.counts, dtype=np.int64)
    blocks = counts[: len(counts) // block * block].reshape(-1, block)
    # Each block's swing around its own middle, modulo 65536: on the analog module with the quad
    # DAC the cal1 loopback reads 0 V at the top of the ADC's code range, where noise wraps between
    # 65535 and 0 and a flat block would look like a 65535-count swing.
    mid = np.median(blocks, axis=1, keepdims=True)
    centred = (blocks - mid + 32768) % 65536 - 32768
    swing = centred.max(axis=1) - centred.min(axis=1)
    active = swing > 800
    if not active.any():
        pytest.skip("no DAC burst on the cal1 loopback: the DAC does not reach the ADC on this pod")
    edges = (np.flatnonzero(np.diff(active.astype(np.int8)) != 0) + 1) * block
    rate = host_clock_rate(edges, stamps)
    assert rate == pytest.approx(cap.sample_rate_hz, rel=HOST_CLOCK_REL), (
        f"the ADC really samples at {rate:.0f} Hz ({rate / cap.sample_rate_hz:.4f}x the reported "
        f"{cap.sample_rate_hz:.0f} Hz)")


# -- DAC replay depth vs gateware image ----------------------------------------------------

@ANALOG
def test_deep_replay_is_refused_on_the_loop_image_without_switching(loop_image):
    with pytest.raises(BenchPodError, match="DEEP_REPLAY"):
        loop_image.replay([1.0] * 4096, dac_path="5v", route=False, switch_image=False)
    assert loop_image.refresh_capabilities().dac_control_loop  # still on the loop image


@ANALOG
def test_deep_replay_switches_to_the_deep_replay_image(loop_image):
    np = pytest.importorskip("numpy")
    pod = loop_image
    period = [0.8] * 100 + [2.2] * 100                 # 100 Hz at 20 kS/s
    with pod.replay(period * 41, dac_path="5v", sample_rate_hz=20_000) as h:
        assert h.deep and h.switched_image is not None
        assert h.switched_image.image == FpgaImage.DEEP_REPLAY
        pod.analog_path("cal1")                        # after the switch, which resets the FPGA
        time.sleep(0.5)
        adc = pod.capture_adc(8192, sample_rate_hz=20_000)
    assert pod.refresh_capabilities().dac_deep_replay
    assert abs(adc.dominant_frequency() - 100) < 5 and int(np.ptp(adc.counts)) > 800


@ANALOG
def test_control_loop_switches_to_the_loop_image(deep_image):
    pod = deep_image
    if not pod.capabilities.dac_loop_sources:
        pytest.skip("the gateware has no selectable loop input")
    with pod.control_loop(curve=build_linear_curve(30000), source="fixed", input_code=0) as loop:
        assert loop.switched_image is not None and loop.switched_image.image == FpgaImage.LOOP
        pod.analog_path("dac_3v3")
        time.sleep(0.1)
        assert loop.probe().loop_input == 0
    assert pod.refresh_capabilities().dac_control_loop


@ANALOG
def test_control_loop_without_switching_is_refused_on_the_deep_replay_image(deep_image):
    with pytest.raises(BenchPodError, match="switch_image"):
        deep_image.control_loop(curve=build_linear_curve(30000), switch_image=False)
    assert deep_image.refresh_capabilities().dac_deep_replay  # still on the deep-replay image


@ANALOG
def test_control_loop_fixed_input_indexes_the_curve(loop_image):
    pod = loop_image
    if not pod.capabilities.dac_loop_sources:
        pytest.skip("the running gateware has no selectable loop input")
    pod.analog_path("dac_3v3")  # keep the physical output at or below 3.3 V
    curve = build_linear_curve(60000)
    with pod.control_loop(curve=curve, k=32767, source="fixed", input_code=0) as loop:
        for code in (0, 32768, 65535):
            state = loop.set_input(code)
            assert state.input_code == code
            time.sleep(0.1)
            pt = loop.probe()
            assert pt.loop_input == code and abs(pt.v - curve_output_at(curve, code)) < 1500, (code, pt)


@ANALOG
def test_control_loop_sweep_advances(loop_image):
    pod = loop_image
    if not pod.capabilities.dac_loop_sources:
        pytest.skip("the running gateware has no selectable loop input")
    pod.analog_path("dac_3v3")
    with pod.control_loop(curve=build_linear_curve(60000), source="sweep", step=256) as loop:
        # The sweep wraps every 256 ticks, so one probe can land on the same input by chance.
        seen = {loop.probe().loop_input}
        for pause in (0.013, 0.029, 0.05):
            time.sleep(pause)
            seen.add(loop.probe().loop_input)
        assert len(seen) > 1, seen


@ANALOG
def test_control_loop_input_map(loop_image):
    pod = loop_image
    if not pod.capabilities.dac_loop_input_map:
        pytest.skip("the running gateware has no loop input map")
    pod.analog_path("dac_3v3")
    with pod.control_loop(curve=build_linear_curve(30000),
                          input_map=LoopInputMap(mv_per_unit=2.0, range_min=0, range_max=500)) as loop:
        assert loop.armed


def _regulator_curve(setpoint_v, lo, hi, n=CURVE_POINTS):
    """out = 2*setpoint - in over a 0-5 V input axis: slope -1 through the setpoint, so through a
    unity wire the only fixed point is in == setpoint."""
    return [int(round((min(max(2 * setpoint_v - 5.0 * i / (n - 1), 0.0), 4.8) - lo) / (hi - lo) * 65535))
            for i in range(n)]


@ANALOG
def test_control_loop_regulates_through_the_external_wire(loop_image, bench):
    # The loop closed through real wiring: DAC 0-5 V output -> ADC front SMA.  The input map puts
    # the curve on a 0-5 V axis, so the loop must hold the SMA at the setpoint; then again at a
    # second setpoint (a re-arm must use the new curve).  Then the over-range trip: a curve that
    # drives past 3.5 V must latch the trip, park the output at vmin, and say so.
    if not bench.ext_loop:
        pytest.skip("set BENCHPOD_E2E_EXT_LOOP=1 when the DAC 0-5 V output is wired to the ADC SMA")
    pod = loop_image
    if not pod.capabilities.dac_loop_input_map:
        pytest.skip("the running gateware has no loop input map")
    lo, hi = dsp.dac_path_range_v("5v")
    volts = pod.capabilities.counts_to_volts
    vmap = LoopInputMap(mv_per_unit=1000.0, range_min=0.0, range_max=5.0)
    pod.dac_output("5v")
    pod.adc_read("ext")                                   # route the ADC to the SMA
    for setpoint in (2.0, 3.0):
        with pod.control_loop(curve=_regulator_curve(setpoint, lo, hi), k=8192, source="adc",
                              input_map=vmap) as loop:
            time.sleep(0.5)
            got = [volts(loop.probe().i) for _ in range(10)]
            assert all(abs(v - setpoint) < 0.1 for v in got), (setpoint, [round(v, 3) for v in got])

    trip_map = LoopInputMap(mv_per_unit=1000.0, range_min=0.0, range_max=5.0, trip=3.5)
    with pod.control_loop(curve=build_constant_curve(int(4.5 / hi * 65535)), k=8192, source="adc",
                          input_map=trip_map) as loop:
        time.sleep(0.5)
        pt = loop.probe()
        assert volts(pt.i) < 0.5, f"a tripped loop must park at vmin, the SMA reads {volts(pt.i):.2f} V"
        if pt.tripped is not None:                        # firmware that reports the trip
            assert pt.tripped, pt
            assert pod.status().get("loop_tripped") is True


@ANALOG
def test_deep_replay_plays_while_capturing(deep_image):
    pytest.importorskip("numpy")
    pod = deep_image
    pod.analog_path("cal1")
    period = [0.8] * 100 + [2.2] * 100                 # 100 Hz at 20 kS/s
    with pod.replay(period * 41, dac_path="5v", sample_rate_hz=20_000, route=False) as h:
        time.sleep(0.5)
        adc = pod.capture_adc(8192, sample_rate_hz=20_000)
    assert h.deep
    assert abs(adc.dominant_frequency() - 100) < 5 and p2p(adc) > 800


@ANALOG
def test_fpga_image_round_trip(pod):
    running = pod._running_image()
    back = FpgaImage(running.image) if running is not None else (
        FpgaImage.LOOP if pod.refresh_capabilities().dac_control_loop else FpgaImage.DEEP_REPLAY)
    other = FpgaImage.DEEP_REPLAY if back == FpgaImage.LOOP else FpgaImage.LOOP
    info = pod.fpga_image(other)
    try:
        assert isinstance(info, FpgaImageInfo) and info.image == int(other)
        caps = pod.capabilities
        assert caps.dac_deep_replay if other == FpgaImage.DEEP_REPLAY else caps.dac_control_loop
        assert len(pod.capture_la(4096, sample_rate_hz=1_000_000)) == 4096  # PSRAM path healthy
    finally:
        assert pod.fpga_image(back).image == int(back)


# -- digital -------------------------------------------------------------------------------

def test_bias_resistors_report_their_direction(pod):
    """Read-only, so it runs on a bench that wires every channel."""
    if pod.supports("la_pull_strength"):
        for la in range(1, 15):
            state = pod.pull_state(la)
            assert state.supported == ("up", "down")
            assert state.direction in (state.supported if state.enabled else (None,))
    else:
        assert [pod.pull_state(la).direction for la in range(1, 9)] == ["up"] * 6 + ["down"] * 2


@FREE_PULL_LA
def test_bias_resistors_are_direction_aware(pod, bench):
    ch = bench.free_pull_la
    before = pod.pull_state(ch)
    flip = "off" if before.enabled else before.supported[0]
    try:
        assert pod.set_pull(ch, flip).enabled == (not before.enabled)
        assert (ch in pod.enabled_pulls()) == (not before.enabled)
    finally:
        pod.set_pull(ch, before.state)


@pytest.fixture
def sensors(pod):
    """``pod.sensors``, skipping on firmware without it; stops every instance and the stimulus."""
    if not pod.supports("sensors"):
        pytest.skip("firmware without sensor emulation (no 'sensors' capability)")
    try:
        yield pod.sensors
    finally:
        for stop in (pod.sensors.stop_stimulus, pod.sensors.stop):
            try:
                stop()
            except BenchPodError:
                pass


def _i2c_pins(bench):
    return {"sda": bench.i2c_sda, "scl": bench.i2c_scl}


def test_sensor_emulation(pod, sensors, bench):
    s = sensors.start("bmp280", pins=_i2c_pins(bench),
                      values={"temperature_c": 21.0, "pressure_pa": 100_000})
    assert s.kind == "i2c" and s.started.get("image") == "emulation"
    assert s.regs(0xD0, 1) == [0x58]
    before_regs = s.regs(0xFA, 3)
    s.set(temperature_c=30.0)
    assert s.status()["running"]
    # A changed value must reach the register image: the BMP280 temperature lives in 0xFA..0xFC.
    assert s.regs(0xFA, 3) != before_regs, "set did not change the emulated temperature registers"
    assert isinstance(s.capture(1024, wait_for_traffic=False), list)
    if pod.supports("sensor_la_trigger"):
        # sensor_la waits for the DUT's next transaction: either the bus is quiet on this bench
        # (TriggerTimeout after the timeout) or the capture holds the transaction that fired it.
        from embeddedci.benchpod.errors import TriggerTimeout

        t0 = time.monotonic()
        try:
            txns = s.i2c_transactions(1024, timeout_s=0.5)
        except TriggerTimeout as exc:
            # BP0039: the SDK names the trigger "start" (an I2C START), not an edge.
            assert exc.code == "BP0039" and exc.la == bench.i2c_sda and exc.edge == "start", exc
            assert time.monotonic() - t0 >= 0.4, "the pod gave up before the timeout"
        else:
            assert txns, "a triggered sensor capture holds no transaction"
    status = s.status()
    assert status["slot"].startswith("i2c") and status["bus"]["transfers"] is None
    assert s.stop() == ["bmp280"]
    assert s.status() == {}


@ANALOG
def test_control_loop_leaves_the_emulation_image_only_once_the_sensors_stopped(sensors, bench, pod):
    """The pod never switches back from the emulation image: the SDK does, when nothing needs it."""
    s = sensors.start("bmp280", pins=_i2c_pins(bench))
    assert pod._running_image().image == FpgaImage.EMULATION
    with pytest.raises(BenchPodError, match=r"bp\.sensors\.stop\(\)"):
        pod.control_loop(curve=[0, 30000, 60000])
    s.stop()
    loop = pod.control_loop(curve=[0, 30000, 60000])
    try:
        assert loop.switched_image is not None and loop.switched_image.image == FpgaImage.LOOP
    finally:
        pod.dac_stop()


def test_library_sensors(sensors, bench):
    """BME280, SHT4x and MPU-6050 from the library: the start, a reading reaching the register
    image, the ranges. (examples/process-node-stm32 reads them over a real bus with a DUT.)"""
    names = {e.name for e in sensors.library().entries}
    assert {"bmp280", "bme280", "sht4x", "mpu6050", "gps_nmea"} <= names
    s = sensors.start("bme280", pins=_i2c_pins(bench), values={"humidity_pct": 30})
    assert s.info["i2c"]["address"].lower() == "0x76" and s.regs(0xD0, 1) == [0x60]
    before = s.regs(0xFD, 2)
    s.set(humidity_pct=70)
    assert s.status()["values"]["humidity_pct"] == 70
    assert s.regs(0xFD, 2) != before, "humidity registers did not move"
    with pytest.raises(BenchPodError, match="humidity_pct"):
        s.set(humidity_pct=150)
    s.stop()

    s = sensors.start("sht4x", pins=_i2c_pins(bench), values={"temperature_c": 25.0})
    t = s.regs(0xFD, 2)     # the 0xFD command's answer
    assert abs(-45 + 175 * (t[0] << 8 | t[1]) / 65535 - 25.0) < 0.01
    s.stop()

    s = sensors.start("mpu6050", pins=_i2c_pins(bench), values={"accel_z_g": 1.0})
    assert s.regs(0x75, 1) == [0x68]
    assert s.status()["values"]["accel_z_g"] == 1.0


def test_two_i2c_sensors_share_a_bus(sensors, bench):
    a = sensors.start("bmp280", instance="baro", pins=_i2c_pins(bench))
    b = sensors.start("sht4x", instance="hygro", pins=_i2c_pins(bench))
    running = {i["instance"] for i in sensors.status()["instances"] if i.get("running")}
    assert running == {"baro", "hygro"}
    assert a.regs(0xD0, 1) == [0x58]
    b.stop()
    assert {i["instance"] for i in sensors.status()["instances"]} == {"baro"}


def test_validate_reports_a_broken_definition(sensors):
    assert sensors.validate("bme280")["name"] == "bme280"
    broken = sensors.library().load("bmp280")
    broken["registers"][0] = {"at": 0xD0, "u8": "no_such_name + 1"}
    with pytest.raises(FirmwareError, match="no_such_name"):
        sensors.validate(broken)
    assert sensors.status()["instances"] == []


def test_fault_and_stimulus(sensors, bench):
    s = sensors.start("bmp280", instance="env", pins=_i2c_pins(bench))
    s.fault("stuck")
    assert s.status()["faults"], s.status()
    s.clear_fault()
    assert not s.status()["faults"]
    sensors.load_stimulus({"format": 1, "kind": "stimulus", "name": "warm", "signals": {
        "temperature_c": [{"shape": "ramp", "start": 20, "end": 40, "duration_s": 2}]}})
    sensors.start_stimulus()
    time.sleep(1.0)
    st = sensors.status()
    assert st["stimulus"]["running"] and 20 < s.status()["values"]["temperature_c"] < 40, st
    sensors.stop_stimulus()
    assert not sensors.status()["stimulus"]["running"]


def _nmea_lines(pod, ch, baud, seconds):
    rate = min(baud * 20, 1_200_000)           # >= 10 samples a bit
    cap = pod.capture_la(int(rate * seconds), sample_rate_hz=rate)
    frames = decode_uart(cap.words, rx=ch, baud=baud, sample_rate_hz=cap.sample_rate_hz)
    text = "".join(chr(f.value) for f in frames if not f.error)
    return [line for line in text.split("\r\n") if line.startswith("$") and "*" in line]


def _nmea_ok(line):
    body, cs = line[1:].rsplit("*", 1)
    x = 0
    for c in body:
        x ^= ord(c)
    return f"{x:02X}" == cs.strip()


@UART_SENSOR_TX
def test_gps_receiver_prints_nmea(pod, sensors, bench):
    """The library's NMEA GPS on a free channel or a DUT UART RX line (BENCHPOD_E2E_UART_SENSOR_TX),
    decoded from an LA capture: checksummed sentences with the fix and time we set, a 10 Hz subset
    at another baud rate, the no-fix form. The pod only transmits: a DUT RX pin is an input."""
    ch = bench.uart_sensor_tx
    utc = int(datetime.datetime(2026, 10, 8, 12, 34, 56, tzinfo=datetime.timezone.utc).timestamp())
    fix = {"lat_deg": 50.8466123, "lon_deg": 4.3527987, "sats": 9, "speed_kmh": 0, "fix": 1,
           "utc_start": utc}
    gps = sensors.start("gps_nmea", instance="gps", pins={"tx": ch}, values=fix)
    assert gps.kind == "uart"
    lines = _nmea_lines(pod, ch, 9600, 1.3)
    assert len([line for line in lines if _nmea_ok(line)]) >= 6, lines
    rmc = [line for line in lines if line.startswith("$GPRMC") and _nmea_ok(line)]
    assert rmc and ",A,5050.79674,N,00421.16792,E," in rmc[0], rmc
    assert rmc[0][7:13] in ("123456", "123457"), rmc[0]

    gps = sensors.start("gps_nmea", instance="gps", pins={"tx": ch}, baud=115200,
                        values={**fix, "rate_hz": 10, "sentences": 1 | 4})   # RMC + GGA
    lines = [line for line in _nmea_lines(pod, ch, 115200, 0.55) if _nmea_ok(line)]
    stamps = {line.split(",")[1] for line in lines}
    assert len(stamps) >= 4 and all(line[:6] in ("$GPRMC", "$GPGGA") for line in lines), lines

    gps.set(fix=0)
    time.sleep(0.2)
    lines = _nmea_lines(pod, ch, 115200, 0.3)
    assert any(line.startswith("$GPRMC") and ",V," in line for line in lines), lines
    assert gps.status()["bus"].get("overruns", 0) == 0
    gps.stop()
    assert gps.status() == {}


@FREE_LA
def test_uart_session_on_unwired_channels(pod, bench):
    rx, tx = bench.free_la
    with pod.open_uart(rx=rx, tx=tx) as uart:
        uart.write("ping\r\n")
        uart.read(timeout=0.3)
        assert not uart.closed
        assert uart.read_until("never-appears", timeout=0.1) is None
        uart.read()
    assert pod.ping()  # commands work again once the session is closed


def test_can_loopback_responder_and_typed_reads(pod):
    if pod.capabilities.board != "stm32h563":
        pytest.skip("CAN is on the STM32H563 pod")
    with pod.open_can(bitrate=500_000, mode="internal") as can:
        can.write(0x123, [1, 2, 3])
        assert can.expect(0x123, timeout=1.0).data == bytes([1, 2, 3])
        can.add_responder(0x7DF, 0x7E8, [0x41, 0x0C])
        can.write(0x7DF, [0x02, 0x01, 0x0C])
        assert can.expect(0x7E8, timeout=1.0).data == bytes([0x41, 0x0C])
        pod.can_write(0x55, [9])
        time.sleep(0.05)
        result = pod.can_read(max_frames=8)
        assert isinstance(result, CanReadResult) and any(f.id == 0x55 for f in result.frames)


@pytest.mark.parametrize("mode", ["internal", "external"])
@pytest.mark.parametrize("data_bitrate", [2_000_000, 5_000_000])
def test_can_fd_loopback(pod, mode, data_bitrate):
    """CAN FD with bit-rate switching (firmware 3.10.2+). ``internal`` loops inside the FDCAN core,
    ``external`` through the transceiver (CAN+/CAN- must be idle: no other node on the bus)."""
    if not pod.supports("can_fd"):
        pytest.skip("CAN FD needs firmware 3.10.2+ (capability can_fd)")
    with pod.open_can(bitrate=500_000, data_bitrate=data_bitrate, mode=mode, term=True) as can:
        st = can.status()
        assert st["data_bitrate"] == data_bitrate and st["fd"] is True
        for n in (0, 8, 12, 33, 64):            # 33 is padded to 48
            payload = bytes((i * 7 + n) & 0xFF for i in range(n))
            reply = can.write(0x100 + n, payload, ext=n == 33)
            want = {33: 48}.get(n, n)
            assert reply["fd"] is True and reply["brs"] is True and reply["dlc"] == want
            f = can.expect(0x100 + n, timeout=1.0)
            assert f.fd and f.brs and f.data == payload + bytes(want - n)
        can.write(0x50, [1, 2], fd=False)        # classic frame on the FD bus
        f = can.expect(0x50, timeout=1.0)
        assert not f.fd and f.data == b"\x01\x02"
        can.write(0x51, bytes(20), brs=False)    # FD at the nominal rate
        f = can.expect(0x51, timeout=1.0)
        assert f.fd and not f.brs and len(f.data) == 20
        can.add_responder(0x7DF, 0x7E8, bytes(range(64)))
        can.write(0x7DF, [2, 1, 0x0C])
        f = can.expect(0x7E8, timeout=1.0)
        assert f.fd and f.data == bytes(range(64))
        for i in range(12):                      # more than one can_read reply holds
            can.write(0x300 + i, bytes([i]) * 64)
        got = can.collect(0.5, match=lambda fr: 0x300 <= fr.id < 0x30C)
        assert [fr.id for fr in got] == [0x300 + i for i in range(12)]
        st = can.status()
        assert st["tec"] == 0 and st["rec"] == 0 and not st["bus_off"]
        assert st["rx_overflow"] == 0


def test_can_fd_rejects_inexact_data_rate(pod):
    if not pod.supports("can_fd"):
        pytest.skip("CAN FD needs firmware 3.10.2+ (capability can_fd)")
    with pytest.raises(BenchPodError, match="data_bitrate"):
        pod.can_config(bitrate=500_000, data_bitrate=3_000_000, mode="internal")
    pod.can_disable()


@ANALOG
def test_adc_low_range_reads_the_cal1_loopback(pod):
    """The ÷2 ADC low range (analog module v3r4, firmware 3.9.5+) through the cal1 loopback.

    Nothing wired. Skips on a board without the low range, and checks there that low is refused.
    """
    if not pod.capabilities.adc_low_range:
        if pod.adc_range().supported is False:
            with pytest.raises(BenchPodError):
                pod.adc_range("low")
        pytest.skip("this board has no ADC low range (analog module v3r4+)")
    try:
        st = pod.adc_range("low")
        assert st.range == "low" and 5.3 < st.fullscale < 5.6, st
        assert pod.adc_range_test().passed
        for volts in (1.0, 3.5):
            pod.dac_output("5v", volts=volts)
            time.sleep(0.1)
            low = pod.adc_read("cal1", range="low")
            normal = pod.adc_read("cal1", range="normal")
            assert low.range == "low" and not low.overrange, low
            assert abs(low.voltage - volts) < 0.05 and abs(low.voltage - normal.voltage) < 0.05, (volts, low, normal)
        pod.dac_output("off")
        assert pod.analog_path("off").range == "normal"
    finally:
        pod.dac_output("off")
        pod.adc_range("normal")
