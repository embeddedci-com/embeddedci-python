"""Refusals in the pod's own words (firmware 4.1.0 or later, the minimum for sequences): the SDK keeps the
compiler's text and fix where it names the lines and the remedy, and maps its line numbers to the file."""

from __future__ import annotations

import importlib.util

import pytest

from embeddedci.benchpod import BenchPod, on_pod, sleep, us
from embeddedci.benchpod.errors import firmware_error
from embeddedci.benchpod.sequences import SequenceCompileError
from embeddedci.benchpod.sequences import core as seq_core
from embeddedci.benchpod.sequences.core import SequenceLevelError, SequenceScheduleError
from embeddedci.benchpod.sequences.messages import file_lines, schedule_message
from seq_fake import SeqPod

needs_engine = pytest.mark.skipif(importlib.util.find_spec("wasmtime") is None,
                                  reason="the sequence engine needs wasmtime")


@pytest.fixture(autouse=True)
def _no_collection():
    seq_core.collect_results(None)
    yield


def make():
    pod = SeqPod()
    return pod, BenchPod(transport=pod, lease=False, api_key="", api_base="")


@on_pod
def tight(bp):
    bp.gpio(1).high()
    sleep(1 * us)
    bp.gpio(2).high()


def _line_of(fn, text):
    import inspect

    src, first = inspect.getsourcelines(fn)
    return first + next(i for i, l in enumerate(src) if text in l)


@needs_engine
def test_the_planners_fpga_conflict_keeps_the_pods_text_at_the_files_lines():
    with pytest.raises(SequenceScheduleError) as info:
        tight.plan()
    e = info.value
    a, b = _line_of(tight, "gpio(1)"), _line_of(tight, "gpio(2)")
    assert e.message == f"two pin writes on the FPGA link (lines {a} and {b}) come 1 us apart; they need 17 us between them"
    assert e.fix == "sleep at least 17 us between them, or pass allow_overlap=True"


@needs_engine
def test_the_planners_fpga_lines_are_mapped_once():
    """The planner numbers lines from the start of the source; the message's lines are shifted to the file's once
    (Program.where is the identity without a line map, so compile_error does not shift them again)."""
    from embeddedci.benchpod.sequences import on_pod_source

    src = "def f(bp):\n    bp.gpio(1).high()\n    sleep(1 * us)\n    bp.gpio(2).high()\n"
    fn = on_pod_source(src, filename="rig.py", line_offset=40)
    with pytest.raises(SequenceScheduleError) as info:
        fn.plan()
    assert "(lines 42 and 44)" in info.value.message and info.value.line == 44


def test_the_pods_fpga_conflict_keeps_its_text_and_fix():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0110", values={
        "step": 2, "line": 41, "other": 0, "resource": "fpga",
        "detail": "two pin writes on the FPGA link (lines 39 and 41) come 1 us apart; they need 17 us between them",
        "fix": "sleep at least 17 us between them, or pass allow_overlap=True"})
    with pytest.raises(SequenceScheduleError) as info:
        tight(bp)
    assert info.value.message.startswith("two pin writes on the FPGA link (lines 39 and 41) come 1 us apart")
    assert info.value.fix == "sleep at least 17 us between them, or pass allow_overlap=True"


def test_a_conflict_that_leads_with_step_numbers_is_still_reworded():
    msg, fix = schedule_message({"resource": "stepper", "detail": "step 3 starts a step train while an earlier one still runs"})
    assert msg.startswith("two steps on stepper come too close: step 3") and "allow_overlap=True" in fix


def test_file_lines_maps_each_number():
    assert file_lines("lines 2 and 4 come", lambda n: n + 10) == "lines 12 and 14 come"
    assert file_lines("the pin write at line 3 comes", lambda n: n + 10) == "the pin write at line 13 comes"


def test_the_pods_hard_level_fix_is_kept():
    pod, bp = make()
    pod.run_error = firmware_error("", cmd="sequence", code="BP0111", values={
        "step": 1, "line": 40, "level": "bounded", "required": "hard", "detail": "step 1 runs bounded",
        "fix": "use a command that runs hard (gpio steps at least 41 us apart), or use require=\"bounded\""})
    with pytest.raises(SequenceLevelError) as info:
        tight(bp)
    assert info.value.fix == "use a command that runs hard (gpio steps at least 41 us apart), or use require=\"bounded\""
    assert isinstance(info.value, SequenceCompileError)
