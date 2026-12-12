"""More of the SDK's words: ``+=``, chained comparisons, ``.voltage`` on an ADC read, ``supply=``."""

import importlib.util

import pytest

from embeddedci.benchpod.sequences.names import SequenceWordError, translate


needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")


def test_augmented_assignment_is_a_plain_assignment():
    out = translate("def f(bp):\n    n = 0\n    n += 1\n    n -= n\n    n *= (2 + n)\n")
    assert "n = n + 1" in out and "n = n - n" in out and "n = n * (2 + n)" in out
    assert out.count("\n") == 5                    # no line moved


def test_chained_comparison_reads_each_middle_operand_twice():
    out = translate("def f(bp):\n    v = 3\n    if 3.2 < v < 3.4:\n        pass\n")
    assert "(3.2 < v and v < 3.4)" in out
    with pytest.raises(SequenceWordError, match="middle"):
        translate("def f(bp):\n    if 1 < bp.adc_read('A') < 3:\n        pass\n")


def test_voltage_and_value_of_a_read_are_the_number():
    out = translate("def f(bp):\n    v = bp.adc_read('A')\n    w = bp.adc_read('B').value\n    check(v.voltage > 3.0, 'x')\n")
    assert "v.voltage" not in out and ".value" not in out and "check(v > 3.0" in out


def test_supply_is_the_rail_keyword():
    assert 'bp.power_on(rail="3v3")' in translate('def f(bp):\n    bp.power_on(supply="3v3")\n')


@needs_engine
def test_the_words_compile_on_the_pods_compiler():
    from embeddedci.benchpod.sequences import on_pod_source
    fn = on_pod_source('def f(bp):\n    n = 0\n    v = bp.adc_read("VBAT")\n    n += 1\n    assert 3.2 < v.voltage < 3.4\n')
    assert fn.compile().steps >= 1


@needs_engine
def test_a_misspelled_keyword_gets_a_suggestion_and_the_arguments():
    from embeddedci.benchpod.sequences import SequenceCompileError, on_pod_source
    fn = on_pod_source("def f(bp):\n    bp.gpio(3).pulse(widht=1)\n")
    with pytest.raises(SequenceCompileError) as e:
        fn.compile()
    assert e.value.fix == "did you mean `width`?"                      # the pod's compiler says it
    fn = on_pod_source("def f(bp):\n    bp.gpio(3).pulse(widht_us=1)\n")
    with pytest.raises(SequenceCompileError) as e:
        fn.compile()
    # the compiler lists the arguments; the SDK adds the closest by difflib
    assert e.value.fix == "did you mean `width`? its arguments: pin, width, count"
    assert "`widht_us`" in e.value.message


def test_keyword_hint_only_adds_to_an_argument_list():
    from embeddedci.benchpod.sequences.messages import keyword_hint
    msg = "bp.gpio.pulse has no argument `widht_us`"
    assert keyword_hint(msg, "its arguments: pin, width, count") == "did you mean `width`? its arguments: pin, width, count"
    assert keyword_hint("bp.gpio.pulse has no argument `w`", "its arguments: pin, width, count") == \
        "its arguments: pin, width, count"
    assert keyword_hint(msg, "did you mean `width`?") == "did you mean `width`?"
    assert keyword_hint("argument `rail` of power_on must be text", "") == ""


def test_max_misses_and_async_options():
    from embeddedci.benchpod import on_pod_source
    from embeddedci.benchpod.sequences import on_pod_source as ops
    fn = ops("def f(bp):\n    bp.gpio(3).high()\n", max_misses=2)
    assert "max_misses" in str(fn.faults["timing"])
    with pytest.raises(TypeError, match="unexpected keyword"):
        ops("def f(bp):\n    bp.gpio(3).high()\n", nope=1)
    ops("def f(bp):\n    bp.gpio(3).high()\n", async_=True)          # still accepted, not public
