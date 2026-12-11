"""The wiring profile: the `wiring` / `set_wiring` tools, the resource, and the tools whose
channel, baud, supply and SWD arguments now default to the profile."""

from __future__ import annotations

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from embeddedci.benchpod import Signal, Wiring

from embeddedci_mcp.server import mcp, wiring_resource
from embeddedci_mcp.session import SESSION

from conftest import call

BENCH = {"efuse": 2, "uart_rx": 7, "uart_tx": 8, "uart_baud": 9600, "i2c_sda": 3, "i2c_scl": 4,
         "i2c_addr": "0x77", "swd_swclk": 9, "swd_swdio": 10, "swd_nreset": True,
         "swd_target": "target/stm32f4x.cfg",
         "signals": [{"name": "READY", "la": 6, "direction": "input", "active_low": True,
                      "description": "high when the DUT finished"}]}


def _set(profile=None):
    """Give the connected pod a wiring profile without going through the server API."""
    SESSION.require().wiring = Wiring.from_dict(BENCH if profile is None else profile)


# -- the wiring tool ------------------------------------------------------------------

def test_wiring_reports_the_effective_profile_and_pin_table(connected):
    _set()
    result = call("wiring")
    assert result["efuse"] == 2 and result["uart_baud"] == 9600 and result["i2c_address"] == 0x77
    assert result["swd_nreset"] is True and result["swd_target"] == "target/stm32f4x.cfg"
    assert [p["la"] for p in result["pins"]] == list(range(1, 15))
    by_la = {p["la"]: p for p in result["pins"]}
    assert by_la[7]["wired_to"] == "uart_rx" and by_la[7]["pull"] == "10k down"
    assert by_la[6]["wired_to"] == "READY" and by_la[12]["wired_to"] is None
    assert by_la[12]["pull"] is None  # LA9-LA14 have no bias resistor
    assert result["signals"][0]["name"] == "READY" and result["signals"][0]["active_low"] is True
    assert result["profile"]["uart_rx"] == 7 and result["saved"] is False


def test_wiring_reports_risky_wiring_as_warnings(connected):
    _set()
    # uart_rx on LA7 (a pull-DOWN channel) and i2c on LA3/LA4 are allowed but worth saying.
    assert any("uart_rx is on LA7" in w for w in call("wiring")["warnings"])


def test_wiring_defaults_when_the_bench_has_no_profile(connected):
    result = call("wiring")
    assert result["source"] == "preset" and result["efuse"] == 1   # the test bench: the reference preset
    assert {p["la"]: p["wired_to"] for p in result["pins"]}[5] == "uart_rx"


# -- set_wiring -----------------------------------------------------------------------

def test_set_wiring_applies_the_profile_to_the_session(connected):
    result = call("set_wiring", profile=BENCH)
    assert result["efuse"] == 2 and result["saved"] is False
    assert SESSION.require().wiring.uart_rx == 7
    call("power_on")
    assert ("target_power", 2, True, 0) in connected.calls  # the new rail is in force


def test_set_wiring_rejects_an_invalid_profile(connected):
    with pytest.raises(ToolError, match="invalid argument"):
        call("set_wiring", profile={"uart_rx": 4, "uart_tx": 4})  # both roles on LA4
    with pytest.raises(ToolError, match="unknown key"):
        call("set_wiring", profile={"uart_rxx": 4})
    assert SESSION.require().wiring.source == "preset"  # nothing changed


# -- pin 21 from the DUT (vref) --------------------------------------------------------
# New SDK code: the mcp-min-sdk job runs these against the oldest SDK the pin allows, which has no
# Wiring.vref, so they skip there until the pin is raised in the release.
needs_vref = pytest.mark.skipif("vref" not in Wiring.__dataclass_fields__,
                                reason="needs an embeddedci with Wiring.vref")

def _v4(connected):
    connected.vref_pod = True
    connected.features_rev = 28
    SESSION.require().refresh_capabilities()


@needs_vref
def test_set_wiring_takes_vref_dut_and_reports_it(connected):
    result = call("set_wiring", profile={"la_mv": 3300, "vref": "dut"})
    assert result["vref"] == "dut" and result["profile"]["vref"] == "dut"
    assert call("wiring")["vref"] == "dut"
    result = call("set_wiring", profile={"la_mv": 3300})
    assert result["vref"] is None and "vref" not in result["profile"]


@needs_vref
def test_set_wiring_rejects_a_bad_vref(connected):
    with pytest.raises(ToolError, match="vref must be"):
        call("set_wiring", profile={"la_mv": 3300, "vref": "bank"})
    with pytest.raises(ToolError, match="does not go with la_mv 5000"):
        call("set_wiring", profile={"la_mv": 5000, "vref": "dut"})


@needs_vref
def test_a_vref_change_is_never_autosaved(connected, monkeypatch):
    saved = []
    monkeypatch.setattr(SESSION, "wiring_autosave", True)
    pod = SESSION.require()
    monkeypatch.setattr(type(pod), "save_wiring", lambda self, *a, **k: saved.append(1))
    result = call("set_wiring", profile={"la_mv": 3300, "vref": "dut"})
    assert not saved and "not autosaved" in (result.get("hint") or "")


@needs_vref
def test_set_la_voltage_tool_takes_vref(connected):
    _v4(connected)
    r = call("set_la_voltage", la_voltage=3.3, vref="dut")
    assert r["vref_out"]["source"] == "dut" and r["vref_out"]["setting"] == 0 and r["vref_out"]["up"] is True
    assert connected.vref_dut
    r = call("set_la_voltage", vref="pod")
    assert r["vref_out"]["source"] == "bank" and not connected.vref_dut
    with pytest.raises(ToolError):
        call("set_la_voltage", vref="bank")


@needs_vref
def test_power_on_applies_the_profile_vref(connected):
    _v4(connected)
    call("set_wiring", profile={"la_mv": 3300, "vref": "dut", "supply": "5v"})
    call("power_on")
    assert connected.vref_dut
    call("set_wiring", profile={"la_mv": 3300, "supply": "5v"})
    call("power_on")
    assert not connected.vref_dut


def test_set_wiring_save_needs_a_cloud_device(connected):
    with pytest.raises(ToolError, match="newer firmware"):
        call("set_wiring", profile=BENCH, save=True)


def test_set_wiring_save_stores_it_on_the_server(connected, monkeypatch):
    saved = {}
    monkeypatch.setattr(SESSION.require(), "save_wiring", lambda *a: saved.setdefault("hit", True))
    assert call("set_wiring", profile=BENCH, save=True)["saved"] is True
    assert saved == {"hit": True}


# -- the benchpod://wiring resource ------------------------------------------------------

def test_wiring_resource_is_static_without_a_connection():
    text = wiring_resource()
    assert "BenchPod wiring reference" in text and "this bench" not in text.lower()


def test_wiring_resource_shows_the_connected_profile_first(connected):
    _set()
    text = wiring_resource()
    assert text.index("This bench's wiring profile") < text.index("BenchPod wiring reference")
    assert "LA7   uart_rx" in text and "supply external" in text


def test_wiring_resource_is_registered():
    import anyio

    uris = {str(r.uri) for r in anyio.run(mcp.list_resources)}
    assert "benchpod://wiring" in uris


# -- arguments that now default to the profile ---------------------------------------------

def test_uart_tools_take_channels_and_baud_from_the_profile(connected):
    _set()
    result = call("uart_open")
    assert result == {"open": True, "rx": 7, "tx": 8, "baud": 9600, "parity": "none", "stop_bits": 1,
                      "half_duplex": False, "port": None, "dtr": None, "rts": None}
    call("uart_close")
    call("capture_uart", duration_s=0.2)
    assert connected.uart_links[-1] is not None
    call("power_cycle_and_capture", delay_s=0.1, duration_s=0.3, off_settle_s=0)
    assert [c for c in connected.calls if c[0] == "target_power"][-2:] == [
        ("target_power", 2, False, 0), ("target_power", 2, True, 100)]  # the profile's rail


def test_channel_arguments_accept_wiring_names(connected):
    _set()
    assert call("uart_open", rx="READY", tx=8)["rx"] == 6
    with pytest.raises(ToolError, match="not a signal or role"):
        call("uart_open", rx="NOPE", tx=8)


def test_power_tools_report_the_resolved_rail(connected):
    _set()
    assert call("power_on")["efuse"] == 2
    assert call("power_off", efuse=1)["efuse"] == 1  # an explicit rail still wins


def test_sensor_start_takes_the_profile_channels(connected):
    _set()
    call("sensor_start", definition="bmp280")
    start = [r for r in connected.requests if r["cmd"] == "sensor_start"][-1]
    assert start["pins"] == {"sda": 3, "scl": 4} and "address" not in start


def test_flash_takes_the_profile_pins_target_and_reset(connected, monkeypatch):
    from embeddedci.benchpod.flash import FlashResult

    seen = {}

    def fake_flash(**kwargs):
        seen.update(kwargs)
        return FlashResult(ok=True, returncode=0, stdout="", stderr="")

    _set()
    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    assert call("flash", file="a.elf")["ok"] is True
    assert seen["swclk"] == 9 and seen["swdio"] == 10 and seen["nreset"] is True
    assert seen["target"] == "target/stm32f4x.cfg"


def test_an_unwired_role_says_so(connected):
    _set({"uart_rx": None, "uart_tx": 4})
    with pytest.raises(ToolError, match="the wiring profile has no uart_rx"):
        call("uart_open")


def test_signals_reach_gpio_and_trigger_arguments(connected):
    SESSION.require().wiring = Wiring(signals=[Signal("TRIGGER", 9, direction="output")])
    assert call("gpio_mode", la=["TRIGGER"])["pins"][0]["la"] == 9
    assert call("capture_la", samples=64, sample_rate_hz=1e6,
                trigger_la="TRIGGER")["trigger"] == "LA9 rising"


def test_set_wiring_takes_back_what_wiring_returned(connected):
    # The server keeps loop_input_* and loop_output_* in the profile: an agent that reads the
    # profile, changes one value and writes it back must not be refused, or lose them.
    stored = {"swd_target": "", "loop_input_unit": "mA", "loop_output_enabled": True, "loop_output_max_v": 3.3}
    SESSION.require().wiring = Wiring.from_dict(stored, strict=False)
    profile = call("wiring")["profile"]
    result = call("set_wiring", profile={**profile, "swd_target": "target/stm32f4x.cfg"})
    assert result["swd_target"] == "target/stm32f4x.cfg"
    assert SESSION.require().wiring.extra["loop_output_max_v"] == 3.3


def test_wiring_draws_the_profile_on_the_pods_header(connected, monkeypatch):
    from embeddedci_mcp import server
    if server.header_map is None:
        pytest.skip("embeddedci < 3.0.2 has no header_map")
    _set()
    pod = SESSION.require()
    monkeypatch.setattr(type(pod), "board_header", lambda self: "front")
    result = call("wiring")
    assert result["board_header"] == "front"
    assert result["header_map"].startswith("Front connector (2x13)")
    assert "pin 7 (LA7, UART RX) -> board TX" in result["header_map"]
    monkeypatch.setattr(type(pod), "board_header", lambda self: None)
    result = call("wiring")
    assert result["board_header"] is None and "both are shown" in result["header_map"]


JTAG_PROFILE = {"jtag_tck": 3, "jtag_tms": 4, "jtag_tdi": 5, "jtag_tdo": 6, "jtag_trst": 7}
# The wiring fields are validated by the SDK: the mcp-min-sdk job runs these against the oldest
# SDK the MCP supports, which may predate them.
needs_jtag_sdk = pytest.mark.skipif(not hasattr(Wiring, "jtag_tck"),
                                    reason="the installed embeddedci SDK has no jtag_* wiring fields")
needs_debug_port_sdk = pytest.mark.skipif(not hasattr(Wiring, "debug_port"),
                                          reason="the installed embeddedci SDK has no debug_port wiring field")


@needs_jtag_sdk
def test_set_wiring_takes_and_returns_the_jtag_fields(connected):
    result = call("set_wiring", profile={"version": 2, "la_mv": 3300, **JTAG_PROFILE})
    for key, la in JTAG_PROFILE.items():
        assert result["profile"][key] == la
    assert {p["la"]: p["wired_to"] for p in result["pins"]}[5] == "jtag_tdi"
    assert SESSION.require().wiring.jtag_tdo == 6


@needs_jtag_sdk
def test_set_wiring_validates_the_jtag_fields(connected):
    with pytest.raises(ToolError, match="jtag_tck must be an LA channel 1..14"):
        call("set_wiring", profile={"version": 2, "jtag_tck": 15})
    with pytest.raises(ToolError, match="LA3 is used by both jtag_tck and jtag_tdi"):
        call("set_wiring", profile={"version": 2, "jtag_tck": 3, "jtag_tdi": 3})
    # TCK/TMS may share the SWD pins
    call("set_wiring", profile={"version": 2, "swd_swclk": 11, "swd_swdio": 12, "jtag_tck": 11,
                                "jtag_tms": 12, "jtag_tdi": 5, "jtag_tdo": 6})


def test_flash_passes_jtag_pins_and_leaves_the_choice_to_the_sdk(connected, monkeypatch):
    from embeddedci.benchpod.flash import FlashResult

    seen = {}

    def fake_flash(*, swclk=None, swdio=None, tck=None, tms=None, tdi=None, tdo=None, trst=None,
                   **kwargs):
        seen.update(swclk=swclk, swdio=swdio, tck=tck, tms=tms, tdi=tdi, tdo=tdo, trst=trst, **kwargs)
        return FlashResult(ok=True, returncode=0, stdout="", stderr="")

    _set()
    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    assert call("flash", file="a.elf", target="target/riscv.cfg", tck=3, tms=4, tdi=5, tdo=6,
                trst=7)["ok"] is True
    assert (seen["tck"], seen["tms"], seen["tdi"], seen["tdo"], seen["trst"]) == (3, 4, 5, 6, 7)
    # nothing passed: the SDK reads the profile (the tool does not pick a port)
    seen.clear()
    call("flash", file="a.elf")
    assert seen["swclk"] is None and seen["tck"] is None and "transport" not in seen


def test_flash_jtag_pins_need_a_new_sdk(connected, monkeypatch):
    def old_flash(**kwargs):
        raise AssertionError("not reached")

    _set()
    monkeypatch.setattr(SESSION.require(), "flash", old_flash)
    with pytest.raises(ToolError, match="JTAG needs a newer embeddedci SDK"):
        call("flash", file="a.elf", tck=3, tms=4, tdi=5, tdo=6)


@needs_debug_port_sdk
def test_set_wiring_takes_and_shows_debug_port(connected):
    assert call("set_wiring", profile={"version": 2, "la_mv": 3300})["debug_port"] is None
    result = call("set_wiring", profile={"version": 2, "la_mv": 3300, "debug_port": "jtag"})
    assert result["debug_port"] == "jtag" and result["profile"]["debug_port"] == "jtag"
    assert SESSION.require().wiring.debug_port == "jtag"
    assert call("wiring")["debug_port"] == "jtag"


@needs_debug_port_sdk
def test_set_wiring_validates_debug_port(connected):
    with pytest.raises(ToolError, match="debug_port must be 'swd' or 'jtag'"):
        call("set_wiring", profile={"version": 2, "debug_port": "usb"})


@needs_debug_port_sdk
def test_flash_adds_no_argument_for_debug_port(connected, monkeypatch):
    from embeddedci.benchpod.flash import FlashResult

    seen = {}

    def fake_flash(**kwargs):
        seen.update(kwargs)
        return FlashResult(ok=True, returncode=0, stdout="", stderr="")

    _set({**BENCH, "debug_port": "jtag"})
    monkeypatch.setattr(SESSION.require(), "flash", fake_flash)
    assert call("flash", file="a.elf")["ok"] is True
    assert "debug_port" not in seen and "port" not in seen and "transport" not in seen
    assert "flash" in mcp._tool_manager._tools
    desc = mcp._tool_manager._tools["flash"].description
    assert "debug_port" in desc


def test_power_on_with_a_profile_uses_that_profiles_supply(connected, monkeypatch):
    # The connection starts on the preset (the pod's 5 V); the stored profile powers from external.
    pod = SESSION.require()
    stored = Wiring.from_dict(BENCH)

    def load_wiring(name=None):
        assert name == "bench"
        pod.wiring = stored
        return stored

    monkeypatch.setattr(pod, "load_wiring", load_wiring)
    result = call("power_on", wiring_profile="bench")
    assert result["efuse"] == 2
    assert [c for c in connected.calls if c[0] == "target_power"][-1] == ("target_power", 2, True, 0)
    assert pod.wiring is stored


def test_power_on_with_a_profile_when_the_current_one_has_no_supply(connected, monkeypatch):
    pod = SESSION.require()
    pod.wiring = Wiring.from_dict({"uart_rx": 7, "uart_tx": 8})   # no supply
    stored = Wiring.from_dict(BENCH)

    def load_wiring(name=None):
        pod.wiring = stored
        return stored

    monkeypatch.setattr(pod, "load_wiring", load_wiring)
    assert call("power_on", wiring_profile="bench")["efuse"] == 2
