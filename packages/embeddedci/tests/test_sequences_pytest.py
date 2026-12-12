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
    res.stdout.fnmatch_lines(["*> *bp.can.write(1, b\"\")*", "*E *SequenceFaultError: test_seq.py:6: bus: NACK*", "*device fault*",
                              "test_seq.py:6: *SequenceFaultError"])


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

@pytest.mark.benchpod_faults(capture="explode")
def test_bad_marker(bp):
    pass
''')
    res = run(pytester)
    res.assert_outcomes(passed=4, errors=1)
    res.stdout.fnmatch_lines(["*BenchPodFaultWarning*NACK*"])
    res.stdout.fnmatch_lines(["*benchpod_faults marker*explode*"])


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


def test_the_ini_key_mirrors_the_option_and_the_command_line_wins(pytester):
    tests = BASE.format() + '''
def test_level(bp, pod):
    bus(pod)
    r = seq(bp)
    assert r.faults[0].action == EXPECT
'''
    suite(pytester, tests.replace("EXPECT", '"warn"'))
    pytester.makeini("[pytest]\nbenchpod_faults = bus=warn\n")
    run(pytester).assert_outcomes(passed=1)
    (pytester.path / "test_seq.py").write_text(tests.replace("EXPECT", '"ignore"'))
    run(pytester, "--benchpod-faults", "bus=ignore").assert_outcomes(passed=1)


def test_embeddedci_table_alias_and_bad_pyproject(pytester):
    tests = BASE.format() + '''
def test_level(bp, pod):
    bus(pod)
    assert seq(bp).faults[0].level == "pyproject.toml"
'''
    suite(pytester, tests, pyproject='[tool.embeddedci.faults]\nbus = "ignore"\n')
    run(pytester).assert_outcomes(passed=1)
    (pytester.path / "pyproject.toml").write_text('[tool.benchpod.faults]\nbogus = "fail"\n')
    res = run(pytester)
    assert res.ret != 0 and "bogus" in (res.stdout.str() + res.stderr.str())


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


# -- measured runs: verdicts as pytest outcomes ---------------------------------------------------

MEASURED = '''
import pytest
from embeddedci.benchpod import on_pod, sleep, ms, us
from seq_capture import report, words

@on_pod(capture=True)
def seq(bp):
    bp.gpio("A").high()
    sleep(1 * ms, tol=5 * us)
    bp.gpio("A").low()

PLAN = [{"i": i, "line": 0, "builtin": "gpio.high", "section": "body", "request":
         {"cmd": "gpio", "la": 3, "mode": "output", "level": 1 - i}} for i in range(2)]

@pytest.fixture(autouse=True)
def _plan(monkeypatch):
    from embeddedci.benchpod.sequences import core
    monkeypatch.setattr(core, "_plan_steps", lambda *a, **k: [dict(p) for p in PLAN])

def arm(pod, second_us, error=None):
    pod.capture_words = words(4000, {3: [(0.0, 1), (second_us * 1e-6, 0)]})
    pod.capture_report = report(4000, error=error)
    for i in range(2):
        pod.step_overrides[i] = {"level": "bounded", "effect_us": 0 if i == 0 else 1000}
'''


def test_passed_failed_error_inconclusive_outcomes(pytester):
    suite(pytester, MEASURED + '''
def test_passes(bp, pod):
    arm(pod, 1000.5)
    assert seq(bp).verdict == "passed"

def test_dut_check_fails(bp, pod):
    arm(pod, 1000.5)
    r = seq(bp)
    r.stays_in("A", 1, 1, during=(0, 2 * ms))

def test_bench_timing_is_an_error(bp, pod):
    arm(pod, 1020)
    seq(bp)

def test_inconclusive_fails_by_default(bp, pod):
    arm(pod, 1000, error={{"reason": "overflow", "message": "too fast"}})
    r = seq(bp)
    assert r.verdict == "inconclusive"
'''.replace("{{", "{").replace("}}", "}"))
    res = run(pytester)
    res.assert_outcomes(passed=1, failed=2, errors=1)
    out = res.stdout.str()
    assert "sequence inconclusive" in out and "has a tolerance but was not measured" in out


def test_inconclusive_can_skip(pytester):
    suite(pytester, MEASURED + '''
def test_inconclusive(bp, pod):
    arm(pod, 1000, error={{"reason": "overflow", "message": "too fast"}})
    seq(bp)
'''.replace("{{", "{").replace("}}", "}"))
    run(pytester, "--benchpod-inconclusive=skip").assert_outcomes(skipped=1)
    pytester.makeini("[pytest]\nbenchpod_inconclusive = skip\n")
    run(pytester).assert_outcomes(skipped=1)


def test_saved_runs_go_up_with_the_run(pytester, tmp_path):
    suite(pytester, MEASURED + '''
def test_one(bp, pod):
    arm(pod, 1000.5)
    seq(bp)
'''.replace("{{", "{").replace("}}", "}"))
    run_dir = tmp_path / "runs"
    res = run(pytester, f"--embeddedci-run-dir={run_dir}")
    res.assert_outcomes(passed=1)
    import json
    from embeddedci.benchpod.runs.upload import upload_files
    rec = json.loads((run_dir / "run.json").read_text())
    case = rec["results"]["cases"][0]
    assert case["outcome"] == "passed" and case["sequence_runs"][0].startswith("seq/")
    assert (run_dir / case["sequence_runs"][0]).is_file()
    assert case["sequence_runs"][0] in upload_files(run_dir, rec)
    from embeddedci.benchpod import SequenceResult
    back = SequenceResult.load(run_dir / case["sequence_runs"][0])
    assert back.name == "seq" and back.capture.has_la


def test_an_inner_session_leaves_the_outer_project_faults_alone(pytester):
    """A pytester run with --benchpod-faults used to replace the project level of this process for good, so later
    tests of the outer session saw ``bench=retry(2)`` and the like (order-dependent failures)."""
    from embeddedci.benchpod.sequences import faults as _faults

    before = _faults.project_faults()
    suite(pytester, BASE.format() + '''
def test_level(bp, pod):
    bus(pod)
    r = seq(bp)
    assert r.faults[0].action == "ignore"
''')
    run(pytester, "--benchpod-faults", "bench=retry(2),bus=ignore").assert_outcomes(passed=1)
    assert _faults.project_faults() == before
