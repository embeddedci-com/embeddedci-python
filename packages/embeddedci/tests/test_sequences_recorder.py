"""``with bp.sequence()``: recording SDK calls, the emitted text, running it, the built-in table."""

from __future__ import annotations

import json
import traceback

import pytest

from embeddedci.benchpod import BenchPod, SequenceFaultError, SequenceRecordError, ms, us
from embeddedci.benchpod.sequences import builtins as B
from seq_fake import SeqPod


def make(**kw):
    pod = SeqPod(**kw)
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


def test_records_instead_of_sending_and_emits_the_text():
    pod, bp = make()
    before = len(pod.requests)
    with bp.sequence() as seq:
        bp.set_gpio(3, 1)
        seq.sleep(1 * ms)
        bp.set_gpio(3, 0)
        bp.la_step(5, steps=3, delay=100 * us)
        bp.can_write(0x123, b"\x01\x02")
        bp.dac_output("5v", volts=1.5)
        seq.at(5 * ms)
        bp.release_gpio(3)
        sent_inside = [q for q in pod.requests[before:] if q["cmd"] not in ("status", "la_pins")]
        assert sent_inside == []
        text_so_far = seq.source
    assert text_so_far == seq.source
    assert seq.source == "\n".join([
        "@on_pod",
        "def sequence_block(bp):",
        "    bp.gpio(3).high()",
        "    sleep(1 * ms)",
        "    bp.gpio(3).low()",
        "    bp.gpio(5).pulse(100 * us, 3)",
        "    bp.can.write(291, b\"\\x01\\x02\")",
        "    bp.dac_output(\"5v\", 1.5)",
        "    at(5 * ms)",
        "    bp.gpio(3).release()",
    ]) + "\n"
    r = seq.result
    assert r.verdict == "passed" and r.source == seq.source
    assert [q["op"] for q in pod.requests if q["cmd"] == "sequence"][:2] == ["compile", "run"]
    assert pod.requests[-1]["cmd"] == "sequence"
    assert bp._recorder is None


def test_a_pin_claim_and_its_levels_are_one_call_each():
    """The SDK claims a pin (mode, level 0) and sets levels later; a sequence call has both."""
    pod, bp = make()
    pod.pin_modes = {7: "open_drain"}
    with bp.sequence() as seq:
        pin = bp.gpio(3)                  # claim: output, starts low
        pin.high()
        bp.gpio(4, "open_drain")          # claim: starts released
        bp.gpio(5, "output", level=1)
        bp.gpio(6, "input")
        bp.set_gpio(7, 0)                 # claimed before the block: the pod says open drain
        bp.gpio_pins([8, 9])              # a group: one call per pin
    assert seq.source.splitlines()[2:] == [
        "    bp.gpio(3).low()", "    bp.gpio(3).high()", "    bp.gpio(4).open_drain()", "    bp.gpio(5).high()",
        "    bp.gpio(6).input()", "    bp.gpio(7).open_drain(0)", "    bp.gpio(8).low()", "    bp.gpio(9).low()"]
    assert any(q["cmd"] == "la_pins" for q in pod.requests)      # the one read the recorder lets through
    pod2, bp2 = make()
    pod2.pin_modes = {2: "input"}
    with pytest.raises(SequenceRecordError, match="push-pull or an open-drain"):
        with bp2.sequence():
            bp2.set_gpio(2, 1)


def test_sections_setup_and_finally():
    pod, bp = make()
    with bp.sequence() as seq:
        with seq.setup():
            bp.can_write(1, b"")
        bp.set_gpio(2, 1)
        with seq.finally_():
            bp.set_gpio(2, 0)
    assert seq.source == "\n".join([
        "@on_pod", "def sequence_block(bp):", "    with setup():", "        bp.can.write(1, b\"\")",
        "    try:", "        bp.gpio(2).high()", "    finally:", "        bp.gpio(2).low()"]) + "\n"
    secs = [s.section for s in seq.result.steps]
    assert secs == ["setup", "body", "finally"]
    with bp.sequence() as only_finally:
        with only_finally.finally_():
            bp.set_gpio(2, 0)
    assert "    try:\n        pass\n    finally:\n" in only_finally.source
    with bp.sequence() as empty:
        pass
    assert empty.source.endswith("    pass\n") and empty.result.verdict == "passed"


def test_unknown_command_raises_with_a_hint():
    pod, bp = make()
    with pytest.raises(SequenceRecordError, match="not a sequence command.*@on_pod") as ei:
        with bp.sequence():
            bp.can_status.__self__.command({"cmd": "can_frobnicate"})
    assert "can_frobnicate" in str(ei.value) and "gpio.high" in str(ei.value)
    assert bp._recorder is None                  # the block is closed on the error
    # an exception in the block means nothing is run
    assert not [q for q in pod.requests if q["cmd"] == "sequence"]
    with pytest.raises(SequenceRecordError, match="names its pin"):
        with bp.sequence():
            bp.pin_levels()                      # a bare gpio read has no pin to record


def test_reads_return_a_placeholder_filled_after_the_block():
    pod, bp = make()
    pod.step_data = {"adc_read": {"value": 3.3}}
    with bp.sequence() as seq:
        placeholder = bp.command({"cmd": "adc_read", "source": "ext"})
        assert placeholder == {} and not placeholder.filled
    assert "= bp.adc_read" not in seq.source and "bp.adc_read()" in seq.source
    assert placeholder.filled and placeholder["value"] == 3.3


def test_nested_blocks_and_other_threads():
    import threading

    pod, bp = make()
    other = []
    with bp.sequence():
        t = threading.Thread(target=lambda: other.append(bp.command({"cmd": "ping_other"})))
        t.start()
        t.join()
        with pytest.raises(SequenceRecordError, match="already open"):
            with bp.sequence():
                pass
    assert other == [{}]                         # another thread's command was sent, not recorded
    assert {"cmd": "ping_other"} in pod.requests


def test_faults_option_and_step_faults_and_line_mapping():
    pod, bp = make()
    pod.inject = [{"cat": "bus", "line": 4, "step": 1, "message": "NACK"}]
    with pytest.raises(SequenceFaultError) as ei:
        with bp.sequence() as seq:
            bp.set_gpio(1, 1)
            bp.can_write(1, b"")                    # generated line 4: the recorded call is here
    last = traceback.extract_tb(ei.value.__traceback__)[-1]
    assert last.filename == __file__ and "bp.can_write(1" in (last.line or "")
    pod.status_override = "done"
    with bp.sequence() as seq:
        bp.set_gpio(1, 1)
        with seq.step_faults(bus="ignore"):
            bp.can_write(1, b"")
    assert seq.result.faults[0].level == "step" and seq.result.faults[0].action == "ignore"
    with pytest.warns(Warning, match="NACK"):
        with bp.sequence(faults={"bus": "warn"}, timeout=5.0) as seq2:
            bp.set_gpio(1, 1)
            bp.can_write(1, b"")
    assert seq2.result.faults[0].level == "function"
    assert [q for q in pod.requests if q.get("op") == "run"][-1]["timeout_s"] == 5.0
    with pytest.raises(ValueError):
        bp.sequence(faults={"x": "fail"})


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
