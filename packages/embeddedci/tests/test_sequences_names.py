"""The SDK's words on top of the pod's compiler: prepare, tasks that wait by default, assert."""

from __future__ import annotations

import pytest

from embeddedci.benchpod import SequenceCompileError, on_pod_source, prepare
from embeddedci.benchpod.sequences.names import SequenceWordError, translate


def test_prepare_is_harmless_outside_a_sequence():
    with prepare():                       # a test module can call it (pytest 7 calls a module-level `setup`)
        pass


def test_the_old_setup_name_says_what_to_write_instead():
    from embeddedci.benchpod import setup           # imports, so the error is a hint and not an ImportError
    import embeddedci.benchpod as bp_mod
    assert "setup" not in bp_mod.__all__
    with pytest.raises(RuntimeError, match=r"setup\(\) is now prepare\(\)"):
        with setup():
            pass


def test_prepare_becomes_the_compilers_setup_on_the_same_line():
    src = "def f(bp):\n    with prepare():\n        bp.power_on('5v')\n    bp.gpio(1).high()\n"
    out = translate(src)
    assert out.splitlines()[1] == "    with setup():" and len(out.splitlines()) == len(src.splitlines())


def test_a_task_waits_by_default_and_cancel_at_end_stops_it():
    assert 'with task(name="a", join=True):' in translate('def f(bp):\n    with task(name="a"):\n        pass\n')
    assert "with task(join=True):" in translate("def f(bp):\n    with task():\n        pass\n")
    assert 'task(name="a", join=False)' in translate(
        'def f(bp):\n    with task(name="a", cancel_at_end=True):\n        pass\n')
    # spaces around =, a trailing comma, and join= as written
    assert "join=False" in translate('def f(bp):\n    with task(name="a", cancel_at_end = True):\n        pass\n')
    assert "cancel_at_end" not in translate('def f(bp):\n    with task(cancel_at_end  =  False):\n        pass\n')
    assert 'task("w", join=True)' in translate('def f(bp):\n    with task("w",):\n        pass\n')
    assert 'task(name="a", join=False)' in translate('def f(bp):\n    with task(name="a", join=False):\n        pass\n')
    with pytest.raises(SequenceWordError, match="True or False"):
        translate('def f(bp):\n    with task(name="a", join=x):\n        pass\n')


def test_assert_is_check_and_a_bare_assert_names_its_condition():
    out = translate('def f(bp):\n    v = bp.adc_read()\n    assert v > 3.0, "rail low"\n    assert v < 4\n')
    assert 'check( v > 3.0, "rail low")' in out and 'check( v < 4, "v < 4")' in out
    with pytest.raises(SequenceWordError, match="plain string"):
        translate("def f(bp):\n    assert 1, 2\n")


def test_the_compile_error_for_a_bad_word_points_at_the_line():
    with pytest.raises(SequenceCompileError, match=r":3:"):
        on_pod_source('def f(bp):\n    bp.gpio(1).high()\n    with task(join=x):\n        pass\n')
