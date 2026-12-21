"""End-to-end: the MCP server's tools against a real BenchPod (in-process, through FastMCP).

    pytest packages/embeddedci-mcp/tests/test_e2e_mcp.py --benchpod-connection=<pod host> \
        [--benchpod-firmware=<scenario-sensors.elf>]

Skips without a connection. The DUT part expects the examples/scenario-sensors-stm32 app with its
UART on BENCHPOD_E2E_UART_RX/TX (default LA3/LA4) and SWD on LA11/LA12. On the digital-only board
the analog tests skip and test_digital_board_refuses_the_analog_tools runs instead;
BENCHPOD_EXPECT_BOARD=analog|digital fails the run on the other board.

The channels the tests drive come from the SDK e2e suite's bench profile
(packages/embeddedci/tests/e2e/e2e_bench.py, loaded from that file): BENCHPOD_E2E_TOP_LA and
BENCHPOD_E2E_UART_SENSOR_TX / BENCHPOD_E2E_FREE_LA. Set to ``none`` on a bench that wires every LA
channel to the DUT, the tests that need them skip (that README's "Bench profiles").
"""

from __future__ import annotations

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from conftest import call

pytestmark = pytest.mark.hardware

#: The SDK e2e suite's bench profile, the one place that parses the BENCHPOD_E2E_* channels.
BENCH_PROFILE = Path(__file__).resolve().parents[2] / "embeddedci" / "tests" / "e2e" / "e2e_bench.py"


def _load_bench_profile():
    if "e2e_bench" in sys.modules:
        return sys.modules["e2e_bench"]
    spec = importlib.util.spec_from_file_location("e2e_bench", BENCH_PROFILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["e2e_bench"] = module      # its dataclass needs to find its own module
    spec.loader.exec_module(module)
    return module


e2e_bench = _load_bench_profile()
BENCH = e2e_bench.bench_from_env(os.environ)


def bench_needs(*names: str, bench=None) -> pytest.MarkDecorator:
    """Skip, at collection and naming the variable to set, when the bench has none of ``names``."""
    reason = e2e_bench.missing_reason(BENCH if bench is None else bench, names)
    return pytest.mark.skipif(reason is not None, reason=reason or "")

LA_VOLTAGE = 3.3  # the bench board's I/O voltage — change to 1.8 for a 1V8 board


def _pin(name: str, default: int) -> int:
    return int(os.environ.get(f"BENCHPOD_E2E_{name}", default))


@pytest.fixture
def connected(benchpod_connection):
    status = call("connect", connection=benchpod_connection, la_voltage=LA_VOLTAGE)
    assert status["connected"] and status["la_voltage"] == LA_VOLTAGE, status
    board = "digital" if status["capabilities"].get("analog") is False else "analog"
    want = os.environ.get("BENCHPOD_EXPECT_BOARD", "").strip().lower()
    if want and want != board:
        pytest.fail(f"the pod reports the {board} board, the bench expects {want} (BENCHPOD_EXPECT_BOARD)")
    yield status
    cleanup = [("dac_stop", {}), ("can_close", {}), ("sensor_stop", {}), ("disconnect", {})]
    if board == "analog":
        cleanup.insert(1, ("analog_path", {"path": "off"}))
    for tool, args in cleanup:
        try:
            call(tool, **args)
        except ToolError:
            pass


def _require_analog(connected) -> None:
    if connected["capabilities"].get("analog") is False:
        pytest.skip("digital-only board: no analog front end (DAC, ADC, 4-20 mA)")


def test_status_and_typed_state(connected):
    assert connected["capabilities"]["board"]
    # A bench pod on a computer's USB port is told about its 500 mA port; nothing else may warn.
    assert [w for w in connected["warnings"] if "default USB power" not in w] == []
    assert "supplies" in call("power_status")
    channels = call("pull_status")["channels"]
    if connected["firmware"].get("board_rev") in ("v4", "v4r1"):
        assert [c["supported"] for c in channels] == [["up", "down"]] * 14
        for c in channels:
            assert c["direction"] in (c["supported"] if c["enabled"] else [None])
        return
    assert [c["direction"] for c in channels] == ["up"] * 6 + ["down"] * 2 + [None] * 6
    assert [c["supported"] for c in channels] == [["up"]] * 6 + [["down"]] * 2 + [[]] * 6


def test_analog_round_trip(connected):
    _require_analog(connected)
    out = call("dac_output", path="5v", volts=2.5)
    assert out["path"] == "5v" and abs(out["voltage"] - 2.5) < 0.05
    reading = call("adc_read", source="cal1")
    assert abs(reading["voltage"] - 2.5) < 0.1, reading


def test_current_loop_terminals(connected):
    """The 4-20 mA tools with nothing wired: a held current and a waveform in amps reach the DAC
    (read back on the 5 V loopback), and the open input is captured in amps with the logic
    channels. Loop current itself needs the bench fixture."""
    _require_analog(connected)
    if not connected["capabilities"].get("current_out"):
        pytest.skip("this pod's firmware has no current_out command")
    if os.environ.get("BENCHPOD_E2E_J8_WIRED") == "1":
        pytest.skip("BENCHPOD_E2E_J8_WIRED=1: something is connected to J8")
    try:
        rng = call("current_out")
        assert rng["current"] is None and 0.0039 < rng["min_current"] < 0.0042 < 0.0199 < rng["max_current"]
        held = call("current_out", current=0.012)
        assert abs(held["current"] - 0.012) < 2e-6
        # The quad DAC (analog v3r2, or any board with an analog module: firmware dac_quad_for_board)
        # drives the 4-20 mA output from its own channel, which the 5 V loopback does not see.
        fw = connected["firmware"]
        module = fw.get("module") if isinstance(fw.get("module"), dict) else {}
        if fw.get("board_rev") == "v3r2" or (module.get("present") and module.get("analog")):
            pytest.skip("quad DAC: the 5 V loopback does not see the 4-20 mA output; needs the J9 fixture")
        want = (0.012 - rng["min_current"]) / (rng["max_current"] - rng["min_current"]) * 65535 / 65536 * 4.99
        time.sleep(0.1)
        assert abs(call("adc_read", source="cal1")["voltage"] - want) < 0.1

        gen = call("generate", waveform="square", freq_hz=200, amplitude=0.003, offset=0.009,
                   dac_path="current_out")
        assert gen["dac_path"] == "current_out"
        call("analog_path", path="cal1")
        time.sleep(0.3)
        wave = call("capture_adc", samples=2000, sample_rate_hz=20_000, points=50)
        assert wave["peak_to_peak"] > 1.2, wave          # 6 to 12 mA is about 1.9 V on the loopback
        call("dac_stop")
        call("current_out", current=0.004)               # dac_stop alone leaves the loop where it was
        time.sleep(0.1)
        assert call("adc_read", source="cal1")["voltage"] < 0.1

        both = call("capture_correlated", adc_samples=1024, adc_sample_rate_hz=400_000,
                    la_samples=1024, source="current_in")
        assert both["adc"]["unit"] == "A" and abs(both["adc"]["mean"]) < 100e-6, both["adc"]
        assert len(both["la"]["channels"]) == 14
    finally:
        call("current_out", current=0.004)


def test_generate_capture_summary_and_replay(connected):
    _require_analog(connected)
    pytest.importorskip("numpy")
    call("analog_path", path="cal1")
    call("generate", waveform="sine", freq_hz=200, amplitude=0.8, offset=1.5, route=False)
    time.sleep(0.3)
    summary = call("capture_adc", samples=2000, sample_rate_hz=20_000, points=50)
    assert abs(summary["dominant_frequency_hz"] - 200) < 10 and len(summary["envelope_min"]) == 50
    call("dac_stop")
    replay = call("replay", from_last_capture=True, dac_path="5v", route=False)
    assert replay["samples"] == 2000 and not replay["deep"]


def test_digital_board_refuses_the_analog_tools(connected):
    if connected["capabilities"].get("analog") is not False:
        pytest.skip("analog board: the digital-only checks do not apply")
    assert not connected["capabilities"].get("scope")
    for tool, args in (("dac_output", {"path": "5v", "volts": 1.0}), ("adc_read", {"source": "cal1"}),
                       ("current_out", {"current": 0.012}), ("capture_adc", {"samples": 1024})):
        with pytest.raises(ToolError, match=r"UnsupportedFeatureError: .*(?:BP0046|digital-only board)"):
            call(tool, **args)
    call("dac_stop")  # the cleanup every agent runs still works
    assert "supplies" in call("power_status")


def test_logic_capture_and_decode(connected):
    la = call("capture_la", samples=8192, sample_rate_hz=1_000_000)
    assert la["samples"] == 8192 and len(la["channels"]) == 14
    assert call("decode_la", protocol="uart", rx=5, baud=115200)["protocol"] == "uart"


@bench_needs("top_la")
def test_top_la_channels(connected):
    """LA13/LA14 (firmware 3.1+) through the MCP tools: pin table, GPIO, capture summary."""
    if len(call("la_pins")["pins"]) < 14:
        pytest.skip("the pod firmware has 12 LA channels; LA13/LA14 need 3.1+")
    hi, lo = BENCH.top_la
    try:
        call("gpio_mode", la=[hi, lo], mode="output", level=0)
        call("gpio_write", la=[hi], level=1)
        levels = {lv["la"]: lv["level"] for lv in call("gpio_read", la=[hi, lo])["levels"]}
        assert levels == {hi: 1, lo: 0}
        la = call("capture_la", samples=4096, sample_rate_hz=1_000_000)
        by_la = {ch["la"]: ch for ch in la["channels"]}
        assert by_la[hi]["high_fraction"] == 1.0 and by_la[lo]["high_fraction"] == 0.0
    finally:
        call("gpio_release", la=[hi, lo])


def _require_sensors(connected) -> None:
    if not connected["capabilities"].get("sensors"):
        pytest.skip("firmware without sensor emulation (no 'sensors' capability)")


def test_sensor_and_can(connected):
    if connected["capabilities"].get("sensors"):
        call("sensor_start", definition="bmp280", pins={"sda": _pin("I2C_SDA", 2), "scl": _pin("I2C_SCL", 1)})
        assert call("sensor_regs", instance="bmp280", start=0xD0, length=1)["bytes"] == [0x58]
        call("sensor_stop")
    if connected["capabilities"]["board"] == "stm32h563":
        call("can_open", mode="internal")
        call("can_write", can_id=0x321, data=[7, 8])
        frames = call("can_read", can_id=0x321, timeout_s=1.0)
        assert frames["matched"] and frames["frames"][0]["data"] == [7, 8]
        call("can_close")


def test_library_and_inline_sensors(connected):
    """Library sensors and a definition written inline (as an agent would)."""
    _require_sensors(connected)
    pins = {"sda": _pin("I2C_SDA", 2), "scl": _pin("I2C_SCL", 1)}
    try:
        started = call("sensor_start", definition="mpu6050", pins=pins, values={"accel_x_g": 0.5})
        assert started["started"]["image"] == "emulation"
        assert call("sensor_regs", instance="mpu6050", start=0x75, length=1)["bytes"] == [0x68]
        call("sensor_set", instance="mpu6050", values={"gyro_z_dps": 90})
        inst = {i["instance"]: i for i in call("sensor_status")["reply"]["instances"]}
        assert inst["mpu6050"]["values"]["gyro_z_dps"] == 90
        assert inst["mpu6050"]["values"]["accel_x_g"] == 0.5
        call("sensor_stop", instance="mpu6050")

        inline = ("format: 1\nkind: i2c\nname: probe\nparams:\n  - { key: level, min: 0, max: 255, default: 7 }\n"
                  "i2c: { address: 0x50 }\nregisters:\n  - { at: 0x00, u8: level }\n")
        assert call("sensor_validate", definition=inline)["checked"] == "pod"
        call("sensor_start", definition=inline, pins=pins)
        assert call("sensor_regs", instance="probe", start=0, length=1)["bytes"] == [7]
        call("sensor_set", instance="probe", values={"level": 42})
        assert call("sensor_regs", instance="probe", start=0, length=1)["bytes"] == [42]
        call("sensor_stop", instance="probe")
    finally:
        call("sensor_stop")


@bench_needs("uart_sensor_tx")
def test_gps_sensor(connected):
    """The NMEA GPS on a free channel or a DUT UART RX line (BENCHPOD_E2E_UART_SENSOR_TX): the pod
    only transmits, and a DUT RX pin is an input."""
    _require_sensors(connected)
    try:
        call("sensor_start", definition="gps_nmea", instance="gps", pins={"tx": BENCH.uart_sensor_tx},
             values={"lat_deg": 40.7128, "lon_deg": -74.006, "fix": 1})
        call("sensor_set", instance="gps", values={"speed_kmh": 50, "course_deg": 180})
        time.sleep(1.2)
        inst = {i["instance"]: i for i in call("sensor_status")["reply"]["instances"]}
        assert inst["gps"]["bus"]["messages"] >= 1, inst["gps"]
    finally:
        call("sensor_stop")


def test_firmware_refusals_are_tool_errors(connected):
    if connected["firmware"].get("nrst_pin"):
        pytest.skip("rev3 pod: the reset pin exists")
    with pytest.raises(ToolError, match="FirmwareError"):
        call("reset_target")
    with pytest.raises(ToolError, match="FirmwareError"):
        call("set_la_voltage", la_voltage=1.8)


def test_rev3_tools(connected):
    """The reset pin, the 1.8 V bank and USB-C CC through the tools an agent would call."""
    expected = os.environ.get("BENCHPOD_E2E_BOARD_REV", "")
    if expected:
        # Match the SDK bench fixture. A family such as v3 includes v3r2,
        # while an explicit revision such as v3r2 still requires an exact match.
        actual = str(connected["firmware"].get("board_rev", ""))
        family = len(expected) == 2 and actual.startswith(expected + "r") and actual[3:].isdigit()
        assert actual == expected or family, connected["firmware"]
    if not connected["firmware"].get("nrst_pin"):
        pytest.skip("not a rev3 pod")
    caps = connected["capabilities"]
    assert caps["board_rev"] in ("v3", "v3r2", "v3r4", "v4", "v4r1") and caps["nrst_pin"] and caps["usb_cc"], caps
    try:
        r = call("set_la_voltage", la_voltage=1.8)
        assert (r["voltage"], r["readback"]) == (1.8, 1.8), r
        # VREF OUT only on BenchPod v4, where it follows the bank to 1.8 V
        assert (r.get("vref_out") is None) == (not caps.get("vref_out")), r
    finally:
        assert call("set_la_voltage", la_voltage=3.3)["readback"] == 3.3
    try:
        assert call("reset_target", action="hold")["asserted"] is True
        assert call("reset_target", action="status")["asserted"] is True
    finally:
        assert call("reset_target", action="release")["asserted"] is False
    assert call("reset_target", action="pulse", pulse_s=0.05)["asserted"] is False
    with pytest.raises(ToolError):
        call("reset_target", pulse_s=5)                   # longer than the pod can hold
    cc = call("command", request={"cmd": "usb_cc"})["reply"]   # the raw firmware reply
    assert cc["supported"] is True and cc["orientation"] in ("none", "cc1", "cc2"), cc


def test_tools_switch_the_gateware_image(connected):
    if not (connected["capabilities"]["dac_control_loop"] or connected["capabilities"]["dac_deep_replay"]):
        pytest.skip("the pod has a single gateware image")
    try:
        call("fpga_image", image="deep_replay")
        armed = call("control_loop", curve=[0, 30000], source="fixed", input_code=0)
        assert armed["switched_image"] == "loop"
        call("dac_stop")
        with pytest.raises(ToolError, match="switch_image"):
            call("replay", volts=[1.0] * 4096, switch_image=False)
        res = call("replay", volts=[1.0] * 4096, route=False)
        assert res["deep"] is True and res["switched_image"] == "deep_replay"
    finally:
        call("dac_stop")
        call("fpga_image", image="loop")


def test_dut_flash_boot_and_console(connected, pytestconfig):
    firmware = pytestconfig.getoption("benchpod_firmware")
    if not firmware:
        pytest.skip("pass --benchpod-firmware to run the DUT part")
    rx, tx = _pin("UART_RX", 3), _pin("UART_TX", 4)
    flash = call("flash", swclk=_pin("SWCLK", 11), swdio=_pin("SWDIO", 12),
                 target="target/stm32f4x.cfg", file=os.path.abspath(firmware), target_power=1)
    assert flash["ok"], flash
    try:
        boot = call("power_cycle_and_capture", rx=rx, tx=tx, delay_s=0.5, duration_s=25, until_regex="APP_OK")
        assert boot["matched"], boot["text"][-1000:]
        call("power_off")
        call("uart_open", rx=rx, tx=tx)
        call("power_on")
        assert call("uart_read", until_regex="APP_OK", timeout_s=25)["matched"]
        call("uart_read", until_regex="> ", timeout_s=5)
        call("uart_write", text="help", line_ending="none")
        call("uart_write", text="\r", line_ending="none")
        assert call("uart_read", until_regex="commands:", timeout_s=5)["matched"]
        call("uart_close")
    finally:
        call("power_off")
