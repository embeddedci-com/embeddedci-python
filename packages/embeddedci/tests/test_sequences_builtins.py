"""The built-in table (``sequences/builtins.json``): SDK request <-> sequence text, used by timeline mode."""

from __future__ import annotations

import json

import pytest

from embeddedci.benchpod.sequences import builtins as B


# -- the table -------------------------------------------------------------------------------

def test_the_bundled_table_is_the_firmwares_generated_one():
    t = B.table()
    assert t.table_hash.startswith("0x") and len(t.builtins) >= 40
    names = {b.name for b in t.builtins}
    assert {"gpio.high", "gpio.low", "gpio.pulse", "gpio.release", "gpio.read", "power_on", "power_off",
            "dac_output", "can.write", "adc_read", "spi.xfer", "i2c.write_read"} <= names
    for b in t.builtins:
        assert b.cls in "FBPRWS" and b.returns in ("none", "value", "reply") and b.sdk
        assert (b.returns == "value") == bool(b.value_key)
    raw = json.loads(open(B.__file__.replace("builtins.py", "builtins.json")).read())
    assert "placeholder" not in raw and raw["schema"] == 1
    assert {n["name"] for n in t.not_available} >= {"flash", "open_uart", "capture_adc"}
    assert B.table().get("adc_read").value_scale == 0.001


#: SDK request -> sequence text, for the table's tests here and the real compiler's in test_sequences_engine.
REQUESTS = [
    ({"cmd": "gpio", "la": 3, "mode": "output", "level": 1}, "bp.gpio(3).high()"),
    ({"cmd": "gpio", "la": 3, "mode": "output", "level": 0}, "bp.gpio(3).low()"),
    ({"cmd": "gpio", "la": 3, "mode": "open_drain", "level": 1}, "bp.gpio(3).open_drain()"),
    ({"cmd": "gpio", "la": 3, "mode": "open_drain", "level": 0}, "bp.gpio(3).open_drain(0)"),
    ({"cmd": "gpio", "la": 3, "mode": "off"}, "bp.gpio(3).release()"),
    ({"cmd": "gpio", "la": 3, "mode": "input"}, "bp.gpio(3).input()"),
    ({"cmd": "la_step", "la": 5, "steps": 1, "delay_us": 1000}, "bp.gpio(5).pulse(1 * ms)"),
    ({"cmd": "la_step", "la": 5, "steps": 4, "delay_us": 1500}, "bp.gpio(5).pulse(1500 * us, 4)"),
    ({"cmd": "la_step", "la": 5, "steps": 4, "delay_us": 1500, "dir_la": 6, "direction": 1},
     "bp.la_step(5, 4, 1500 * us, 6, 1)"),
    ({"cmd": "gpio", "la": 4, "trigger": True, "pulse_us": 10, "polarity": "high"}, "bp.trigger_out(4, 10 * us)"),
    ({"cmd": "gpio", "la": 4, "trigger": True, "polarity": "high"}, "bp.trigger_out(4)"),
    ({"cmd": "gpio", "la": 4, "trigger": True, "polarity": "low", "pulse_us": 2}, 'bp.trigger_out(4, 2 * us, "low")'),
    ({"cmd": "gpio", "la": 4, "trigger": True, "polarity": "high", "level": 1}, "bp.trigger_out(4, level=1)"),
    ({"cmd": "la_pull", "la": 3, "pull": "up"}, 'bp.pull(3, "up")'),
    ({"cmd": "la_voltage", "mv": 3300}, "bp.set_la_voltage(3.3)"),
    ({"cmd": "target_power", "supply": "3v3", "enabled": True}, 'bp.power_on("3v3")'),
    ({"cmd": "target_power", "supply": "3v3", "enabled": True, "delay_ms": 5}, 'bp.power_on("3v3", 5 * ms)'),
    ({"cmd": "target_power", "supply": "5v", "enabled": False}, 'bp.power_off("5v")'),
    ({"cmd": "nrst", "pulse_ms": 100}, "bp.reset_target()"),
    ({"cmd": "nrst", "pulse_ms": 20}, "bp.reset_target(20 * ms)"),
    ({"cmd": "nrst", "assert": True}, "bp.set_reset(True)"),
    ({"cmd": "dac_out", "path": "off"}, 'bp.dac_output("off")'),
    ({"cmd": "dac_out", "path": "5v", "v": 2.5}, 'bp.dac_output("5v", 2.5)'),
    ({"cmd": "current_out", "ua": 4000}, "bp.current_out(0.004)"),
    ({"cmd": "can_write", "id": 1, "ext": True, "rtr": False, "data": [1, 255]},
     'bp.can.write(1, b"\\x01\\xff", ext=True)'),
    ({"cmd": "can_write", "id": 1, "ext": False, "rtr": True}, "bp.can.write(1, rtr=True)"),
    ({"cmd": "can_respond", "clear": True}, "bp.can.respond_clear()"),
    ({"cmd": "adc_read", "source": "ext", "range": "low"}, 'bp.adc_read(range="low")'),
    ({"cmd": "adc_read", "source": "cal1"}, 'bp.adc_read("cal1")'),
    ({"cmd": "spi_xfer", "tx": "AQL_", "cs": "release"}, 'bp.spi.xfer(b"\\x01\\x02\\xff")'),
    ({"cmd": "i2c_xfer", "addr": 80, "write": [1, 2]}, 'bp.i2c.write(80, b"\\x01\\x02")'),
    ({"cmd": "i2c_xfer", "addr": 80, "read": 4}, "bp.i2c.read(80, 4)"),
    ({"cmd": "i2c_xfer", "addr": 80, "write": [1], "read": 4}, 'bp.i2c.write_read(80, b"\\x01", 4)'),
    ({"cmd": "sensor_fault", "instance": "t1", "type": "nack", "duration_s": 2}, 'bp.sensor.fault("t1", "nack", 2)'),
]


@pytest.mark.parametrize("req,text", REQUESTS)
def test_match_and_render(req, text):
    m = B.match(req)
    assert m is not None and B.render(m) == text


def test_no_match_for_extra_keys_wrong_constants_or_other_verbs():
    assert B.match({"cmd": "gpio", "la": 3, "mode": "output", "level": 1, "extra": 1}) is None
    assert B.match({"cmd": "gpio", "la": 3, "mode": "output", "level": True}) is None
    assert B.match({"cmd": "gpio", "la": 3, "mode": "bidi"}) is None
    assert B.match({"cmd": "can_frobnicate"}) is None
    assert B.match({"cmd": "gpio", "mode": "output", "level": 1}) is None      # no pin: a required argument is missing
    assert B.match({"cmd": "i2c_xfer", "addr": 80}) is None                   # neither write nor read
    assert B.match({"cmd": "la_step", "la": 5, "steps": 1, "delay_us": "x"}) is None


def test_gpio_read_cannot_be_recovered_from_a_request():
    """gpio.read takes a pin only to pick a bit of the reply: the request has no member for it."""
    assert B.table().get("gpio.read").value_bit == "pin"
    assert B.match({"cmd": "gpio"}) is None
