"""The HTML report of sequence runs (``--benchpod-html``, ``python -m embeddedci.benchpod.sequences.report``).

The fixtures in ``tests/data/seq`` are saved runs (``make_fixtures.py`` rebuilds them): the report is checked
against them, so a rename of the SDK's result fields does not change what these tests read.
"""

from __future__ import annotations

import copy
import gzip
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from embeddedci.benchpod.sequences import report as R

HERE = Path(__file__).parent
DATA = HERE / "data" / "seq"
FAILED = DATA / "charge-failed.seq.json.gz"
PASSED = DATA / "pulse-passed.seq.json.gz"
SNAPSHOT = DATA / "report-snapshot.html"
WHEN = "2026-01-01 00:00:00"


def entries():
    return [R.TestEntry("tests/test_charger.py::test_charge", "failed", [R.load_document(FAILED)], 0.0412, "assert DONE"),
            R.TestEntry("tests/test_charger.py::test_pulse", "passed", [R.load_document(PASSED)], 0.0031)]


def page():
    return R.render_report(entries(), generated=WHEN)


def text_of(h: str) -> str:
    h = re.sub(r"<style>.*?</style>", "", h, flags=re.S)
    h = re.sub(r"<svg.*?</svg>", "[svg]", h, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h))


# ---- the page ------------------------------------------------------------------------------------------------

def test_the_report_matches_its_snapshot():
    got = page()
    if os.environ.get("UPDATE_SNAPSHOTS"):
        SNAPSHOT.write_text(got, encoding="utf-8")
    assert got == SNAPSHOT.read_text(encoding="utf-8"), "report changed; rerun with UPDATE_SNAPSHOTS=1 to accept"


def test_the_report_is_one_self_contained_file():
    h = page()
    assert h.startswith("<!DOCTYPE html>")
    assert "<script" not in h and "<link" not in h and "<img" not in h and " src=" not in h and "url(" not in h
    assert "@import" not in h
    urls = set(re.findall(r"https?://[^\"'\s<)]+", h))
    assert urls <= {"http://www.w3.org/2000/svg"}, urls


def test_the_summary_and_the_failed_test_come_first_and_open():
    h = page()
    t = text_of(h)
    assert "2 tests, 2 sequence runs" in t and "1 failed" in t and "1 passed" in t
    assert t.index("test_charge") < t.index("test_pulse")
    first, second = re.findall(r"<details class=\"test\"( open)?>", h) or ["", ""]
    assert first == " open" and second == ""
    assert "assert DONE" in t                              # the pytest reason


def test_a_fault_shows_its_file_and_line_and_the_source():
    t = text_of(page())
    assert "tests/test_charger.py:9 monitor estop: ESTOP read 1, expected 0" in t
    assert 'monitor(bp.gpio(&quot;ESTOP&quot;)' in t or 'monitor(bp.gpio("ESTOP")' in t
    assert "policy: fail (default)" in t and "policy: warn (default)" in t
    assert "tests/test_charger.py:17 step started 56 us after its plan" in t
    h = page()
    assert 'class="bad"' in h and re.search(r'<li class="warn"><span class="badge warn">warning</span>', h)


def test_the_step_table_has_planned_actual_and_late():
    t = text_of(page())
    assert re.search(r"4 16 body body gpio bounded 40\.044 ms 40\.047 ms \+2\.9 us waited for step 3 of heartbeat", t), t
    assert re.search(r"1 11 body heartbeat gpio hard 0 us 2 us \+40 ns", t)
    assert "Worst lateness: 56 us" in t
    assert re.search(r"2 5 body wait_for wait 1\.000 ms 1\.005 ms - rising on LA4 at 3\.002 ms, waited 2\.001 ms", t)


def test_tasks_monitors_safe_state_and_timing_are_there():
    t = text_of(page())
    assert "1 heartbeat 10 0 us 2.040 ms done" in t
    assert re.search(r"0 estop 9 100 us safe_state 405 1 40\.300 ms 3 slipped \(max 14\.1 us\), tripped, reaction 21\.3 us", t)
    assert "ran because monitor (monitor 0)" in t and "reaction 21.3 us" in t
    assert "14 LA13 50.000 ms 44 us 40.322 ms reset in time ok" in t
    assert "timing misses 1 of 3 allowed" in t and "3.2 ppm" in t
    assert "Checks" in t and "FAILED tests/test_charger.py:17 DONE is high after the charge" in t


def test_the_charts_are_valid_inline_svg_of_the_steps():
    svgs = re.findall(r"<svg.*?</svg>", page(), flags=re.S)
    assert len(svgs) == 4                                   # timing and lateness chart of each run
    for s in svgs:
        root = ET.fromstring(s)                             # well-formed
        assert "nan" not in s.lower() and "inf" not in s.lower()
        assert root.get("viewBox")
    timing = svgs[0]
    assert timing.count('class="plan"') == 5                # five body steps have a plan marker
    assert "heartbeat" in timing and "safe_state (monitor)" in timing
    assert timing.count('class="bar bad"') == 1 and timing.count('class="bar warn"') == 1


def test_every_value_is_escaped():
    doc = R.load_document(FAILED)
    doc["faults"][0]["message"] = "<script>alert(1)</script>"
    doc["program"]["source"] = doc["program"]["source"].replace("estop", "<b>x</b>")
    h = R.render_report([R.TestEntry("t::<i>", "failed", [doc])], generated=WHEN)
    assert "<script>" not in h and "<b>x</b>" not in h and "t::<i>" not in h
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in h


def test_a_retried_run_has_a_section_per_attempt():
    doc = R.load_document(FAILED)
    first = copy.deepcopy(doc)
    first.pop("attempts", None)
    first["attempt"], first["verdict"] = 1, "error"
    doc["attempts"], doc["attempt"] = [first], 2
    t = text_of(R.render_report([R.TestEntry("t", "failed", [doc])], generated=WHEN))
    assert "charge, attempt 1 of 2" in t and "charge, attempt 2 of 2" in t


def test_an_empty_session_still_makes_a_page():
    t = text_of(R.render_report([], generated=WHEN))
    assert "No sequence runs" in t


# ---- the saved document is read by name, not by the SDK's classes ---------------------------------------------

def test_times_under_other_names_and_units_are_read():
    doc = R.load_document(PASSED)
    for s in doc["steps"]:
        for k in ("planned", "issued", "end", "late"):
            if s.get(k) is not None:
                s[k + "_us"] = s.pop(k) * 1e6                       # the pod's own spelling
    doc["steps"][2]["task"] = "watcher"                            # a task named instead of numbered
    t = text_of(R.render_report([R.TestEntry("t", "passed", [doc])], generated=WHEN))
    assert re.search(r"1 4 body body gpio hard 1\.000 ms 1\.004 ms \+40 ns", t)          # late_ns stays the finer value
    assert "watcher" in t


def test_the_pods_own_result_shape_is_read_too():
    pod = {"format": R.FORMAT, "version": 1, "program": {"name": "f", "filename": "x.py", "source": "a\nb\n"}, "verdict": "passed",
           "steps": [{"i": 0, "line": 1, "cmd": "gpio", "sec": "body", "planned_us": 10, "issued_us": 12, "end_us": 50, "late_us": 2, "ok": True}],
           "tasks": [{"task": 1, "name": "t1", "line": 1, "start_us": 0, "end_us": 20, "end": "done"}]}
    t = text_of(R.render_report([R.TestEntry("t", "passed", [pod])], generated=WHEN))
    assert re.search(r"0 1 body gpio - 10 us 12 us \+2 us", t) and "1 t1 1 0 us 20 us done" in t


# ---- the command ----------------------------------------------------------------------------------------------

def test_the_module_command_writes_a_report(tmp_path, capsys):
    out = tmp_path / "sub" / "run.html"
    assert R.main([str(FAILED), "-o", str(out)]) == 0
    assert "wrote" in capsys.readouterr().out
    t = text_of(out.read_text(encoding="utf-8"))
    assert "1 test, 1 sequence run" in t and "charge-failed.seq.json.gz" in t and "tests/test_charger.py:9" in t


def test_the_module_command_reads_plain_json_and_refuses_other_files(tmp_path, capsys):
    plain = tmp_path / "run.json"
    plain.write_bytes(gzip.decompress(PASSED.read_bytes()))
    assert R.main([str(plain), "-o", str(tmp_path / "a.html")]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"format": "other"}))
    assert R.main([str(bad), "-o", str(tmp_path / "b.html")]) == 2
    assert "not a saved sequence run" in capsys.readouterr().err
    assert not (tmp_path / "b.html").exists()


def test_the_module_runs_with_dash_m(tmp_path):
    import subprocess
    import sys

    out = tmp_path / "r.html"
    p = subprocess.run([sys.executable, "-W", "error", "-m", "embeddedci.benchpod.sequences.report", str(PASSED), "-o", str(out)],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert out.exists()


def test_a_result_saved_by_the_sdk_makes_a_report(tmp_path):
    """The one adapter (``document_of``) against a real SequenceResult."""
    from embeddedci.benchpod.sequences.store import load_result, save_result

    r = load_result(FAILED)
    assert R.document_of(r)["program"]["name"] == "charge"
    save_result(r, tmp_path / "again.seq.json.gz")
    h = R.render_report([R.TestEntry("t", "failed", [R.document_of(r)])], generated=WHEN)
    assert "tests/test_charger.py:9" in text_of(h)


# ---- the pytest option ----------------------------------------------------------------------------------------

SUITE = '''
import sys
import pytest
sys.path.insert(0, {here!r})
from seq_fake import SeqPod
from embeddedci.benchpod import BenchPod, on_pod, sleep, ms

@pytest.fixture
def pod():
    return SeqPod()

@pytest.fixture
def bp(pod):
    return BenchPod(transport=pod, lease=False, api_key="", api_base="")

@on_pod
def seq(bp):
    bp.gpio("A").high()
    sleep(1 * ms)
    bp.gpio("A").low()

def test_fine(bp):
    assert seq(bp).verdict == "passed"

def test_dut(bp, pod):
    pod.inject = [{{"cat": "bus", "line": 17, "step": 0, "message": "NACK"}}]
    seq(bp)

def test_no_sequence():
    pass
'''


def _run(pytester, *args):
    pytester.makepyfile(test_seq=SUITE.format(here=str(HERE)))
    return pytester.runpytest("-p", "no:cacheprovider", *args)


def test_the_option_writes_a_report_of_the_sessions_runs(pytester):
    res = _run(pytester, "--benchpod-html=out/report.html")
    res.assert_outcomes(passed=2, failed=1)
    path = pytester.path / "out" / "report.html"
    res.stdout.fnmatch_lines([f"BenchPod sequence report: {path} (2 tests, 2 runs)"])
    t = text_of(path.read_text(encoding="utf-8"))
    assert "2 tests, 2 sequence runs" in t and "1 failed" in t and "1 passed" in t
    assert "test_seq.py::test_fine" in t and "test_seq.py::test_dut" in t and "test_no_sequence" not in t
    assert "NACK" in t and "test_seq.py:17" in t                    # the fault with its file and line


def test_the_ini_key_does_the_same(pytester):
    pytester.makeini("[pytest]\nbenchpod_html = ini.html\n")
    _run(pytester).assert_outcomes(passed=2, failed=1)
    assert (pytester.path / "ini.html").exists()


def test_without_the_option_nothing_is_written(pytester):
    res = _run(pytester)
    assert not list(pytester.path.glob("*.html")) and "BenchPod sequence report" not in res.stdout.str()


def test_a_session_without_sequences_says_so_and_writes_nothing(pytester):
    pytester.makepyfile(test_plain="def test_x():\n    pass\n")
    res = pytester.runpytest("-p", "no:cacheprovider", "--benchpod-html=r.html")
    res.stdout.fnmatch_lines(["BenchPod sequence report: no timed sequence ran*"])
    assert not (pytester.path / "r.html").exists()
