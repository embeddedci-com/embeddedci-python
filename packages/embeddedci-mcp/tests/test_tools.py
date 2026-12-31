"""Exercise every MCP tool through FastMCP, without hardware (fake transport injected)."""

from __future__ import annotations

import inspect

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from embeddedci.benchpod import BenchPod, PowerStatus
from embeddedci.benchpod.flash import FlashResult

from embeddedci_mcp.guide import GUIDE, INSTRUCTIONS
from embeddedci_mcp.server import mcp
from embeddedci_mcp.session import SESSION

from conftest import call

EXPECTED_TOOLS = {
    "connect", "disconnect", "status", "set_la_voltage",
    "wiring", "set_wiring", "save_wiring", "load_wiring", "set_default_wiring", "delete_wiring",
    "power_on", "power_off", "power_status", "reset_target",
    "measure_power", "power_profile_start", "power_profile_stop",
    "la_pins", "gpio_mode", "gpio_write", "gpio_read", "gpio_wait", "gpio_pulse", "gpio_release",
    "expansion",
    "flash", "detect", "usb_host", "usb_flash", "usb_check", "usb_hid", "spi_flash_info", "spi_flash_program", "spi_flash_read", "spi_transfer",
    "i2c_open", "i2c_transfer", "i2c_scan", "i2c_close", "la_dir",
    "capture_uart", "power_cycle_and_capture", "uart_open", "uart_write", "uart_read", "uart_close",
    "sensor_library", "sensor_show", "sensor_format", "sensor_validate", "sensor_start",
    "sensor_set", "sensor_stimulus_load", "sensor_stimulus_start", "sensor_stimulus_stop",
    "sensor_fault", "sensor_fault_clear", "sensor_stop", "sensor_status", "sensor_regs",
    "sensor_capture",
    "set_pull", "pull_status", "usb_network", "log_level", "lan_tls", "pair", "reboot", "sig_lock", "loader_update",
    "analog_path", "dac_output", "current_out", "adc_read", "adc_range", "calibration", "calibrate", "calibrate_dac", "calibrate_adc_gain",
    "capture_adc", "capture_la", "capture_correlated", "decode_la", "la_timing",
    "generate", "dac_stop", "replay", "list_waveforms",
    "save_capture_as_recording",
    "control_loop", "loop_input", "loop_probe", "fpga_image",
    "can_open", "can_write", "can_read", "can_respond", "can_status", "can_close",
    "la_step", "command", "run_sequence", "check_sequence", "run_timeline",
    "cloud_list_devices",
    "cloud_runs_list",
    "cloud_run_get",
    "cloud_run_compare",
    "cloud_run_trace",
    "rf_nbiot_iq", "rf_iq_power", "rf_status", "rf_wifi_scan", "rf_ble_scan", "rf_ble_discover", "rf_ble_echo",
    "vision_cloud_boards", "vision_connect", "vision_disconnect", "vision_status", "vision_look", "vision_ocr", "vision_find",
    "vision_wait_for", "vision_compare", "vision_screen_health", "vision_calibrate", "vision_add_reference",
    "vision_press", "vision_tap",
}

#: Tools that return an image content block (no structured output).
IMAGE_TOOLS = {"vision_look"}


# -- registration + metadata ---------------------------------------------------------

def test_tool_set():
    import anyio

    names = {t.name for t in anyio.run(mcp.list_tools)}
    assert names == EXPECTED_TOOLS


def test_every_tool_is_described_annotated_and_structured():
    import anyio

    for tool in anyio.run(mcp.list_tools):
        assert tool.description and len(tool.description) > 20, tool.name
        assert tool.annotations is not None and tool.annotations.title, tool.name
        if tool.name not in IMAGE_TOOLS:
            assert tool.outputSchema is not None, tool.name
        if not tool.annotations.readOnlyHint:
            assert tool.annotations.destructiveHint is not None, tool.name


def test_instructions_carry_the_session_start():
    assert mcp.instructions == INSTRUCTIONS
    for needle in ("connect", "set_la_voltage", "LA7/LA8", "flash runs OpenOCD",
                   "Call `wiring` first", "gpio_release", "PinConflictError", "trigger_la",
                   "measure_power"):
        assert needle in INSTRUCTIONS + GUIDE
    assert len(INSTRUCTIONS) < 2000, "clients cut the instructions at about 2 KB: keep the long text in the guide"


def test_enums_reach_the_schema():
    import anyio

    tools = {t.name: t for t in anyio.run(mcp.list_tools)}
    assert tools["analog_path"].inputSchema["properties"]["path"]["enum"][0] == "off"
    # optional since digital v4 (omitted = read); 5.0 is the v4 5 V mode
    assert tools["set_la_voltage"].inputSchema["properties"]["la_voltage"]["anyOf"][0]["enum"] == [1.8, 3.3, 5.0]


# -- errors + connection ---------------------------------------------------------------

def test_tool_before_connect_is_a_tool_error():
    with pytest.raises(ToolError, match="NotConnectedError"):
        call("power_on")


def test_status_when_not_connected_explains_how():
    result = call("status")
    assert result["connected"] is False and "connect" in result["warnings"][0]


def test_connect_reports_status_and_la_voltage(fake_open, fake_transport):
    result = call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert result["connected"] is True and result["kind"] == "tcp"
    assert result["la_voltage"] == 3.3 and result["warnings"] == []
    assert result["capabilities"]["board"] == "stm32h563"
    assert fake_open["la_voltage"] == 3.3 and fake_open["lease_wait"] == 30.0


def test_status_reports_target_power(fake_open, fake_transport):
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    fake_transport.power[1] = True
    tp = call("status")["target_power"]
    assert tp["5v"] == {"enabled": True, "fault": False}
    assert tp["external"]["enabled"] is False
    fake_transport.power[1] = False
    assert call("status")["target_power"]["5v"]["enabled"] is False


def test_status_leaves_target_power_out_when_the_pod_cannot_say(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod.errors import firmware_error
    call("connect", connection="192.168.1.50", la_voltage=3.3)

    def fail(req):
        raise firmware_error("nope", cmd="target_status", code="BP0001")
    monkeypatch.setattr(fake_transport, "_cmd_target_status", fail)
    result = call("status")
    assert result["connected"] is True and result["target_power"] is None


def test_status_warns_about_safe_mode_and_crashes(fake_open, fake_transport, monkeypatch):
    base = fake_transport.status
    extra = {"safe_mode": True, "last_crash": "UsageFault pc=0x1 task=hw",
             "safe_reason": '2 failed boots in a row, the last in "ice40/psram"; iCE40/PSRAM off'}
    monkeypatch.setattr(fake_transport, "status", lambda: {**base(), **extra})
    result = call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert len(result["warnings"]) == 1
    assert "safe mode" in result["warnings"][0] and "iCE40/PSRAM off" in result["warnings"][0]
    assert "unplug and replug" in result["warnings"][0]

    extra.update(safe_mode=False, safe_reason="")
    result = call("status")
    assert result["warnings"] == [
        "the pod crashed and restarted itself (UsageFault pc=0x1 task=hw). If it misbehaves, "
        "unplug and replug it"]

    extra.update(last_crash="none")
    assert call("status")["warnings"] == []


def test_status_too_large_for_the_cloud_keeps_the_connection(fake_open, fake_transport, monkeypatch):
    # A status that does not fit the cloud channel (BP0054): connect still works.
    from embeddedci.benchpod.errors import firmware_error

    def too_large():
        raise firmware_error("", cmd="status", code="BP0054", values={"bytes": 1838, "limit": 1791})
    monkeypatch.setattr(fake_transport, "status", too_large)
    result = call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert result["connected"] is True and result["firmware"] == {}
    assert any("too large for the cloud channel" in w for w in result["warnings"])


def test_short_form_status_gets_lan_tls_from_its_command(fake_open, fake_transport, monkeypatch):
    # Firmware 3.10.5's cloud status is the short form: lan_tls is its own command there.
    base = fake_transport.status
    monkeypatch.setattr(fake_transport, "status", lambda: {**base(), "short_form": True})
    fake_transport._cmd_lan_tls = lambda req: {"port": 8443, "https_only": True, "sessions": 0,
                                               "sha256": "ab" * 32}
    result = call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert result["firmware"]["lan_tls"] == {"port": 8443, "https_only": True, "sha256": "ab" * 32}


def test_connect_without_la_voltage_warns(fake_open):
    result = call("connect", connection="usb")
    assert result["kind"] == "serial" and result["la_voltage"] is None
    assert any("set_la_voltage" in w for w in result["warnings"])


def test_connect_usb_over_the_usb_network_reports_usb_net(fake_open, fake_transport, monkeypatch):
    # 'usb' that resolved to the pod's USB network adapter (firmware 3.9.0+): the SDK hands back a
    # TCP transport whose usb_console names the console it found.
    monkeypatch.setattr(fake_transport, "usb_console", "/dev/cu.usbmodemPOD", raising=False)
    assert call("connect", connection="usb", la_voltage=3.3)["kind"] == "usb_net"
    assert call("status")["kind"] == "usb_net"
    # Without usb_console (the console, or a LAN pod) the kind is the connection string's.
    from embeddedci_mcp.session import transport_kind
    console = type("Console", (), {"transport": object()})()
    assert transport_kind("/dev/ttyACM0", console) == "serial"
    assert transport_kind("usb", console) == "serial"
    assert transport_kind("usb:benchpod-baea06", console) == "serial"
    assert transport_kind("192.168.1.50", console) == "tcp"


def test_connect_usb_over_the_local_usb_link_reports_usb_net(fake_open, fake_transport, monkeypatch):
    # 'usb' that found the pod from this computer's end of its USB link: no console was opened.
    monkeypatch.setattr(fake_transport, "usb_net", True, raising=False)
    assert call("connect", connection="usb", la_voltage=3.3)["kind"] == "usb_net"


def test_connect_usb_name_reports_usb_net(fake_open, fake_transport, monkeypatch):
    # usb:<name> picks one of several pods on USB; it upgrades to the USB network like 'usb'.
    monkeypatch.setattr(fake_transport, "usb_console", "/dev/cu.usbmodemPOD", raising=False)
    assert call("connect", connection="usb:benchpod-baea06", la_voltage=3.3)["kind"] == "usb_net"
    from embeddedci_mcp.session import connection_kind
    assert connection_kind("USB:baea06") == "serial"


def test_connect_usb_falling_back_to_the_lan_reports_tcp_and_warns(fake_open, fake_transport, monkeypatch):
    # 'usb' on firmware 3.9.0+ with USB networking off: the SDK went to the pod's network address.
    monkeypatch.setattr(fake_transport, "usb_lan_fallback",
                        "the pod's USB network is off (Wi-Fi is configured) or down", raising=False)
    assert call("connect", connection="usb", la_voltage=3.3)["kind"] == "tcp"
    warnings = " | ".join(call("status")["warnings"])
    assert "network address" in warnings and "clear-wifi" in warnings


def test_connect_rolls_back_when_the_pod_does_not_answer(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod.errors import TransportError

    def unreachable():
        raise TransportError("could not connect to 10.0.0.9:8080")

    monkeypatch.setattr(fake_transport, "status", unreachable)
    with pytest.raises(ToolError, match="TransportError"):
        call("connect", connection="10.0.0.9")
    assert not SESSION.connected and call("status")["connected"] is False


def test_connect_uses_the_server_default(fake_open):
    SESSION.default_connection = "embeddedci:bench-1"
    SESSION.default_la_voltage = 1.8
    call("connect")
    assert fake_open["connection"] == "embeddedci:bench-1" and fake_open["la_voltage"] == 1.8


def _mdns(monkeypatch, *pods):
    """Make mDNS discovery hear ``pods`` (name, address) instead of browsing the LAN."""
    from embeddedci.benchpod import discovery

    found = [discovery.DiscoveredPod(name=name, hostname=f"{name}.local", addresses=[ip], port=8080,
                                     pod_id="abcdefghijklmnop", tls_port=8443, api=2)
             for name, ip in pods]
    monkeypatch.setattr(discovery, "discover", lambda timeout=discovery.DEFAULT_TIMEOUT: found)


def test_connect_without_any_connection_finds_the_pod_over_mdns(fake_open, monkeypatch):
    _mdns(monkeypatch, ("benchpod-baea06", "192.168.1.220"))
    result = call("connect")
    assert fake_open["connection"] == "192.168.1.220:8443"          # TLS, from the TXT record
    assert result["connected"] is True and result["kind"] == "tcp"
    assert result["connection"] == "192.168.1.220:8443"


@pytest.mark.parametrize("configured", ["env", "server"])
def test_a_configured_connection_skips_mdns(fake_open, monkeypatch, configured):
    from embeddedci.benchpod import discovery

    def no_browse(timeout=None):
        raise AssertionError("mDNS must not run when a connection is configured")

    monkeypatch.setattr(discovery, "discover", no_browse)
    if configured == "env":
        monkeypatch.setenv("BENCHPOD_CONNECTION", "10.0.0.7")
    else:
        SESSION.default_connection = "10.0.0.7"
    call("connect")
    assert fake_open["connection"] == "10.0.0.7"


def test_connect_with_no_pod_on_the_lan_says_what_to_pass(fake_open, monkeypatch):
    _mdns(monkeypatch)
    with pytest.raises(ToolError) as err:
        call("connect")
    msg = str(err.value)
    assert "ConnectionConfigError" in msg and "no BenchPod found" in msg
    for needle in ("host[:port]", "'usb'", "'embeddedci:<device>'", "cloud_list_devices",
                   "BENCHPOD_CONNECTION"):
        assert needle in msg
    assert not SESSION.connected and "connection" not in fake_open


def test_connect_with_several_pods_lists_them(fake_open, monkeypatch):
    _mdns(monkeypatch, ("benchpod-baea06", "192.168.1.220"), ("benchpod-435dca", "192.168.1.221"))
    with pytest.raises(ToolError) as err:
        call("connect")
    msg = str(err.value)
    assert "2 BenchPods found" in msg
    for needle in ("benchpod-baea06", "192.168.1.220:8443", "benchpod-435dca", "192.168.1.221:8443",
                   "host[:port]", "'usb'", "cloud_list_devices"):
        assert needle in msg
    assert not SESSION.connected and "connection" not in fake_open


def test_connect_without_mdns_support_says_what_to_pass(fake_open, monkeypatch):
    from embeddedci.benchpod import discovery

    def missing(timeout=None):
        raise RuntimeError("mDNS discovery needs the 'zeroconf' package")

    monkeypatch.setattr(discovery, "discover", missing)
    with pytest.raises(ToolError, match=r"(?s)ConnectionConfigError.*zeroconf.*host\[:port\]"):
        call("connect")


def test_schema_rejects_bad_arguments(connected):
    with pytest.raises(ToolError):
        call("set_la_voltage", la_voltage=5.0)
    with pytest.raises(ToolError):
        call("power_on", efuse=3)


def test_sdk_value_errors_become_tool_errors(connected):
    with pytest.raises(ToolError, match="invalid argument"):
        call("generate", waveform="sine", freq_hz=10, amplitude=0.00001, dac_path="3v3")


def test_disconnect(connected):
    assert call("disconnect")["connected"] is False
    assert not SESSION.connected
    assert ("close",) in connected.calls


# -- power + flash ---------------------------------------------------------------------

def test_power_tools(connected):
    assert call("power_on", efuse=1, delay_s=0.5) == {"supply": "5v", "efuse": 1, "on": True, "delay": 0.5,
                                                     "profile": None, "la_voltage": 3.3}
    assert call("power_on", supply="5v")["supply"] == "5v"
    assert ("target_power", 1, True, 500) in connected.calls
    status = call("power_status")
    assert status["supplies"]["5v"]["enabled"] is True and status["supplies"]["5v"]["bus_voltage"] == 5.01
    assert status["supplies"]["5v"]["current"] == pytest.approx(0.042)
    assert status["supplies"]["external"]["fault"] is True
    assert set(status["supplies"]) == {"5v", "external"}
    assert status["internal"] == status["supplies"]["5v"] and status["external"]["fault"] is True   # deprecated copies
    assert status["pod"] is None
    call("power_off")
    assert connected.power[1] is False


def test_power_status_pod_draw(connected):
    connected.pod_power = {"ok": True, "bus_mv": 4950, "current_ua": 312000, "total_ua": 354000}
    pod = call("power_status")["pod"]
    assert pod["monitor_ok"] is True and pod["bus_voltage"] == pytest.approx(4.95)
    assert pod["current"] == pytest.approx(0.312)
    assert pod["total_current"] == pytest.approx(0.354)
    assert pod["input_alert"] is None


@pytest.mark.skipif("input_alert" not in getattr(PowerStatus, "__dataclass_fields__", {}),
                    reason="the installed embeddedci has no PowerStatus.input_alert")
def test_power_status_input_alert(connected):
    connected.pod_power = {"ok": True, "bus_mv": 4950, "current_ua": 312000,
                           "input_alert": {"limit_mv": 4500, "active": True, "events": 1,
                                           "before_boot": False, "min_mv": 4380, "last_s_ago": 0}}
    ia = call("power_status")["pod"]["input_alert"]
    assert ia["active"] is True and ia["events"] == 1 and ia["before_boot"] is False
    assert ia["limit_voltage"] == pytest.approx(4.5) and ia["min_voltage"] == pytest.approx(4.38)


def test_reset_target(connected):
    assert call("reset_target")["asserted"] is False
    assert connected.requests[-1] == {"cmd": "nrst", "pulse_ms": 100}
    assert call("reset_target", action="hold")["asserted"] is True
    assert call("reset_target", action="status")["asserted"] is True
    assert call("reset_target", action="release")["asserted"] is False


def test_flash_returns_outcome_not_error(connected, monkeypatch):
    def fake_flash(**kwargs):
        assert kwargs["check"] is False and kwargs["nreset"] is True
        return FlashResult(ok=False, returncode=1, stdout="", stderr="x" * 10_000,
                           target_unreachable=True)

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", swclk=11, swdio=12, nreset=True, target="target/stm32f4x.cfg", file="a.elf")
    assert result["ok"] is False and result["target_unreachable"] is True
    assert len(result["stderr_tail"]) <= 4000


def test_flash_passes_no_build_arguments_for_a_file(connected, monkeypatch):
    seen = {}

    def fake_flash(**kwargs):  # an SDK older than flash(build=...) would refuse them
        seen.update(kwargs)
        return FlashResult(ok=True, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", swclk=11, swdio=12, target="target/stm32f4x.cfg", file="a.elf")
    assert not {"build", "repo", "ref", "artifact", "server_side"} & set(seen)
    assert result["artifact"] is None


@pytest.mark.skipif("artifact" not in getattr(FlashResult, "__dataclass_fields__", {}),
                    reason="needs embeddedci with flash(build=...)")
def test_flash_an_uploaded_build(connected, monkeypatch):
    seen = {}

    def fake_flash(*, build="", repo="", ref="", artifact="", server_side=None, **kwargs):
        seen.update(kwargs, build=build, repo=repo, ref=ref, server_side=server_side)
        return FlashResult(ok=True, returncode=0, stdout="Verified OK", stderr="",
                           artifact={"job_id": "job-1", "pack_id": "p", "name": "fw.elf",
                                     "repo": "acme/fw", "ref": "main", "sha": "abc"})

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", swclk=11, swdio=12, target="target/stm32f4x.cfg", repo="acme/fw",
                  ref="main", build="latest")
    assert seen["build"] == "latest" and seen["repo"] == "acme/fw" and seen["ref"] == "main"
    assert seen["file"] == "" and seen["server_side"] is None
    assert result["ok"] is True
    assert result["artifact"] == {"build": "job-1", "name": "fw.elf", "repo": "acme/fw",
                                  "ref": "main", "sha": "abc"}


@pytest.mark.skipif("boot" not in inspect.signature(BenchPod.flash).parameters,
                    reason="needs embeddedci with flash(boot=...)")
def test_flash_an_esp32_target(connected, monkeypatch):
    seen = {}

    def fake_flash(**kwargs):
        seen.update(kwargs)
        return FlashResult(ok=True, returncode=0, stdout="ESP32-S3: 1 region(s)\n0x010000 4096 bytes ok",
                           stderr="")

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", target="esp32s3", file="build/flasher_args.json", rx=3, tx=4, boot=6,
                  nreset=True, reset=False)
    assert seen["target"] == "esp32s3" and seen["file"] == "build/flasher_args.json"
    assert seen["rx"] == 3 and seen["tx"] == 4 and seen["boot"] == 6
    assert seen["nreset"] is True and seen["reset"] is False and seen["check"] is False
    assert "swclk" not in seen and "build" not in seen
    assert result["ok"] is True and "ESP32-S3" in result["stdout_tail"]


@pytest.mark.skipif("dry_run" not in inspect.signature(BenchPod.flash).parameters,
                    reason="needs embeddedci with the pin-programmer flash targets")
@pytest.mark.parametrize("target", ["avr-updi", "pic", "efm8", "attiny-tpi", "xmega", "msp430", "updi", "c2", "tpi", "pdi", "sbw"])
def test_flash_a_pin_programmer_target(connected, monkeypatch, target):
    seen = {}

    def fake_flash(**kwargs):
        seen.update(kwargs)
        return FlashResult(ok=True, returncode=0, stdout="ATtiny1616 (AVR UPDI), ID 1e9421\nflash at 0x0: 128 bytes",
                           stderr="")

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", target=target, file="build/app.hex", device="ATtiny1616", clk=3, data=4,
                  reset_pin=5, erase="page", reset=False, dry_run=True, target_power=1)
    assert seen["target"] == target and seen["file"] == "build/app.hex"
    assert (seen["device"], seen["clk"], seen["data"], seen["reset_pin"]) == ("ATtiny1616", 3, 4, 5)
    assert seen["erase"] == "page" and seen["dry_run"] is True and seen["reset"] is False
    assert seen["check"] is False and seen["target_power"] == "5v"
    assert "swclk" not in seen and "build" not in seen and "tck" not in seen
    assert result["ok"] is True and "ATtiny1616" in result["stdout_tail"]


@pytest.mark.skipif("dry_run" not in inspect.signature(BenchPod.flash).parameters,
                    reason="needs embeddedci with the pin-programmer flash targets")
def test_pin_programmer_defaults_and_failures(connected, monkeypatch):
    seen = {}

    def fake_flash(**kwargs):
        seen.update(kwargs)
        return FlashResult(ok=False, returncode=1, stdout="", target_unreachable=True,
                           stderr="avr-updi flash failed: no answer\nthe chip did not answer. Check the wiring")

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", target="avr-updi", file="app.hex")
    assert seen["clk"] is None and seen["data"] is None and seen["reset_pin"] is None
    assert seen["erase"] == "chip" and seen["dry_run"] is False and seen["device"] == ""
    assert result["ok"] is False and result["target_unreachable"] is True
    assert "Check the wiring" in result["stderr_tail"]
    assert result["warning"] == "" and result["warning_code"] == ""   # older firmware: no fields


@pytest.mark.skipif("dry_run" not in inspect.signature(BenchPod.flash).parameters,
                    reason="needs embeddedci with the pin-programmer flash targets")
def test_pin_programmer_warning_reaches_the_agent(connected, monkeypatch):
    text = "LA14 has no pull-up resistor on this board: add a 10k pull-up on the target."

    def fake_flash(**kwargs):
        res = FlashResult(ok=True, returncode=0, stdout="ok", stderr="")
        res.warning, res.warning_code = text, "BP0099"   # set as the SDK's FlashResult does
        return res

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    result = call("flash", target="avr-updi", file="app.hex", data=14)
    assert result["ok"] is True
    assert result["warning"] == text and result["warning_code"] == "BP0099"


@pytest.mark.skipif("dry_run" not in inspect.signature(BenchPod.flash).parameters,
                    reason="needs embeddedci with the pin-programmer flash targets")
@pytest.mark.parametrize("kwargs", [
    {"target": "target/stm32f4x.cfg", "file": "app.elf"},
    {"target": "esp32s3", "file": "app.bin"},
    {"file": "app.elf"},
])
def test_flash_dry_run_is_refused_outside_the_pin_programmers(connected, monkeypatch, kwargs):
    def fake_flash(**kw):  # pragma: no cover - must not run
        raise AssertionError("flash must not run for a dry run it cannot honor")

    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    with pytest.raises(Exception, match="dry_run only applies to the pin-programmer targets"):
        call("flash", dry_run=True, **kwargs)


needs_detect = pytest.mark.skipif(not hasattr(BenchPod, "detect"),
                                  reason="needs embeddedci with BenchPod.detect")


@needs_detect
def test_detect_tool_returns_the_sdk_result(connected, monkeypatch):
    from embeddedci.benchpod.detect import DetectFinding, DetectResult

    seen = {}

    def fake_detect(*, invasive=True, methods=None):
        seen.update(invasive=invasive, methods=methods)
        return DetectResult(
            powered=True,
            findings=[DetectFinding(method="swd", chip="STM32F446", vendor="STMicroelectronics",
                                    core="Cortex-M4", id="0x10006421", confidence="high",
                                    pins={"swclk": 11, "swdio": 12}, raw={"found": True})],
            skipped=[("pic", "invasive probe (it resets the chip): run detect with invasive=True")],
            notes=["not tried (the profile does not wire them): jtag"])

    monkeypatch.setattr(SESSION.require(), "detect", fake_detect)
    out = call("detect", invasive=False, methods=["swd", "pic"])
    assert seen == {"invasive": False, "methods": ["swd", "pic"]}
    assert out["powered"] is True
    f = out["findings"][0]
    assert (f["method"], f["chip"], f["core"], f["id"], f["confidence"]) == (
        "swd", "STM32F446", "Cortex-M4", "0x10006421", "high")
    assert f["pins"] == {"swclk": 11, "swdio": 12} and f["invasive"] is False
    assert out["skipped"] == [{"method": "pic",
                               "reason": "invasive probe (it resets the chip): run detect with invasive=True"}]
    assert out["notes"]
    call("detect")
    assert seen == {"invasive": True, "methods": None}


@needs_detect
def test_detect_tool_powered_off_and_bad_method(connected, monkeypatch):
    from embeddedci.benchpod.detect import DetectResult

    monkeypatch.setattr(SESSION.require(), "detect",
                        lambda **kw: DetectResult(powered=False, notes=["target power is off"]))
    out = call("detect")
    assert out["powered"] is False and out["findings"] == [] and out["notes"] == ["target power is off"]
    with pytest.raises(Exception):
        call("detect", methods=["spi"])


def test_detect_tool_is_not_read_only_and_not_destructive():
    import anyio

    tool = next(t for t in anyio.run(mcp.list_tools) if t.name == "detect")
    ann = tool.annotations
    assert ann.readOnlyHint is False and ann.destructiveHint is False and ann.idempotentHint is True


def test_detect_is_in_the_server_instructions():
    assert "detect()" in INSTRUCTIONS and "invasive" in INSTRUCTIONS


def test_pin_programmer_target_names_match_the_sdk():
    from embeddedci_mcp import server
    try:
        from embeddedci.benchpod import prog
    except ImportError:
        pytest.skip("needs embeddedci with the pin-programmer flash targets")
    assert server._PROG_TARGETS == frozenset(prog.TARGETS)


def test_pin_programmer_refuses_a_build(connected):
    if "dry_run" not in inspect.signature(BenchPod.flash).parameters:
        pytest.skip("needs embeddedci with the pin-programmer flash targets")
    with pytest.raises(Exception, match="not an uploaded build"):
        call("flash", target="avr-updi", build="latest")


# -- USB host mode and USB flashing ------------------------------------------------------

_USB_IFACE = {"number": 0, "alt": 0, "class": 8, "class_name": "msc", "subclass": 6, "protocol": 80,
              "endpoints": 2}
_USB_DEVICE = {"vid": 0x2E8A, "pid": 0x0003, "speed": "full", "manufacturer": "Raspberry Pi",
               "product": "RP2 Boot", "serial": "E66", "config": {"max_power_ma": 100,
                                                                 "interfaces": [_USB_IFACE]}}
_HOST = {"mode": "host", "port": "usb_a", "remaining_s": 100, "enumerations": 1, "attached": True,
         "enumeration": "done", "connected": True, "line_speed": "full", "device": _USB_DEVICE}

needs_usb = pytest.mark.skipif(not hasattr(BenchPod, "usb_flash"),
                               reason="needs embeddedci with USB host support")


@needs_usb
def test_usb_host_starts_waits_and_reports(connected, monkeypatch):
    from embeddedci.benchpod.usb_host import UsbDevice, UsbHostState
    pod = SESSION.require()
    seen = []
    monkeypatch.setattr(pod, "usb_host", lambda enable=True, **kw: seen.append(("host", enable, kw))
                        or UsbHostState.from_reply(_HOST))
    monkeypatch.setattr(pod, "usb_wait_device", lambda **kw: seen.append(("wait", kw))
                        or UsbDevice.from_reply(_USB_DEVICE))
    monkeypatch.setattr(pod, "usb_host_status", lambda: UsbHostState.from_reply(_HOST))
    res = call("usb_host", enabled=True, port="usb_c", timeout_s=120, wait_s=5, vid="2e8a")
    assert seen == [("host", True, {"port": "usb_c", "timeout_s": 120}),
                    ("wait", {"vid": "2e8a", "pid": None, "timeout": 5.0})]
    assert res["hosting"] and res["port"] == "usb_a" and res["connected"] and res["note"] == ""
    dev = res["device"]
    assert dev["vid_pid"] == "2e8a:0003" and dev["product"] == "RP2 Boot" and dev["max_power_ma"] == 100
    assert dev["interfaces"][0]["class_name"] == "msc"
    # No enabled: read only. enabled false: stop.
    seen.clear()
    assert call("usb_host")["mode"] == "host" and seen == []
    call("usb_host", enabled=False)
    assert seen == [("host", False, {})]


@needs_usb
def test_usb_host_wait_timeout_is_a_note(connected, monkeypatch):
    from embeddedci.benchpod.errors import UsbTimeout
    from embeddedci.benchpod.usb_host import UsbHostState
    pod = SESSION.require()
    monkeypatch.setattr(pod, "usb_host_status", lambda: UsbHostState.from_reply({"mode": "host"}))

    def nobody(**kw):
        raise UsbTimeout("no USB device mounted within 2 s: no device pull-up on the port")

    monkeypatch.setattr(pod, "usb_wait_device", nobody)
    res = call("usb_host", wait_s=2)
    assert res["hosting"] and "no device pull-up" in res["note"] and res["device"] is None


@needs_usb
def test_usb_flash_reports_the_choice(connected, monkeypatch):
    from embeddedci.benchpod.usb_host import UsbDevice, UsbFlashResult
    pod = SESSION.require()
    seen = {}

    def fake(file, **kw):
        seen.update(file=file, **kw)
        return UsbFlashResult(ok=True, mode="dfu", reason="0483:df11 has a DFU interface",
                              length=64, address=0x08000000, name="", protocol="", ms=900,
                              device=UsbDevice.from_reply(_USB_DEVICE))

    monkeypatch.setattr(pod, "usb_flash", fake)
    res = call("usb_flash", file="app.hex", address="0x08000000", leave=False)
    assert seen == {"file": "app.hex", "address": "0x08000000", "name": None, "leave": False,
                    "mode": None, "port": None, "timeout": None}
    assert res["ok"] and res["mode"] == "dfu" and "DFU" in res["reason"] and res["address"] == 0x08000000
    assert res["result"] == "ok" and res["ms"] == 900 and res["device"]["vid"] == 0x2E8A


@needs_usb
def test_usb_flash_failure_is_a_normal_result(connected, monkeypatch):
    from embeddedci.benchpod.errors import UsbFlashError
    from embeddedci.benchpod.usb_host import UsbFlashState
    pod = SESSION.require()

    def fail(file, **kw):
        raise UsbFlashError("the dfu flash failed in phase layout: the image does not fit",
                            result="the image does not fit", phase="layout", mode="dfu",
                            state=UsbFlashState.from_reply({"len": 64, "protocol": ""}))

    monkeypatch.setattr(pod, "usb_flash", fail)
    res = call("usb_flash", file="app.bin")
    assert res["ok"] is False and res["mode"] == "dfu" and res["phase"] == "layout"
    assert res["result"] == "the image does not fit" and "failed in phase layout" in res["note"]


needs_usb_features = pytest.mark.skipif(not hasattr(BenchPod, "usb_check"),
                                        reason="needs embeddedci with the 4.0.3 USB checks")


@needs_usb_features
def test_usb_flash_picoboot_verify_and_note(connected, monkeypatch):
    from embeddedci.benchpod.usb_host import UsbDevice, UsbFlashResult
    pod = SESSION.require()
    seen = {}

    def fake(file, **kw):
        seen.update(file=file, **kw)
        return UsbFlashResult(ok=True, mode="file", reason="drive", length=64, address=None,
                              name="APP.BIN", protocol="", ms=900, device=UsbDevice.from_reply(_USB_DEVICE),
                              note="verified 4 blocks")

    monkeypatch.setattr(pod, "usb_flash", fake)
    res = call("usb_flash", file="app.bin", mode="picoboot", verify=True)
    assert seen["mode"] == "picoboot" and seen["verify"] is True
    assert res["ok"] and res["note"] == "verified 4 blocks"
    seen.clear()
    call("usb_flash", file="app.bin")
    assert "verify" not in seen      # not sent unless asked for


@needs_usb_features
def test_usb_check_runs_and_reports(connected, monkeypatch):
    from embeddedci.benchpod.usb_host import UsbCheckState
    pod = SESSION.require()
    seen = {}

    def fake(test, **kw):
        seen.update(test=test, **kw)
        return UsbCheckState.from_reply({
            "running": False, "have_result": True, "test": test, "phase": "done", "done": 10,
            "total": 10, "ms": 5200, "pass": True, "error": "",
            "result": {"vid": 0x2E8A, "pid": 3, "mount_ms": {"min": 80, "avg": 90, "max": 100}}})

    monkeypatch.setattr(pod, "usb_check", fake)
    res = call("usb_check", test="enumerate", count=10, off_ms=300)
    assert seen == {"test": "enumerate", "count": 10, "off_ms": 300, "timeout_ms": None,
                    "duration_ms": None, "settle_ms": None, "port": None, "timeout": None}
    assert res["passed"] is True and res["ran"] is True and res["error"] == "" and res["ms"] == 5200
    assert res["result"]["mount_ms"]["avg"] == 90 and res["result"]["vid"] == 0x2E8A
    call("usb_check", test="replug", off_ms=[5, 20])
    assert seen["off_ms"] == [5, 20]


@needs_usb_features
def test_usb_check_that_stopped_early_is_a_result(connected, monkeypatch):
    from embeddedci.benchpod.usb_host import UsbCheckState
    pod = SESSION.require()
    monkeypatch.setattr(pod, "usb_check", lambda test, **kw: UsbCheckState.from_reply({
        "have_result": True, "test": test, "pass": False, "error": "not_powered_by_efuse1", "result": {}}))
    res = call("usb_check", test="enumerate")
    assert res["passed"] is False and res["ran"] is False and res["error"] == "not_powered_by_efuse1"


@needs_usb_features
def test_usb_check_refusal_is_a_tool_error(connected, monkeypatch):
    from embeddedci.benchpod.errors import firmware_error
    pod = SESSION.require()

    def refuse(test, **kw):
        raise firmware_error("", cmd="usb_check", code="BP0088", values={})

    monkeypatch.setattr(pod, "usb_check", refuse)
    with pytest.raises(ToolError, match="BP0088"):
        call("usb_check", test="power")


@needs_usb_features
def test_usb_check_rejects_bad_arguments(connected):
    with pytest.raises(ToolError):
        call("usb_check", test="speed")
    with pytest.raises(ToolError):
        call("usb_check", test="reset", count=0)


@needs_usb_features
def test_usb_hid_actions(connected, monkeypatch):
    from embeddedci.benchpod.usb_host import (UsbHidCapture, UsbHidReports, UsbHidState)
    pod = SESSION.require()
    seen = []
    monkeypatch.setattr(pod, "usb_hid_interfaces", lambda: UsbHidState.from_reply(
        {"attached": True, "interfaces": [{"instance": 0, "interface": 1, "protocol": "keyboard",
                                           "descriptor_len": 4, "descriptor": "05010906"}]}))
    monkeypatch.setattr(pod, "usb_hid_capture", lambda enable=True: seen.append(("capture", enable))
                        or UsbHidCapture.from_reply({"capturing": enable, "buffered": 0, "dropped": 0}))
    monkeypatch.setattr(pod, "usb_hid_read", lambda count=1, timeout=2.0, instance=None: seen.append(
        ("read", count, timeout, instance)) or UsbHidReports.from_reply({
            "reports": [{"ms": 812, "instance": 0, "data": "0000040000000000"}], "dropped": 1,
            "capturing": True}))
    listing = call("usb_hid")
    assert listing["action"] == "list" and listing["attached"] is True
    assert listing["interfaces"][0]["descriptor_hex"] == "05010906" and listing["interfaces"][0]["protocol"] == "keyboard"
    started = call("usb_hid", action="start")
    assert started["capturing"] is True and started["buffered"] == 0
    got = call("usb_hid", action="read", count=8, timeout_s=5, instance=1)
    assert got["reports"] == [{"ms": 812, "instance": 0, "data_hex": "0000040000000000"}]
    assert got["capturing"] is True and got["dropped"] == 1
    assert call("usb_hid", action="stop")["capturing"] is False
    assert seen == [("capture", True), ("read", 8, 5.0, 1), ("capture", False)]


@needs_usb_features
def test_usb_hid_rejects_bad_arguments(connected):
    for kw in ({"action": "dump"}, {"action": "read", "count": 33}, {"action": "read", "timeout_s": 11},
               {"action": "read", "instance": 2}):
        with pytest.raises(ToolError):
            call("usb_hid", **kw)


def _usb_serial_pod(connected):
    connected.features_rev = 15
    SESSION.require().refresh_capabilities()


@needs_usb_features
def test_uart_open_on_the_usb_serial_port(connected):
    _usb_serial_pod(connected)
    res = call("uart_open", port="usb", baud=921600, dtr=False)
    assert res["open"] is True and res["port"] == "usb" and res["baud"] == 921600
    assert res["rx"] is None and res["tx"] is None and res["dtr"] is False and res["rts"] is True
    assert connected.uart_usb == [{"rx": None, "tx": None, "baud": 921600, "port": "usb",
                                   "parity": "none", "stop_bits": 1, "dtr": False, "rts": True}]
    assert connected.uart_frames == []      # no pin UART was started
    assert call("uart_read", until_regex="APP_OK", timeout_s=2)["matched"] is True
    assert call("uart_write", text="help")["written"] == 5
    assert call("status")["session"]["uart_open"] is True
    assert call("uart_close")["open"] is False
    # Defaults: 115200, both lines up; no wiring lookup.
    call("uart_open", port="usb")
    assert connected.uart_usb[-1]["baud"] == 115200 and connected.uart_usb[-1]["dtr"] is True


@needs_usb_features
def test_capture_uart_on_the_usb_serial_port(connected):
    _usb_serial_pod(connected)
    res = call("capture_uart", port="usb", duration_s=1.0, until_regex="APP_OK", rts=False)
    assert res["matched"] is True and "boot" in res["text"]
    assert connected.uart_usb[-1]["port"] == "usb" and connected.uart_usb[-1]["rts"] is False
    assert connected.uart_usb[-1]["rx"] is None


@needs_usb_features
@pytest.mark.parametrize("kw", [{"rx": 5}, {"tx": 4}, {"half_duplex": True}, {"de": 9}])
def test_usb_serial_port_refuses_pin_arguments(connected, kw):
    _usb_serial_pod(connected)
    with pytest.raises(ToolError):
        call("uart_open", port="usb", **kw)
    with pytest.raises(ToolError):
        call("capture_uart", port="usb", duration_s=1.0, **kw)
    assert connected.uart_usb == []


@needs_usb_features
def test_dtr_without_the_usb_port_is_refused(connected):
    with pytest.raises(ToolError, match="port"):
        call("uart_open", rx=5, tx=4, dtr=True)
    with pytest.raises(ToolError, match="port"):
        call("capture_uart", rx=5, tx=4, duration_s=1.0, rts=True)


@needs_usb_features
def test_usb_serial_port_on_a_pod_without_the_feature(connected):
    with pytest.raises(ToolError, match="needs firmware 4.0.3"):
        call("uart_open", port="usb")
    assert connected.uart_usb == []


def test_usb_serial_has_no_tool_of_its_own():
    import anyio
    from embeddedci_mcp.server import mcp as server
    names = {t.name for t in anyio.run(server.list_tools)}
    assert not {n for n in names if "usb_serial" in n} and {"usb_check", "usb_hid"} <= names


def test_usb_tools_are_in_the_instructions():
    assert "usb_flash" in GUIDE and "usb_host" in GUIDE
    assert "usb_check" in GUIDE and "usb_hid" in GUIDE and "port='usb'" in GUIDE


# -- UART ------------------------------------------------------------------------------

def test_capture_uart(connected):
    result = call("capture_uart", rx=5, tx=4, duration_s=1.0, until_regex="APP_OK")
    assert result["matched"] is True and "boot" in result["text"] and result["truncated"] is False


def test_bad_regex_is_a_tool_error(connected):
    with pytest.raises(ToolError, match="until_regex"):
        call("capture_uart", rx=5, tx=4, duration_s=1.0, until_regex="(")


def test_power_cycle_and_capture(connected):
    result = call("power_cycle_and_capture", rx=5, tx=4, delay_s=0.2, duration_s=1.0, off_settle_s=0)
    assert "APP_OK" in result["text"]
    assert [c for c in connected.calls if c[0] == "target_power"] == [
        ("target_power", 1, False, 0), ("target_power", 1, True, 200)]


def test_uart_session_read_write(connected):
    with pytest.raises(ToolError, match="uart_open"):
        call("uart_read")
    assert call("uart_open", rx=5, tx=4)["open"] is True
    first = call("uart_read", until_regex="APP_OK", timeout_s=2)
    assert first["matched"] is True and "boot" in first["text"]
    assert call("uart_read", timeout_s=0)["text"] == ""  # nothing new since the last read
    assert call("uart_write", text="help")["written"] == 5
    assert bytes(connected.uart_links[-1].written) == b"help\n"
    assert call("status")["session"]["uart_open"] is True
    assert call("uart_close")["open"] is False


def test_uart_frame_format(connected):
    # 8N1 by default; parity / stop bits need the pod's uart_frame capability
    assert call("uart_open", rx=5, tx=4)["parity"] == "none"
    with pytest.raises(ToolError, match="gateware v56"):
        call("uart_open", rx=5, tx=4, parity="even")
    connected.caps.append("uart_frame")
    SESSION.require().refresh_capabilities()
    r = call("uart_open", rx=5, tx=4, baud=19200, parity="even")
    assert (r["parity"], r["stop_bits"], r["baud"]) == ("even", 1, 19200)
    call("capture_uart", rx=5, tx=4, duration_s=0.2, stop_bits=2)
    assert connected.uart_frames[-2:] == [("even", 1), ("none", 2)]
    with pytest.raises(ToolError):
        call("uart_open", rx=5, tx=4, parity="mark")
    call("uart_close")


def test_uart_tx_gap(connected):
    if "tx_gap_us" not in inspect.signature(BenchPod.open_uart).parameters:
        with pytest.raises(ToolError, match="newer embeddedci SDK"):
            call("uart_open", rx=5, tx=4, tx_gap_us=9)
        return
    with pytest.raises(ToolError, match="newer pod firmware"):
        call("uart_open", rx=5, tx=4, tx_gap_us=9)
    connected.features_rev = 49
    SESSION.require().refresh_capabilities()
    call("uart_open", rx=5, tx=4, tx_gap_us=9)
    call("capture_uart", rx=5, tx=4, duration_s=0.2)
    assert connected.uart_gaps[-2:] == [9, None]
    with pytest.raises(ToolError):
        call("uart_open", rx=5, tx=4, tx_gap_us=-1)
    with pytest.raises(ToolError, match="usb"):
        call("uart_open", port="usb", tx_gap_us=9)
    call("uart_close")


def test_uart_half_duplex_and_entry(connected):
    if "half_duplex" not in inspect.signature(BenchPod.open_uart).parameters:
        # The minimum SDK (mcp-min-sdk) predates the arguments: the tool says to upgrade it.
        with pytest.raises(ToolError, match="newer embeddedci SDK"):
            call("uart_open", rx=3, half_duplex=True)
        return
    # one wire and the boot-mode entry need the pod's uart_hd capability (gateware v57)
    with pytest.raises(ToolError, match="gateware v57"):
        call("uart_open", rx=3, half_duplex=True)
    connected.caps.extend(["uart_hd", "nrst_pin"])
    SESSION.require().refresh_capabilities()
    r = call("uart_open", rx=3, half_duplex=True)
    assert (r["rx"], r["tx"], r["half_duplex"]) == (3, 3, True)
    assert connected.uart_lines[-1][:3] == (3, 3, True)
    call("uart_open", rx=3, half_duplex=True,
         entry={"reset_ms": 5, "hold_ms": 3, "idle_ms": 2, "data_hex": "00"})
    e = connected.uart_lines[-1][3]
    assert e.to_request() == {"reset_ms": 5, "tx_low": True, "hold_ms": 3, "idle_ms": 2, "hex": "00"}
    call("capture_uart", rx=1, tx=2, duration_s=0.2, entry={})
    assert connected.uart_lines[-1][2] is False and connected.uart_lines[-1][3] is not None
    with pytest.raises(ToolError):
        call("uart_open", rx=3, half_duplex=True, entry={"data_hex": "0"})
    with pytest.raises(ToolError):
        call("uart_open", rx=3, half_duplex=True, entry={"reset_ms": 5000})
    call("uart_close")


def test_uart_de(connected):
    if "de" not in inspect.signature(BenchPod.open_uart).parameters:
        # The minimum SDK (mcp-min-sdk) predates the argument: the tool says to upgrade it.
        with pytest.raises(ToolError, match="newer embeddedci SDK"):
            call("uart_open", rx=5, tx=4, de=9)
        return
    # the pod's RS-485 DE needs the uart_de feature (gateware v58)
    with pytest.raises(ToolError, match="gateware v58"):
        call("uart_open", rx=5, tx=4, de=9)
    connected.caps.append("uart_de")
    SESSION.require().refresh_capabilities()
    call("uart_open", rx=5, tx=4, de=9)
    assert connected.uart_des[-1] == (9, False)
    call("capture_uart", rx=5, tx=4, duration_s=0.2, de=9, de_active_low=True)
    assert connected.uart_des[-1] == (9, True)
    call("uart_open", rx=5, tx=4)
    assert connected.uart_des[-1] == (None, False)
    call("uart_close")


# -- I2C sensor + pulls ----------------------------------------------------------------

def test_sensor_library_tools_need_no_pod():
    lib = call("sensor_library")
    assert lib["version"] == "0.1.0" and lib["source"] == "bundled" and lib["warning"] == ""
    assert {"bme280", "gps_nmea"} <= {e["name"] for e in lib["entries"]}
    shown = call("sensor_show", name="sht4x")
    assert shown["kind"] == "i2c" and shown["path"] == "sensors/i2c/sht4x.yaml"
    assert [p["key"] for p in shown["params"]] == ["temperature_c", "humidity_pct"]
    assert shown["yaml"].startswith("format: 1")
    assert "# BenchPod sensor definition format" in call("sensor_format")["text"]
    # Not connected: the header is checked here, nothing reaches a pod.
    res = call("sensor_validate", definition=shown["yaml"])
    assert res == {"ok": True, "checked": "header", "name": "sht4x", "kind": "i2c", "report": {}}
    with pytest.raises(ToolError, match="invalid argument: .*kind"):
        call("sensor_validate", definition="format: 1\nkind: can\nname: x\n")
    with pytest.raises(ToolError, match="no entry 'nope'"):
        call("sensor_show", name="nope")


INLINE = """format: 1
kind: i2c
name: probe
label: "A probe written from a datasheet"
params:
  - { key: level, min: 0, max: 100, default: 5 }
i2c: { address: 0x40 }
registers:
  - { at: 0x00, u8: level }
"""


def test_sensor_flow_from_a_library_name_and_inline_yaml(connected):
    call("set_pull", la=[1, 2], pull="up")
    started = call("sensor_start", definition="bme280", instance="env", pins={"sda": 2, "scl": 1},
                   address="0x77", values={"temperature_c": 22.5})
    assert started["instance"] == "env" and started["kind"] == "i2c" and started["name"] == "bme280"
    assert started["started"]["image_loaded"] is True
    assert [p["key"] for p in started["params"]][:1] == ["temperature_c"]
    start = [r for r in connected.requests if r["cmd"] == "sensor_start"][-1]
    assert start == {"cmd": "sensor_start", "instance": "env", "pins": {"sda": 2, "scl": 1},
                     "address": "0x77", "values": {"temperature_c": 22.5}}
    probe = call("sensor_start", definition=INLINE, pins={"sda": "i2c_sda", "scl": 1})
    assert probe["instance"] == "probe" and probe["params"][0]["key"] == "level"

    assert call("sensor_set", instance="env", values={"humidity_pct": 80})["reply"]["values"]["humidity_pct"] == 80
    call("sensor_fault", instance="env", type="no_response", duration_s=2)
    assert [r for r in connected.requests if r["cmd"] == "sensor_fault"][-1] == {
        "cmd": "sensor_fault", "instance": "env", "type": "no_response", "duration_s": 2.0}
    assert call("sensor_fault_clear", instance="env")["reply"]["faults"] == []
    status = call("sensor_status")["reply"]
    assert {i["instance"] for i in status["instances"]} == {"env", "probe"}
    assert [r.get("first") for r in connected.requests if r["cmd"] == "sensor_status"][-2:] == [None, 1]
    assert call("sensor_regs", instance="env", start=0xF7, length=4)["bytes"] == [0, 1, 2, 3]
    cap = call("sensor_capture", instance="env", address=0x77, register=0xD0)
    assert cap["transactions"] == 0 and cap["addressed"] is False

    report = call("sensor_validate", definition=INLINE)
    assert report["checked"] == "pod" and report["report"]["program_bytes"] == 512
    with pytest.raises(ToolError, match="unknown name 'bogus'"):
        call("sensor_validate", definition=INLINE.replace("u8: level", "u8: bogus"))

    with pytest.raises(ToolError):
        call("sensor_set", instance="a" * 17, values={"x": 1})
    with pytest.raises(ToolError, match="BP0055: The pod has no emulated sensor nope"):
        call("sensor_set", instance="nope", values={"x": 1})
    assert call("sensor_stop", instance="probe") == {"stopped": True, "instances": ["probe"]}
    assert call("sensor_stop") == {"stopped": True, "instances": ["env"]}
    assert connected.requests[-1] == {"cmd": "sensor_stop", "all": True}
    assert call("sensor_status")["reply"]["instances"] == []


def test_sensor_stimulus_tools(connected):
    call("sensor_start", definition="bmp280", pins={"sda": 2, "scl": 1})
    stim = {"format": 1, "kind": "stimulus", "name": "warm",
            "signals": {"temperature_c": [{"shape": "ramp", "start": 20, "end": 30, "duration_s": 5}]}}
    assert call("sensor_stimulus_load", stimulus=stim)["reply"] == {"name": "warm", "signals": 1}
    assert call("sensor_stimulus_start", at_s=1.5)["reply"]["running"] is True
    assert call("sensor_stimulus_stop")["reply"]["running"] is False
    with pytest.raises(ToolError, match="must be stimulus"):
        call("sensor_stimulus_load", stimulus=INLINE)


def test_pulls(connected):
    res = call("set_pull", la=[7], pull="down")
    assert res["channels"][0]["direction"] == "down" and res["channels"][0]["state"] == "down"
    res = call("set_pull", la=[1, 2], pull="up")
    assert [c["state"] for c in res["channels"]] == ["up", "up"]
    assert res["channels"][0]["supported"] == ["up"] and res["channels"][0]["ohms"] == "4.7k"
    assert call("set_pull", la=[7], pull="off")["channels"][0]["state"] == "off"
    status = call("pull_status")
    assert [c["la"] for c in status["channels"]] == list(range(1, 15))
    assert status["channels"][8] == {"la": 9, "state": "off", "supported": [], "enabled": False,
                                     "direction": None, "ohms": "", "available": True, "strength": None,
                                     "held": None}
    with pytest.raises(ToolError, match="BP0023"):
        call("set_pull", la=[9], pull="up")
    with pytest.raises(ToolError, match="LA7 supports pull-down only on this board"):
        call("set_pull", la=[7], pull="up")
    with pytest.raises(ToolError, match="pull"):
        call("set_pull", la=[1])


# -- analog + captures -----------------------------------------------------------------

def test_analog_tools(connected):
    assert call("analog_path", path="cal1") == {"path": "cal1", "range": None}
    out = call("dac_output", path="5v", volts=2.5)
    assert out == {"path": "5v", "voltage": 2.5, "code": 128, "code16": 32768}
    assert call("dac_output", path="off")["voltage"] is None
    assert call("adc_read", source="ext")["voltage"] == pytest.approx(3.301)
    assert call("adc_read", source="ext")["offset"] is None


def test_adc_range_tool(connected):
    out = call("adc_range")
    assert connected.requests[-1] == {"cmd": "adc_range"}
    assert out["range"] == "normal" and out["supported"] and out["fullscale"] == pytest.approx(32.856)
    out = call("adc_range", range="low")
    assert connected.requests[-1] == {"cmd": "adc_range", "range": "low"}
    assert out["range"] == "low" and out["low_fullscale"] == pytest.approx(5.462)
    test = call("adc_range", test=True)
    assert {"cmd": "adc_range", "test": True} in connected.requests
    assert test["test"]["passed"] and test["test"]["points"][1]["set_voltage"] == pytest.approx(3.5)
    assert test["range"] == "normal"  # the self-test leaves the range normal
    r = call("adc_read", source="ext", range="low")
    assert {"cmd": "adc_read", "source": "ext", "range": "low"} in connected.requests
    assert r["range"] == "low" and r["fullscale"] == pytest.approx(5.462) and r["overrange"] is False
    with pytest.raises(Exception):
        call("adc_range", range="high")


def test_current_out_tool(connected):
    out = call("current_out", current=0.012)
    assert connected.requests[-1] == {"cmd": "current_out", "ua": 12000}
    assert out["current"] == pytest.approx(0.012) and out["code"] == 32576
    assert out["min_current"] == pytest.approx(0.004016) and out["max_current"] == pytest.approx(0.020078)
    # 4 mA is under the live zero: the pod gives its lowest current.
    assert call("current_out", current=0.004)["current"] == pytest.approx(0.004016)
    # No current: the range only, nothing is set.
    rng = call("current_out")
    assert connected.requests[-1] == {"cmd": "current_out"}
    assert rng["current"] is None and rng["code"] is None and rng["max_current"] == pytest.approx(0.020078)


def test_current_out_refusals_are_tool_errors(connected):
    with pytest.raises(Exception, match="out of range"):
        call("current_out", current=0.002)           # the pod refuses: below the live zero
    n = len(connected.requests)
    with pytest.raises(Exception, match="amps"):
        call("current_out", current=12)              # milliamps by mistake: never reaches the pod
    assert len(connected.requests) == n


def test_waveforms_on_the_current_output_are_in_amps(connected):
    out = call("generate", waveform="sine", freq_hz=2, amplitude=0.006, offset=0.012, dac_path="current_out")
    assert out["dac_path"] == "current_out"
    gen = connected.requests[-1]
    assert gen["cmd"] == "generate" and (gen["amplitude_ua"], gen["offset_ua"]) == (6000, 12000)
    # The pod switches the voltage outputs off itself; no voltage path is routed.
    assert not any(r.get("cmd") == "dac_out" for r in connected.requests)

    played = call("replay", volts=[0.004, 0.012, 0.020], dac_path="current_out", sample_rate_hz=1000)
    assert played["dac_path"] == "current_out" and played["samples"] == 3
    with pytest.raises(Exception, match="must stay within"):
        call("generate", waveform="sine", freq_hz=2, amplitude=12, dac_path="current_out")   # mA by mistake


def test_capture_of_the_current_input_is_summarised_in_amps(connected):
    call("calibrate")
    cap = call("capture_adc", samples=64, source="current_in")
    assert cap["unit"] == "A" and cap["source"] == "current_in"
    assert 0 <= cap["mean"] < 0.03                    # a current, not the volts across 249 ohm
    assert call("capture_adc", samples=64, source="ext")["unit"] == "V"


def test_correlated_capture_of_the_current_input_is_in_amps(connected):
    call("calibrate")
    cc = call("capture_correlated", adc_samples=64, la_samples=64, source="current_in")
    assert cc["adc"]["unit"] == "A" and cc["adc"]["source"] == "current_in"
    assert {"cmd": "analog_path", "path": "current_in"} in connected.requests
    assert call("capture_correlated", adc_samples=64, la_samples=64)["adc"]["unit"] == "V"


def test_current_out_needs_the_analog_board(connected):
    connected.analog = False
    SESSION.require().refresh_capabilities()
    with pytest.raises(Exception, match="analog front end"):
        call("current_out", current=0.012)


def test_calibrate_tools(connected):
    assert call("calibration")["calibrated"] is False
    done = call("calibrate")
    assert done["calibrated"] is True and done["source"] == "current_in"
    assert done["offset"] == pytest.approx(4.356e-3) and done["samples"] == 512
    assert done["b"] == pytest.approx(-1.004471e-3)
    assert connected.current_in_calibrated and connected.current_in_offset_uv == 4356
    reading = call("adc_read", source="current_in")
    assert reading["offset"] == pytest.approx(0.004)
    assert reading["current"] == pytest.approx(3.301 / 249, abs=1e-6)
    # The SDK reports the pod's sense resistor from 3.0.4 on; the minimum pinned SDK may not.
    from embeddedci.benchpod.state import AdcReading
    if "sense_ohms" in AdcReading.__dataclass_fields__:
        assert reading["sense_ohms"] == pytest.approx(249.0)
    else:
        assert reading["sense_ohms"] is None
    assert call("adc_read", source="ext")["current"] is None
    assert call("adc_read", source="ext")["sense_ohms"] is None
    stored = call("calibration")
    assert stored["calibrated"] is True and stored["count"] is None
    cleared = call("calibrate", clear=True)
    assert not connected.current_in_calibrated
    assert cleared["calibrated"] is False and cleared["offset"] == 0.0


def test_dmm_calibration_tools(connected):
    done = call("calibrate_dac", path="5v", code1=13069, volts1=0.9959, code2=52374, volts2=3.9929)
    assert connected.dac_lines["5v"]["_req"] == {"cmd": "calibrate", "dac": "5v", "code1": 13069, "uv1": 995900,
                                                 "code2": 52374, "uv2": 3992900}
    assert done["dac"]["5v"]["gain_ppm"] == -996 and done["dac"]["3v3"] is None and done["dmm"] is True
    assert done["dac"]["5v"]["offset"] == pytest.approx(-3.127e-3)
    gain = call("calibrate_adc_gain", source="cal1")
    assert gain["adc_gain_ppm"]["cal1"] == 1850 and gain["measured"]["residual"] == pytest.approx(0.0012)
    cleared = call("calibrate", clear=True, clear_part="dac")
    assert cleared["dac"]["5v"] is None and cleared["adc_gain_ppm"]["cal1"] == 1850


def test_calibrate_refusal_is_a_tool_error(connected):
    connected.error = "calibrate: current_in reads 996 mV, it must be within +/-50 mV of zero. Something is driving J8. Disconnect it and try again"
    with pytest.raises(Exception, match="996 mV"):
        call("calibrate")
    assert call("calibration")["calibrated"] is False


def test_calibrate_needs_the_analog_board(connected):
    connected.analog = False
    SESSION.require().refresh_capabilities()
    with pytest.raises(Exception, match="analog front end"):
        call("calibration")


def test_capture_adc_summary_is_agent_sized(connected):
    result = call("capture_adc", samples=2000, sample_rate_hz=100_000, points=50)
    assert result["samples"] == 2000 and result["sample_rate_hz"] == 100_000
    assert result["mean"] == pytest.approx(2.5, abs=0.05)
    assert result["peak_to_peak"] == pytest.approx(2.0, abs=0.05)
    import importlib.util

    if importlib.util.find_spec("numpy"):  # a dependency via embeddedci[analysis]
        assert result["dominant_frequency_hz"] == pytest.approx(1000, rel=0.02)
    assert len(result["envelope_min"]) == 50 and result["envelope_step"] == pytest.approx(40 / 100_000)
    assert SESSION.last_adc is not None and len(SESSION.last_adc) == 2000


def test_capture_la_and_decode_reuses_the_capture(connected):
    result = call("capture_la", samples=1000, sample_rate_hz=1e6)
    la1 = result["channels"][0]
    assert la1["edges"] == 19 and la1["est_frequency_hz"] == pytest.approx(9500, rel=0.01)
    assert result["channels"][2]["high_fraction"] == 1.0
    before = len(connected.requests)
    decoded = call("decode_la", protocol="uart", rx=1, baud=9600)
    assert decoded["protocol"] == "uart" and len(connected.requests) == before  # no new capture
    with pytest.raises(ToolError, match="sda and scl"):
        call("decode_la", protocol="i2c", sda=2)


def test_capture_correlated(connected):
    result = call("capture_correlated", adc_samples=500, la_samples=100, points=10)
    assert result["adc"]["samples"] == 500 and result["la"]["samples"] == 100
    assert SESSION.last_la is not None and SESSION.last_adc is not None


# -- DAC -------------------------------------------------------------------------------

def test_generate_and_stop(connected):
    result = call("generate", waveform="sine", freq_hz=1000, amplitude=1.0, on_capture=True)
    # No dac_path: the 3.3 V output, the lowest voltage one.
    assert result == {"waveform": "sine", "freq_hz": 1000.0, "dac_path": "3v3", "cotrig": True}
    assert connected.requests[-1] == {"cmd": "generate", "waveform": "sine", "freq_hz": 1000,
                                      "path": "3v3", "amplitude_v": 1.0, "offset_v": 1.65,
                                      "on_capture": True}
    assert call("dac_stop") == {"stopped": True}
    # route=false keeps a loopback set up with analog_path: no dac_out before the generator, and
    # the volts scale for the routed DAC (cal1 is the 5 V one).
    call("analog_path", path="cal1")
    res = call("generate", waveform="square", freq_hz=100, amplitude=1.0, route=False)
    assert [r["cmd"] for r in connected.requests[-2:]] == ["analog_path", "generate"]
    assert res["dac_path"] == "5v" and connected.requests[-1]["route"] is False
    assert connected.requests[-1]["offset_v"] == 2.5
    res = call("generate", waveform="sine", freq_hz=100, amplitude=1.0, dac_path="12v")
    assert res["dac_path"] == "12v" and connected.requests[-1]["path"] == "12v"


def test_replay_sources(connected):
    with pytest.raises(ToolError, match="exactly one"):
        call("replay")
    with pytest.raises(ToolError, match="capture_adc"):
        call("replay", from_last_capture=True)
    res = call("replay", volts=[0.0, 2.5, 5.0], fault={"type": "flatline", "start": 0, "width": 1})
    assert res["samples"] == 3 and res["deep"] is False
    call("capture_adc", samples=64, sample_rate_hz=100_000)
    res = call("replay", from_last_capture=True, on_capture=True)
    assert res["samples"] == 64 and res["cotrig"] is True and res["sample_rate_hz"] == 100_000


def test_save_recording_needs_a_capture(connected):
    with pytest.raises(ToolError, match="capture_adc"):
        call("save_capture_as_recording", name="x")


# -- control loop + gateware -------------------------------------------------------------

def test_control_loop_tools(connected):
    armed = call("control_loop", curve=[0, 30000, 60000], source="fixed", input_code=100,
                 input_map={"mv_per_unit": 2.0, "range_min": 0, "range_max": 500})
    assert armed["armed"] is True and armed["source"] == "fixed"
    arm_req = [r for r in connected.requests if r["cmd"] == "dac_control_loop"][-1]
    assert arm_req["in_mv_per_unit"] == 2.0 and "curve" in arm_req
    assert call("loop_input", input_code=500)["output_code"] == 1234
    probe = call("loop_probe")
    assert probe["loop_input"] == 32768 and probe["i"] == 64000
    img = call("fpga_image", image="loop")
    assert img == {"image": "loop", "version": 30, "features": 1}


# -- CAN ------------------------------------------------------------------------------

def test_can_tools(connected):
    with pytest.raises(ToolError, match="can_open"):
        call("can_write", can_id=0x123, data=[1])
    assert call("can_open", mode="internal")["open"] is True
    call("can_write", can_id=0x123, data=[0xDE, 0xAD])
    frames = call("can_read", can_id=0x123, timeout_s=0.5)
    assert frames["matched"] is True and frames["frames"][0]["data"] == [0xDE, 0xAD]
    assert frames["frames"][0]["id_hex"] == "0x123"
    assert call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[0x50])["rules"] == 1
    assert call("can_respond", clear=True)["cleared"] is True
    with pytest.raises(ToolError, match="match_id"):
        call("can_respond")
    assert call("can_status")["reply"]["mode"] == "internal"
    assert call("can_close")["open"] is False
    with pytest.raises(ToolError):
        call("can_write", can_id=1, data=list(range(9)))


def test_can_fd_tools(connected):
    connected.caps.append("can_fd")
    from embeddedci_mcp.server import SESSION
    SESSION.require().refresh_capabilities()
    opened = call("can_open", mode="internal", bitrate=500_000, data_bitrate=2_000_000)
    assert opened["fd"] is True and opened["data_bitrate"] == 2_000_000
    cfg = [r for r in connected.requests if r["cmd"] == "can_start"][-1]
    assert cfg["data_bitrate"] == 2_000_000
    call("can_write", can_id=0x123, data=list(range(64)), brs=False)
    req = [r for r in connected.requests if r["cmd"] == "can_write"][-1]
    assert len(req["data"]) == 64 and req["brs"] is False and "fd" not in req
    frames = call("can_read", can_id=0x123, timeout_s=0.5)
    assert frames["frames"][0]["fd"] is True and len(frames["frames"][0]["data"]) == 64
    call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=list(range(12)), reply_fd=False)
    rr = [r for r in connected.requests if r["cmd"] == "can_respond"][-1]
    assert rr["reply_fd"] is False
    with pytest.raises(ToolError):
        call("can_write", can_id=1, data=list(range(65)))
    call("can_close")


# -- stepper + escape hatch --------------------------------------------------------------

def test_la_step_and_command(connected):
    assert call("la_step", la=3, steps=100, delay_s=0.001) == {"la": 3, "steps": 100, "delay": 0.001,
                                                             "status": "started"}
    assert connected.requests[-1]["delay_us"] == 1000
    sent = len(connected.requests)
    with pytest.raises(ToolError):
        call("la_step", la=3, steps=70000, delay_s=0.001)      # the pod counts 16 bits
    with pytest.raises(ToolError):
        call("la_step", la=3, steps=10, delay_s=0.1)           # half-period above 65.535 ms
    with pytest.raises(ToolError):
        call("gpio_pulse", la=3, width_s=0.001, count=70000)
    assert len(connected.requests) == sent
    assert call("command", request={"cmd": "adc_read", "source": "cal1"})["reply"]["source"] == "cal1"
    with pytest.raises(ToolError):
        call("command", request={"samples": 1})


def test_lan_tls_reads_and_changes(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod import LanTls
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()
    seen = []
    info = LanTls(port=8443, https_only=False, sessions=0, sha256="ab" * 32, san=("benchpod-x",))
    monkeypatch.setattr(pod, "lan_tls", lambda: seen.append("read") or info, raising=False)
    monkeypatch.setattr(pod, "set_lan_tls_https_only", lambda on: seen.append(on) or info, raising=False)
    monkeypatch.setattr(pod, "regenerate_lan_tls", lambda: seen.append("regen") or info, raising=False)
    res = call("lan_tls")
    assert res["port"] == 8443 and res["sha256"] == "ab" * 32 and res["san"] == ["benchpod-x"]
    call("lan_tls", https_only=True)
    call("lan_tls", regenerate=True)
    assert seen == ["read", True, "regen"]


needs_sig_lock_sdk = pytest.mark.skipif(not hasattr(__import__("embeddedci.benchpod", fromlist=["BenchPod"]).BenchPod, "sig_lock"),
                                         reason="needs an embeddedci with BenchPod.sig_lock")


@needs_sig_lock_sdk
def test_sig_lock_reads_and_locks(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod import SigKey, SigLock
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()
    seen = []
    lock = SigLock(sig_policy="pq-required", keys=(SigKey("lms", "b8941b336ef346a2", in_loader=False),),
                   revoked_release_keys=("11" * 8,), warning="forced", loader_version=1)

    def fake(**kw):
        seen.append(kw)
        return lock

    monkeypatch.setattr(pod, "sig_lock", fake, raising=False)
    res = call("sig_lock")
    assert seen[-1] == dict(require_pq=False, revoke=None, kind=None, confirm=None, force=False)
    assert res["pq_required"] and res["keys"] == [{"kind": "lms", "key_id": "b8941b336ef346a2", "revoked": False, "in_loader": False}]
    assert res["revoked_release_keys"] == ["11" * 8] and res["warning"] == "forced" and res["loader_version"] == 1
    call("sig_lock", require_pq=True, confirm="require-pq", force=True)
    assert seen[-1] == dict(require_pq=True, revoke=None, kind=None, confirm="require-pq", force=True)
    call("sig_lock", revoke="b8941b336ef346a2", kind="lms", confirm="revoke-key")
    assert seen[-1]["revoke"] == "b8941b336ef346a2" and seen[-1]["kind"] == "lms"


@needs_sig_lock_sdk
def test_sig_lock_needs_the_confirm_word_and_surfaces_refusals(fake_open, fake_transport):
    call("connect", connection="usb", la_voltage=3.3)
    with pytest.raises(Exception, match="confirm"):
        call("sig_lock", require_pq=True)
    with pytest.raises(Exception, match="16 hex"):
        call("sig_lock", revoke="nothex", kind="lms", confirm="revoke-key")
    with pytest.raises(Exception, match="kind"):
        call("sig_lock", revoke="b8941b336ef346a2", confirm="revoke-key")
    descr = next(t.description for t in __import__("anyio").run(mcp.list_tools) if t.name == "sig_lock")
    assert "CANNOT BE UNDONE" in descr and "Ask the user" in descr


needs_loader_update_sdk = pytest.mark.skipif(not hasattr(__import__("embeddedci.benchpod", fromlist=["BenchPod"]).BenchPod, "loader_update"),
                                             reason="needs an embeddedci with BenchPod.loader_update")


@needs_loader_update_sdk
def test_loader_update_checks_then_writes(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod import LoaderUpdate
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()
    seen = []
    replies = {None: LoaderUpdate("would-update", 1, 2),
               "update-loader": LoaderUpdate("done", 2, 2, sectors=3, us=91000)}

    def fake(confirm=None):
        seen.append(confirm)
        return replies[confirm]

    monkeypatch.setattr(pod, "loader_update", fake, raising=False)
    res = call("loader_update")
    assert seen == [None] and res["result"] == "would-update"
    assert res["loader_version"] == 1 and res["release_loader_version"] == 2 and res["us"] is None
    res = call("loader_update", confirm="update-loader")
    assert seen == [None, "update-loader"] and res["result"] == "done" and res["us"] == 91000 and res["sectors"] == 3


@needs_loader_update_sdk
def test_loader_update_needs_the_confirm_word_and_warns(fake_open, fake_transport):
    call("connect", connection="usb", la_voltage=3.3)
    with pytest.raises(Exception, match="update-loader"):
        call("loader_update", confirm="yes")
    descr = next(t.description for t in __import__("anyio").run(mcp.list_tools) if t.name == "loader_update")
    assert "BOOT0" in descr and "ask the user" in descr


def test_reboot_waits_and_closes_the_sessions(fake_open, fake_transport, monkeypatch):
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()
    seen = []
    monkeypatch.setattr(pod, "reboot", lambda mode="soft": seen.append(mode) or {"version": "4.0.8"},
                        raising=False)
    SESSION.power_profile = object()  # type: ignore[assignment]
    res = call("reboot")
    assert seen == ["soft"]
    assert res["mode"] == "soft" and res["firmware"] == "4.0.8" and "Set them again" in res["note"]
    assert SESSION.power_profile is None
    assert call("reboot", mode="hard")["mode"] == "hard" and seen == ["soft", "hard"]


def test_reboot_hard_without_the_circuit_is_a_clean_error(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod.errors import firmware_error
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()

    def refuse(mode="soft"):
        raise firmware_error("", cmd="reboot", code="BP0093")

    monkeypatch.setattr(pod, "reboot", refuse, raising=False)
    with pytest.raises(ToolError, match="BP0093"):
        call("reboot", mode="hard")


def test_reboot_rejects_another_mode(fake_open, fake_transport):
    call("connect", connection="usb", la_voltage=3.3)
    with pytest.raises(ToolError):
        call("reboot", mode="warm")


def test_usb_network_reads_and_turns_off(fake_open, fake_transport, monkeypatch):
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()
    seen = []
    monkeypatch.setattr(pod, "usb_network", lambda on=None: seen.append(on) or (on is not False), raising=False)
    assert call("usb_network")["enabled"] is True
    res = call("usb_network", enabled=False)
    assert res["enabled"] is False and "usb-network on" in res["note"] and seen == [None, False]


def test_log_level_reads_and_sets(fake_open, fake_transport, monkeypatch):
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()
    seen = []
    monkeypatch.setattr(pod, "log_level", lambda: seen.append("read") or "info", raising=False)
    monkeypatch.setattr(pod, "set_log_level", lambda lv: seen.append(lv) or lv, raising=False)
    assert call("log_level") == {"level": "info"}
    assert call("log_level", level="debug") == {"level": "debug"}
    assert seen == ["read", "debug"]


def test_log_level_on_old_firmware_is_a_clean_error(fake_open, fake_transport, monkeypatch):
    from embeddedci.benchpod import UnsupportedFeatureError
    call("connect", connection="usb", la_voltage=3.3)
    pod = SESSION.require()

    def old():
        raise UnsupportedFeatureError("Console log levels need newer pod firmware", feature="log_level")

    monkeypatch.setattr(pod, "log_level", old, raising=False)
    with pytest.raises(ToolError, match="newer pod firmware"):
        call("log_level")


def test_switched_supplies(fake_open, fake_transport):
    """power_on / power_off take supply 3v3 / 1v8 (BenchPod v4); power_status reports them;
    efuse stays as the deprecated name; both together is refused."""
    fake_transport.features_rev = 22
    fake_transport.switched = {"3v3": True, "1v8": True}   # the pod's active profile enables both
    fake_transport.allow_both = True
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert call("power_status")["supplies"]["3v3"] == {"enabled": True, "fault": None, "state_valid": None,
                                                       "monitor_ok": None, "bus_voltage": None, "current": None}
    off = call("power_off", supply="1v8")
    assert off["supply"] == "1v8" and off["efuse"] is None and off["on"] is False
    assert fake_transport.requests[-1] == {"cmd": "target_power", "supply": "1v8", "enabled": False}
    assert call("power_status")["supplies"]["1v8"]["enabled"] is False
    assert call("power_on", supply="1v8")["supply"] == "1v8"
    supplies = call("power_status")["supplies"]
    assert supplies["3v3"]["enabled"] is True and supplies["1v8"]["enabled"] is True
    # the efuses were not touched
    assert not any(c[0] == "target_power" for c in fake_transport.calls if c[0] != "command")
    assert call("power_off", supply="external")["efuse"] == 2
    assert call("power_off", efuse=1)["supply"] == "5v"
    with pytest.raises(Exception, match="not both"):
        call("power_off", supply="5v", efuse=1)
    with pytest.raises(Exception, match="no current monitor"):
        call("measure_power", duration_s=1, supply="3v3")


def test_second_switched_supply_is_refused(fake_open, fake_transport):
    """Without a profile that enables both, the pod keeps the second one off (BP0122) and says how to
    allow both; the first stays on."""
    from embeddedci.benchpod.errors import error_catalog

    fake_transport.features_rev = 22
    fake_transport.switched = {"3v3": True, "1v8": False}
    call("connect", connection="192.168.1.50", la_voltage=3.3)
    with pytest.raises(ToolError, match="BP0122") as e:
        call("power_on", supply="1v8")
    if "BP0122" in error_catalog()["codes"]:   # the oldest SDK the pin allows has no text for it
        assert "power_off with supply 3v3" in str(e.value) and "j1_3v3 and j1_1v8" in str(e.value)
    supplies = call("power_status")["supplies"]
    assert supplies["3v3"]["enabled"] is True and supplies["1v8"]["enabled"] is False
    call("power_off", supply="3v3")
    assert call("power_on", supply="1v8")["supply"] == "1v8"


def test_switched_supplies_absent(connected):
    assert set(call("power_status")["supplies"]) == {"5v", "external"}
    with pytest.raises(Exception, match="no switchable 3.3 V and 1.8 V"):
        call("power_on", supply="3v3")


def test_unknown_argument_is_rejected_with_the_valid_names():
    with pytest.raises(ToolError) as ei:
        call("capture_la", duration_ms=10)
    msg = str(ei.value)
    assert "capture_la" in msg and "'duration_ms'" in msg
    assert "samples" in msg and "sample_rate_hz" in msg


def test_unknown_argument_on_a_tool_without_arguments():
    with pytest.raises(ToolError, match="takes no arguments"):
        call("disconnect", force=True)


def test_known_arguments_still_pass(fake_open, fake_transport):
    assert call("connect", connection="192.168.1.50", la_voltage=3.3)["connected"] is True


def test_server_reports_the_package_version_not_the_mcp_librarys():
    from importlib.metadata import version
    import embeddedci_mcp
    from embeddedci_mcp.server import mcp as server

    opts = server._mcp_server.create_initialization_options()
    assert opts.server_version == embeddedci_mcp.__version__ == version("embeddedci-mcp")
    assert opts.server_version != version("mcp")


def test_can_write_fault_corrupts_one_frame_and_removes_the_rule(connected):
    call("can_open", mode="internal")
    r = call("can_write", can_id=0x100, data=[1, 2, 3],
             fault={"action": "corrupt", "byte": 1, "xor": 0xFF})
    assert r["fault"]["action"] == "corrupt" and r["fault"]["applied"] == 1 and "remaining" not in r["fault"]
    add = [q for q in connected.requests if q["cmd"] == "can_fault" and "action" in q and not q.get("remove")][-1]
    assert add["id"] == 0x100 and add["count"] == 1 and add["byte"] == 1 and add["xor"] == 255
    assert connected.can_faults == []                          # removed after the write
    assert call("can_read", can_id=0x100, timeout_s=0.5)["frames"][0]["data"] == [1, 0xFD, 3]
    call("can_write", can_id=0x100, data=[1, 2, 3])            # no rule left: sent as it is
    assert call("can_read", can_id=0x100, timeout_s=0.5)["frames"][0]["data"] == [1, 2, 3]
    skipped = call("can_write", can_id=0x101, data=[9], fault={"action": "skip"})
    assert skipped["fault"]["applied"] == 1
    assert call("can_read", can_id=0x101, timeout_s=0.1)["matched"] is False
    call("can_close")


def test_can_respond_fault_stays_until_clear(connected):
    call("can_open", mode="internal")
    r = call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[0x50],
             fault={"action": "skip", "every": 2})
    assert r["rules"] == 1 and r["fault"] == {"action": "skip", "can_id": 0x7E8, "matched": 0, "applied": 0,
                                               "remaining": True}
    rule = connected.can_faults[0]
    assert rule["id"] == 0x7E8 and rule["left"] is None        # no limit for replies
    with pytest.raises(ToolError, match="no fault"):
        call("can_respond", clear=True, fault={"action": "skip"})
    assert call("can_respond", clear=True)["cleared"] is True
    assert connected.can_faults == []
    call("can_close")


def _refuse_can_fault(connected, monkeypatch, *, remove=False, clear=False, code="BP0999", spent=False):
    from embeddedci.benchpod.errors import firmware_error
    real = type(connected)._cmd_can_fault.__get__(connected)

    def refuse(req):
        if (remove and req.get("remove")) or (clear and req.get("clear")):
            if spent:
                connected.can_faults.clear()                    # the rule spent its count: gone, and "not found" on remove
            raise firmware_error("can_fault refused", cmd="can_fault", code=code, values={})
        return real(req)

    monkeypatch.setattr(connected, "_cmd_can_fault", refuse)


def test_can_write_fault_reports_a_rule_that_could_not_be_removed(connected, monkeypatch):
    call("can_open", mode="internal")
    _refuse_can_fault(connected, monkeypatch, remove=True)
    # a rule that is still on the pod after the failed removal: an error, not a success
    with pytest.raises(ToolError, match="may still be active"):
        call("can_write", can_id=0x100, data=[1], fault={"action": "corrupt", "count": 0})
    assert connected.can_faults                                 # it really is still there


def test_can_write_fault_ignores_a_failed_removal_of_a_spent_rule(connected, monkeypatch):
    call("can_open", mode="internal")
    _refuse_can_fault(connected, monkeypatch, remove=True, spent=True)
    r = call("can_write", can_id=0x100, data=[1], fault={"action": "skip", "count": 1})   # spent by the frame
    assert r["fault"]["action"] == "skip"


def test_can_respond_clear_only_ignores_an_old_firmware(connected, monkeypatch):
    call("can_open", mode="internal")
    _refuse_can_fault(connected, monkeypatch, clear=True, code="BP0002")     # unknown command: firmware before 4.1.0
    assert call("can_respond", clear=True)["cleared"] is True
    _refuse_can_fault(connected, monkeypatch, clear=True, code="BP0999")     # any other refusal is an error
    with pytest.raises(ToolError):
        call("can_respond", clear=True)


def test_can_respond_leaves_nothing_when_the_fault_rule_is_refused(connected, monkeypatch):
    call("can_open", mode="internal")
    from embeddedci.benchpod.errors import firmware_error
    real = type(connected)._cmd_can_fault.__get__(connected)

    def refuse(req):
        if "action" in req and not req.get("remove"):
            raise firmware_error("no room", cmd="can_fault", code="BP0999", values={})
        return real(req)

    monkeypatch.setattr(connected, "_cmd_can_fault", refuse)
    with pytest.raises(ToolError):
        call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[1], fault={"action": "skip"})
    assert connected.rules == 0                                  # no responder was installed


def test_can_respond_drops_the_fault_rule_when_the_responder_is_refused(connected, monkeypatch):
    call("can_open", mode="internal")
    from embeddedci.benchpod.errors import firmware_error

    def refuse(req):
        raise firmware_error("no room", cmd="can_respond", code="BP0999", values={})

    monkeypatch.setattr(connected, "_cmd_can_respond", refuse)
    with pytest.raises(ToolError):
        call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[1], fault={"action": "skip"})
    assert connected.can_faults == []                            # the fault rule was taken back


def test_can_write_names_both_failures_when_the_write_and_the_cleanup_fail(connected, monkeypatch):
    from embeddedci.benchpod.errors import firmware_error
    call("can_open", mode="internal")
    _refuse_can_fault(connected, monkeypatch, remove=True)
    monkeypatch.setattr(connected, "_cmd_can_write",
                        lambda req: (_ for _ in ()).throw(firmware_error("tx queue full", cmd="can_write", code="BP0999", values={})))
    with pytest.raises(ToolError, match=r"tx queue full.*may still be active"):
        call("can_write", can_id=0x100, data=[1], fault={"action": "corrupt", "count": 0})
    assert connected.can_faults


def test_can_respond_names_both_failures_when_the_responder_and_the_cleanup_fail(connected, monkeypatch):
    from embeddedci.benchpod.errors import firmware_error
    call("can_open", mode="internal")
    _refuse_can_fault(connected, monkeypatch, remove=True)
    monkeypatch.setattr(connected, "_cmd_can_respond",
                        lambda req: (_ for _ in ()).throw(firmware_error("no room", cmd="can_respond", code="BP0999", values={})))
    with pytest.raises(ToolError, match=r"no room.*may still be active"):
        call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[1], fault={"action": "skip"})
    assert connected.can_faults


def test_a_corrupt_fault_needs_a_byte_the_frame_has(connected):
    call("can_open", mode="internal")
    with pytest.raises(ToolError, match="past the end of data"):
        call("can_write", can_id=0x100, data=[1, 2], fault={"action": "corrupt", "byte": 2})
    with pytest.raises(ToolError, match="empty"):
        call("can_write", can_id=0x100, fault={"action": "corrupt"})
    with pytest.raises(ToolError, match="past the end of reply_data"):
        call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[1], fault={"action": "corrupt", "byte": 1})
    assert not getattr(connected, "can_faults", []) and connected.rules == 0           # nothing was installed
    call("can_write", can_id=0x100, data=[1, 2], fault={"action": "corrupt", "byte": 1})   # the last byte is fine


def test_can_write_refuses_a_temporary_rule_that_would_remove_the_users(connected):
    call("can_open", mode="internal")
    call("can_respond", match_id=0x7DF, reply_id=0x7E8, reply_data=[1], fault={"action": "skip"})
    with pytest.raises(ToolError, match="already on the pod"):
        call("can_write", can_id=0x7E8, data=[1], fault={"action": "skip"})
    assert len(connected.can_faults) == 1                       # the user's rule is still there
    call("can_write", can_id=0x7E8, data=[1], fault={"action": "corrupt"})     # another action: fine


def test_rf_requires_recent_sdk(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "embeddedci.rf", None)
    with pytest.raises(ToolError, match="upgrade embeddedci"):
        call("rf_status")


def test_rf_echo_only_writes_fixture_characteristic():
    with pytest.raises(ToolError, match="echo UUID"):
        call("rf_ble_echo", name="BP-Pi4", uuid="2a19", value_b64="YQ==")
    with pytest.raises(ToolError, match="echo bytes"):
        call("rf_ble_echo", name="BP-Pi4", uuid="8d1fa002-1832-4ea6-9eb2-17c7529025db", value_b64="")
