"""Tier "rev3": the hardware only a rev3 (v3) pod has — the board strap, the 1.8 V LA bank, the
dedicated target-reset pin and USB-C CC monitoring.

    BENCHPOD_E2E_BOARD_REV=v3 pytest packages/embeddedci/tests/e2e/test_e2e_rev3.py \
        --benchpod-connection=<pod host>

Set BENCHPOD_E2E_BOARD_REV=v3 on a v3 bench: without it a board whose strap is misread as v2 skips
this file and passes the v2 refusal checks in test_e2e_pod.py. Everything here skips on a v2 pod.

The reset pin (J1 pin 22) is open-drain with a 10 k pull-up to the LA bank rail on the pod. Digital
v4.1 (board_rev v4r1) has no pull-up on it, so there the tests engage the LA channel's own. To see
it electrically, jumper it to an LA channel nothing else uses and set BENCHPOD_E2E_NRST_LA to that
channel; without the jumper only the firmware's view of the pin is checked. The DUT-side reset
tests are in test_e2e_dut.py (BENCHPOD_E2E_NRESET=1).
"""

from __future__ import annotations

import os
import time

import pytest

from embeddedci.benchpod import FirmwareError, ResetState, UsbCcStatus

from e2e_bench import FREE_LA, FREE_PULL_LA, FREE_PULLDOWN_LA
from e2e_helpers import events_during

pytestmark = pytest.mark.hardware


@pytest.fixture
def v3(pod, rev3):
    if not rev3:
        pytest.skip("rev3 hardware (this pod reports no reset pin)")
    yield pod
    try:
        pod.set_reset(False)
    except Exception:
        pass
    pod.set_la_voltage(3.3)


@pytest.fixture
def nrst_la(v3, bench):
    """The LA channel jumpered to the reset pin, with nothing driving or biasing it."""
    if bench.nrst_la is None:
        pytest.skip("jumper J1 pin 22 (reset) to a free LA channel and set BENCHPOD_E2E_NRST_LA")
    ch = bench.nrst_la
    if v3.capabilities.la_pins:
        v3.release_gpio(ch)
    if v3.status()["board_rev"] == "v4r1":
        # Digital v4.1 leaves the pull-up to the DUT: the LA channel's stands in for it.
        v3.set_la_voltage(3.3)
        before = v3.pull_state(ch).state
        v3.set_pull(ch, "up")
        yield ch
        v3.set_pull(ch, before)
        return
    before = v3.pull_state(ch).state if ch <= 8 else "off"
    if before != "off":
        v3.set_pull(ch, "off")          # the pod's own 10 k pull-up must be what sets the level
    yield ch
    if before != "off":
        v3.set_pull(ch, before)


def _level(pod, ch: int) -> int:
    """The steady level of an LA channel, from a short capture (works on any gateware)."""
    bits = pod.capture_la(2048, sample_rate_hz=1_000_000).channel(ch)
    assert len(set(bits)) == 1, f"LA{ch} toggled during a 2 ms capture of a static line"
    return bits[0]


# -- identity ----------------------------------------------------------------------------

def test_board_strap_reads_as_rev3_or_later(v3):
    status = v3.status()
    # R164 over R163 10 k from +3V3: 1 k ~3.0 V (v3), 2.2 k ~2.7 V (v3r2). Near a bucket edge means
    # a wrong part or a bad joint.
    bands = {"v3": (2900, 3250), "v3r2": (2550, 2849)}
    diag = v3.diag()
    strap = diag["board_rev_mv"]
    second_bands = {"v4": (400, 600), "v4r1": (200, 270)}
    if status["board_rev"] in second_bands:
        # PA3 and PF12 are dividers. Use the firmware's per-mille bands.
        vdda = diag["vdda_mv"]
        assert vdda > 0
        assert 950 <= (strap * 1000 + vdda // 2) // vdda <= 995, (strap, vdda)
        second = diag["board_rev2_mv"]
        low, high = second_bands[status["board_rev"]]
        assert low <= (second * 1000 + vdda // 2) // vdda <= high, (second, vdda, status["board_rev"])
    else:
        assert status["board_rev"] in bands, status
        low, high = bands[status["board_rev"]]
        assert low <= strap <= high, (strap, status)
    caps = v3.refresh_capabilities()
    assert caps.board_rev == status["board_rev"] and caps.nrst_pin and caps.usb_cc, caps


def test_firmware_and_gateware_are_current(v3):
    """Every rev3 pod runs firmware newer than all of these, so a missing one means the iCE40 kept
    older gateware (flash-self writes only the STM32) and the tests that need it would just skip."""
    caps = v3.refresh_capabilities()
    # both gateware images are v35+, so these hold whichever one is running
    missing = [name for name in ("la_pins", "power_profile", "gpio_read", "capture_trigger")
               if not getattr(caps, name)]
    assert not missing, (f"missing {missing}: reflash the gateware (USB console: flash-ice40) and "
                         f"check the running image")
    # firmware that embeds a known gateware version updates the iCE40 at boot when they differ
    status = v3.status()
    if "gateware" in status and "gateware_embedded" in status and status["gateware_embedded"]:
        assert status["gateware"] == status["gateware_embedded"], (
            f"gateware v{status['gateware']} but the firmware embeds v{status['gateware_embedded']}: "
            f"the boot-time update did not run or failed (see the USB console boot log)")


# -- 1.8 V LA bank -------------------------------------------------------------------------

def test_bank_voltage_reads_back_from_the_mux(v3):
    """The TPS2116 status pin says which rail really feeds the bank, not what we asked for."""
    for volts in (1.8, 3.3, 1.8, 3.3):
        state = v3.set_la_voltage(volts)
        assert state.voltage == volts and state.readback == volts, state
        assert v3.get_la_voltage().readback == volts


@FREE_PULL_LA
def test_pulls_at_1v8(v3, bench):
    """v3 pull-ups go to the bank rail. Firmware with la_pull_1v8 keeps an engaged pull across the
    switch to 1.8 V, engages one at 1.8 V and the line reads high there; older firmware releases
    it on the switch and refuses it at 1.8 V."""
    ch = bench.free_pull_la
    v3.set_la_voltage(3.3)
    before = v3.pull_state(ch).state
    try:
        v3.enable_pullup(ch)
        v3.set_la_voltage(1.8)
        if v3.supports("la_pull_1v8"):
            assert ch in v3.enabled_pulls(), v3.enabled_pulls()
            v3.disable_pullup(ch)
            v3.enable_pullup(ch)
            assert v3.pull_state(ch).state == "up"
            if v3.capabilities.la_pins:
                assert v3.read_gpio(ch) == 1     # held high at the 1.8 V bank, nothing driving it
        else:
            assert not [la for la in v3.enabled_pulls() if la <= 6], v3.enabled_pulls()
            with pytest.raises(FirmwareError, match="1.8"):
                v3.enable_pullup(ch)
    finally:
        v3.set_la_voltage(3.3)
        v3.set_pull(ch, before)


@FREE_PULLDOWN_LA
def test_pull_down_at_1v8(v3, bench):
    """LA7/LA8 pull to ground on every board: firmware with la_pull_1v8 engages them at 1.8 V."""
    if not v3.supports("la_pull_1v8"):
        pytest.skip("the pod firmware has no pulls at 1.8 V (feature la_pull_1v8)")
    ch = bench.free_pulldown_la
    before = v3.pull_state(ch).state
    try:
        v3.set_la_voltage(1.8)
        v3.set_pull(ch, "down")
        assert v3.pull_state(ch).state == "down"
        if v3.capabilities.la_pins:
            assert v3.read_gpio(ch) == 0
    finally:
        v3.set_pull(ch, "off")
        v3.set_la_voltage(3.3)
        v3.set_pull(ch, before)


@FREE_LA
def test_gpio_and_capture_work_on_the_1v8_bank(v3, bench):
    if not v3.capabilities.la_pins:
        pytest.skip("the pod firmware has no LA pin modes (capability la_pins)")
    ch = bench.free_la[0]
    v3.set_la_voltage(1.8)
    try:
        pin = v3.gpio(ch, "output", level=1)
        assert _level(v3, ch) == 1
        pin.low()
        assert _level(v3, ch) == 0
    finally:
        v3.release_gpio(ch)


# -- target-reset pin -----------------------------------------------------------------------

def test_reset_pin_state_follows_hold_and_release(v3):
    assert isinstance(v3.set_reset(True), ResetState)
    assert v3.reset_state().asserted
    assert not v3.set_reset(False).asserted
    assert not v3.reset_state().asserted


def test_reset_pulse_is_held_pod_side(v3):
    start = time.monotonic()
    state = v3.reset_target(pulse=0.2)
    assert time.monotonic() - start >= 0.19, "the reply came before the pulse ended"
    assert not state.asserted


def test_reset_pulse_longer_than_the_firmware_allows_is_refused(v3):
    with pytest.raises(ValueError):
        v3.reset_target(pulse=2.0)


@pytest.mark.parametrize("bank", [3.3, 1.8])
def test_reset_pin_is_open_drain_to_the_bank_rail(nrst_la, v3, bank):
    v3.set_la_voltage(bank)
    assert _level(v3, nrst_la) == 1, "released, the pull-up must hold the reset line high"
    v3.set_reset(True)
    try:
        assert _level(v3, nrst_la) == 0, "asserted, the reset line must be low"
    finally:
        v3.set_reset(False)
    assert _level(v3, nrst_la) == 1


def test_reset_pulse_width_on_the_wire(nrst_la, v3):
    width = 0.02
    la, _ = events_during(lambda: v3.capture_la(2_000_000, sample_rate_hz=1_000_000),
                          lambda k: v3.reset_target(pulse=width), count=3, interval=0.2)
    pulses = la.pulse_widths(nrst_la, level=0)
    assert len(pulses) == 3, f"expected 3 reset pulses on LA{nrst_la}, saw {len(pulses)}"
    assert all(p == pytest.approx(width, abs=0.003) for p in pulses), pulses


# -- USB-C CC -------------------------------------------------------------------------------

def test_usb_cc_report_is_self_consistent(v3):
    cc = v3.usb_cc()
    assert isinstance(cc, UsbCcStatus) and cc.raw.get("supported") is True, cc
    live = max(cc.cc1_voltage, cc.cc2_voltage)
    if live < 0.2:
        assert cc.orientation == "none" and cc.advertised == "none", cc
        return
    assert cc.orientation == ("cc1" if cc.cc1_voltage >= cc.cc2_voltage else "cc2"), cc
    expected = "default" if live < 0.66 else "1.5A" if live < 1.23 else "3.0A"
    assert cc.advertised == expected, cc
    # Two separate channels were read (a mix-up that sampled one channel twice would make them
    # equal). With a compliant cable the other line sits near 0 V (our own Rd) or at a cable's
    # Ra; some docks and cables put Rp on both lines (pod .220's bench reads 0.30 V / 0.41 V),
    # which is the setup, not the firmware: the report must still pick the higher line, above.
    other = min(cc.cc1_voltage, cc.cc2_voltage)
    assert live - other > 0.03, cc
    if other >= 0.2:
        print(f"note: this cable/host drives both CC lines ({cc.cc1_voltage} V / {cc.cc2_voltage} V)")


def test_usb_cc_sees_the_attached_cable(v3):
    """Run with the pod's USB-C port plugged into a host or charger (BENCHPOD_E2E_USB_CC=1)."""
    if os.environ.get("BENCHPOD_E2E_USB_CC") != "1":
        pytest.skip("plug the pod's USB-C port into a host or charger and set BENCHPOD_E2E_USB_CC=1")
    cc = v3.usb_cc()
    assert cc.orientation in ("cc1", "cc2") and cc.advertised_current >= 0.5, cc
