"""The pytest side of sequences: fault levels (marker, --benchpod-faults, pyproject), verdicts
(ERROR for a bench fault), and the report pointing at the user's line."""

from __future__ import annotations

from pathlib import Path


HERE = Path(__file__).parent

CONFTEST = '''
import json, sys
import pytest
sys.path.insert(0, {here!r})
from seq_fake import SeqPod
from embeddedci.benchpod import BenchPod

@pytest.fixture
def pod():
    return SeqPod()

@pytest.fixture
def bp(pod):
    return BenchPod(transport=pod, lease=False, api_key="", api_base="")
'''


def suite(pytester, tests: str, pyproject: str = "") -> None:
    pytester.makeconftest(CONFTEST.format(here=str(HERE)))
    pytester.makepyfile(test_seq=tests)
    if pyproject:
        pytester.makefile(".toml", pyproject=pyproject)
        (pytester.path / "pyproject.toml").write_text(pyproject) if not (pytester.path / "pyproject.toml").exists() else None


BASE = '''
import pytest
from embeddedci.benchpod import on_pod, sleep, ms

@on_pod
def seq(bp):
    bp.can.write(1, b"")
    sleep(1 * ms)
    bp.gpio("A").low()

def bus(pod, line=3):
    pod.inject = [{{"cat": "bus", "line": line, "step": 0, "message": "NACK"}}]
    pod.status_override = "done"
'''


def run(pytester, *args):
    return pytester.runpytest("-p", "no:cacheprovider", "-W", "default", *args)


def test_dut_fault_fails_and_points_at_the_line(pytester):
    suite(pytester, BASE.format() + '''
def test_dut(bp, pod):
    pod.inject = [{"cat": "bus", "line": 6, "step": 0, "message": "NACK"}]
    seq(bp)
''')
    res = run(pytester)
    res.assert_outcomes(failed=1)
    res.stdout.fnmatch_lines(["*> *bp.can.write(1, b\"\")*", "*E *SequenceFaultError*", "*bus*NACK*",
                              "test_seq.py:6: SequenceFaultError"])


def test_bench_fault_is_an_error_not_a_failure(pytester):
    suite(pytester, BASE.format() + '''
def test_bench(bp, pod):
    pod.inject = [{"cat": "step_error", "line": 7, "step": 0, "code": "BP0012", "message": "refused"}]
    seq(bp)

def test_fine(bp, pod):
    assert seq(bp).verdict == "passed"
''')
    res = run(pytester)
    res.assert_outcomes(passed=1, errors=1)
    res.stdout.fnmatch_lines(["*ERROR at setup of test_bench*", "*E *SequenceBenchError*", "ERROR test_seq.py::test_bench*"])
    assert "FAILED" not in res.stdout.str()


def test_compile_error_in_the_report(pytester):
    suite(pytester, '''
import time
from embeddedci.benchpod import on_pod

@on_pod
def bad(bp):
    bp.gpio("A").high()
    time.sleep(0.001)

def test_bad(bp):
    bad(bp)
''')
    res = run(pytester)
    res.assert_outcomes(failed=1)
    res.stdout.fnmatch_lines(["*> *time.sleep(0.001)*", "*E *SequenceCompileError: *test_seq.py:7:*time.sleep runs on the PC*",
                              "*fix:*"])


def test_marker_overrides_defaults_and_the_function_overrides_the_marker(pytester):
    suite(pytester, BASE.format() + '''
@pytest.mark.benchpod_faults(bus="warn")
def test_marker(bp, pod):
    bus(pod)
    assert seq(bp).faults[0].level == "test marker"

@pytest.mark.benchpod_faults(bus="warn")
class TestClass:
    @pytest.mark.benchpod_faults(bus="ignore")
    def test_closest_wins(self, bp, pod):
        bus(pod)
        assert seq(bp).faults[0].action == "ignore"

    def test_class_level(self, bp, pod):
        bus(pod)
        assert seq(bp).faults[0].action == "warn"

def test_no_marker_after_the_marked_tests(bp, pod):
    bus(pod)
    with pytest.raises(AssertionError):
        seq(bp)

@pytest.mark.benchpod_faults(capture="fail")
def test_bad_marker(bp):
    pass
''')
    res = run(pytester)
    res.assert_outcomes(passed=4, errors=1)
    res.stdout.fnmatch_lines(["*BenchPodFaultWarning*NACK*"])
    res.stdout.fnmatch_lines(["*benchpod_faults marker*capture*"])


def test_command_line_and_pyproject(pytester):
    tests = BASE.format() + '''
def test_level(bp, pod, request):
    bus(pod)
    r = seq(bp)
    assert (r.faults[0].action, r.faults[0].level) == EXPECT
'''
    suite(pytester, tests.replace("EXPECT", '("warn", "pyproject.toml")'),
          pyproject='[tool.benchpod.faults]\nbus = "warn"\n')
    res = run(pytester)
    res.assert_outcomes(passed=1)
    (pytester.path / "test_seq.py").write_text(tests.replace("EXPECT", '("ignore", "command line")'))
    res = run(pytester, "--benchpod-faults", "dut=ignore")
    res.assert_outcomes(passed=1)
    res = run(pytester, "--benchpod-faults", "bus=nonsense")
    assert res.ret != 0 and "unknown fault action" in (res.stdout.str() + res.stderr.str())


def test_embeddedci_table_alias_and_bad_pyproject(pytester):
    tests = BASE.format() + '''
def test_level(bp, pod):
    bus(pod)
    assert seq(bp).faults[0].level == "pyproject.toml"
'''
    suite(pytester, tests, pyproject='[tool.embeddedci.faults]\nbus = "ignore"\n')
    run(pytester).assert_outcomes(passed=1)
    (pytester.path / "pyproject.toml").write_text('[tool.benchpod.faults]\ncapture = "fail"\n')
    res = run(pytester)
    assert res.ret != 0 and "capture" in (res.stdout.str() + res.stderr.str())


def test_session_level_and_bench_retry_from_the_command_line(pytester):
    suite(pytester, BASE.format() + '''
def test_retry(bp, pod):
    pod.inject = [{"cat": "step_error", "line": 7, "step": 0, "message": "flaky"}]
    n = []
    orig = pod.op_run
    def op_run(req):
        n.append(1)
        if len(n) == 2:
            pod.inject = []
        return orig(req)
    pod.op_run = op_run
    r = seq(bp)
    assert r.attempt == 2 and len(r.attempts) == 1 and r.attempts[0].faults[0].action == "retry(2)"
''')
    res = run(pytester, "--benchpod-faults", "bench=retry(2),dut=fail")
    res.assert_outcomes(passed=1)
    res.stdout.fnmatch_lines(["*BenchPodFaultWarning*attempt 1 failed and was retried*"])
