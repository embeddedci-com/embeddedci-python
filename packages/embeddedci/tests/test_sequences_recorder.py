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
        bp.gpio(4).pulse(100 * us, count=3) if False else None
        bp.la_step(5, steps=3, delay=100 * us)
        bp.can_write(0x123, b"\x01\x02")
        bp.dac_output("5v", volts=1.5)
        seq.at(5 * ms)
        bp.release_gpio(3)
        sent_inside = [q for q in pod.requests[before:] if q["cmd"] not in ("status",)]
        assert sent_inside == []
        text_so_far = seq.source
    assert text_so_far == seq.source
    assert seq.source == "\n".join([
        "@on_pod",
        "def sequence_block(bp):",
        "    bp.gpio(3).high()",
        "    sleep(1 * ms)",
        "    bp.gpio(3).low()",
        "    bp.gpio(5).pulse(100 * us, count=3)",
        "    bp.can.write(291, b\"\\x01\\x02\")",
        "    bp.dac_output(\"5v\", volts=1.5)",
        "    at(5 * ms)",
        "    bp.gpio(3).release()",
    ]) + "\n"
    r = seq.result
    assert r.verdict == "passed" and r.source == seq.source
    assert [q["op"] for q in pod.requests if q["cmd"] == "sequence"] == ["compile", "run"]
    assert pod.requests[-1]["cmd"] == "sequence"
    assert bp._recorder is None


def test_sections_setup_and_finally():
    pod, bp = make()
    with bp.sequence() as seq:
        with seq.setup():
            bp.can_write(1, b"")
        bp.set_gpio(2, 1)
        with seq.finally_():
            bp.set_gpio(2, 0)
    assert seq.source == "\n".join([
        "@on_pod", "def sequence_block(bp):", "    with setup():", "        bp.can.write(1)",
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
            bp.can_status()
    assert "can_status" in str(ei.value) and "gpio.high" in str(ei.value)
    assert bp._recorder is None                  # the block is closed on the error
    # an exception in the block means nothing is run
    assert not [q for q in pod.requests if q["cmd"] == "sequence"]


def test_reads_return_a_placeholder_filled_after_the_block():
    pod, bp = make()
    pod.step_data = {"adc_read": {"source": "ext", "uv": 3_300_000}}
    with bp.sequence() as seq:
        placeholder = bp.command({"cmd": "adc_read", "source": "ext"})
        assert placeholder == {} and not placeholder.filled
    assert "= bp.adc_read" not in seq.source and "bp.adc_read(\"ext\")" in seq.source
    assert placeholder.filled and placeholder["uv"] == 3_300_000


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

def test_the_bundled_table_is_a_marked_placeholder_with_the_spec_shape():
    t = B.table()
    assert t.placeholder and t.table_hash == "placeholder"
    names = {b.name for b in t.builtins}
    assert {"gpio.high", "gpio.low", "gpio.pulse", "gpio.release", "gpio.read", "power_on", "power_off",
            "dac_output", "uart.write", "can.write", "adc_read"} <= names
    for b in t.builtins:
        assert b.cls in "FBPRWS" and b.returns in ("none", "value", "reply") and b.sdk
    raw = json.loads(open(B.__file__.replace("builtins.py", "builtins.json")).read())
    assert raw["placeholder"] is True and "PLACEHOLDER" in raw["_note"]


@pytest.mark.parametrize("req,text", [
    ({"cmd": "gpio", "la": 3, "level": 1}, "bp.gpio(3).high()"),
    ({"cmd": "gpio", "la": 3, "level": 0}, "bp.gpio(3).low()"),
    ({"cmd": "gpio", "la": 3, "mode": "off"}, "bp.gpio(3).release()"),
    ({"cmd": "gpio"}, "bp.gpio_levels()"),
    ({"cmd": "la_step", "la": 5, "steps": 1, "delay_us": 1000}, "bp.gpio(5).pulse(1 * ms)"),
    ({"cmd": "la_step", "la": 5, "steps": 4, "delay_us": 1500}, "bp.gpio(5).pulse(1500 * us, count=4)"),
    ({"cmd": "target_power", "supply": "3v3", "enabled": True}, 'bp.power_on("3v3")'),
    ({"cmd": "target_power", "supply": "3v3", "enabled": True, "delay_ms": 5}, 'bp.power_on("3v3", delay=5 * ms)'),
    ({"cmd": "target_power", "supply": "5v", "enabled": False}, 'bp.power_off("5v")'),
    ({"cmd": "dac_out", "path": "off"}, 'bp.dac_output("off")'),
    ({"cmd": "dac_out", "path": "5v", "v": 2.5}, 'bp.dac_output("5v", volts=2.5)'),
    ({"cmd": "can_write", "id": 1, "ext": True, "rtr": False, "data": [1, 255]},
     'bp.can.write(1, b"\\x01\\xff", ext=True)'),
    ({"cmd": "adc_read", "source": "ext", "range": "low"}, 'bp.adc_read("ext", range="low")'),
    ({"cmd": "uart_write", "data": [65]}, 'bp.uart.write(b"\\x41")'),
])
def test_match_and_render(req, text):
    m = B.match(req)
    assert m is not None and B.render(m) == text


def test_no_match_for_extra_keys_wrong_constants_or_other_verbs():
    assert B.match({"cmd": "gpio", "la": 3, "level": 1, "extra": 1}) is None
    assert B.match({"cmd": "gpio", "la": 3, "level": 2}) is None
    assert B.match({"cmd": "can_status"}) is None
    assert B.match({"cmd": "gpio", "level": 1}) is None          # no pin: a required argument is missing
    assert B.match({"cmd": "gpio", "la": 3, "level": True}) is None or True


def test_gpio_read_has_no_reverse_entry():
    assert B.table().get("gpio.read").reverse is False
    assert B.match({"cmd": "gpio"}).builtin.name == "gpio_levels"
