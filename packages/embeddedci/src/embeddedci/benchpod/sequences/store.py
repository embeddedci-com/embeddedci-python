"""Saved runs: one gzip-compressed JSON file with everything a run knew, so its checks can run again
offline (``SequenceResult.save`` / ``SequenceResult.load``) and the cloud can show it.

The file holds ``format`` (``"embeddedci-sequence-run"``) and ``version`` (1), the program's source,
name and arguments, the wiring names and profile, the run options, the pod's firmware version, the
planned steps (each step's request, so steps can be matched to the capture without the offline
engine), the steps with their measured fields, the faults (with the action the policy gave them), the
checks, the capture (its report and its samples) and the earlier attempts of a retried run.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import os
from typing import Any, Dict, List, Mapping

from ..errors import BenchPodError
from .checks import CheckResult
from .measure import SequenceCapture
from .result import (_read_value, LinkReport, MaxDurationEntry, MonitorStats, SafeStateReport, SequenceCheck, SequenceFault, SequencePrint,
                     SequenceResult, SequenceStep, SequenceTask, StepRef, SequenceTiming, FpgaTiming, FpgaBroken, YieldInfo, StartOn, StepsTruncated, TriggerOut)

__all__ = ["save_result", "load_result", "dump_result", "FORMAT", "VERSION"]

FORMAT = "embeddedci-sequence-run"
VERSION = 1


def _plain(obj: Any) -> Dict[str, Any]:
    out = {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj) if f.name != "raw"}
    return {k: _plain(v) if dataclasses.is_dataclass(v) and not isinstance(v, type) else v for k, v in out.items()}


#: The saved file keeps the field names it was first written with (version 1), whatever the SDK calls them now:
#: other readers (the web app) depend on them.
_STEP_SAVED = {"started": "issued", "value": "data", "measured_offset": "error", "event_time": "edge_time",
               "overlapped_with": "conflict_with", "fpga_ticks": "fpga_ts"}
_FAULT_SAVED = {"category": "cat"}
_TASK_SAVED = {"number": "task"}


def _saved_step(s: Any) -> Dict[str, Any]:
    d = {_STEP_SAVED.get(k, k): v for k, v in _plain(s).items()
         if k not in ("task", "task_no", "waited_for", "reply")}
    d["data"] = s.reply                  # the saved file keeps the pod's reply under its first name
    d["task"] = s.task_no
    d["collided_with"] = ({"task": s.waited_for.task_no, "i": s.waited_for.i} if s.waited_for is not None else None)
    return d


def _saved_fault(f: Any) -> Dict[str, Any]:
    d = {_FAULT_SAVED.get(k, k): v for k, v in _plain(f).items() if k not in ("task", "task_no")}
    d["task"] = f.task_no
    return d


def _saved_task(t: Any) -> Dict[str, Any]:
    return {_TASK_SAVED.get(k, k): v for k, v in _plain(t).items() if k != "steps"}


def _result_doc(r: SequenceResult, with_attempts: bool = True) -> Dict[str, Any]:
    doc: Dict[str, Any] = {
        "status": r.status, "value": r.value, "verdict": r.verdict, "verdict_reason": r.verdict_reason,
        "attempt": r.attempt, "run_id": r.run_id, "mark_steps": r.mark_steps,
        "steps": [_saved_step(s) for s in r.steps], "faults": [_saved_fault(f) for f in r.faults],
        "checks": [_plain(c) for c in r.checks],
        "prints": [_plain(c) for c in r.prints], "prints_dropped": r.prints_dropped,
        "check_results": [{_FAULT_SAVED.get(k, k): v for k, v in _plain(c).items() if k != "fault"}
                          for c in r.capture_checks],
        "timing": _plain(r.timing) if r.timing else None,
        "trigger_out": _plain(r.trigger_out) if r.trigger_out else None,
        "t0_source": r.t0_source, "start_on": _plain(r.start_on) if r.start_on else None,
        "t0_edge_fpga_ts": r.t0_edge_fpga_ticks, "steps_cut": r.steps_cut,
        "steps_truncated": r.steps_truncated.to_saved() if r.steps_truncated is not None else None,
        "capture": r.capture.to_saved() if r.capture is not None else None,
        "monitors": [_plain(m) for m in r.monitors], "safe_state": _plain(r.safe_state) if r.safe_state else None,
        "tasks": [_saved_task(t) for t in r.tasks],
        "link": _plain(r.link) if r.link else None, "max_duration": [_plain(m) for m in r.max_duration],
    }
    if with_attempts:
        doc["attempts"] = [_result_doc(a, False) for a in r.attempts]
    return doc


def _portable_path(filename: str) -> str:
    """The source file as saved: relative to the working directory when it is under it, else its name. A
    saved run (also one uploaded with a test report) must not carry the user's home directory."""
    if not filename or not os.path.isabs(filename):
        return filename
    try:
        rel = os.path.relpath(filename)
    except ValueError:                      # another drive on Windows
        return os.path.basename(filename)
    return os.path.basename(filename) if rel.startswith("..") else rel


def dump_result(r: SequenceResult) -> Dict[str, Any]:
    """The saved document of a result (what :func:`save_result` compresses)."""
    from ... import __version__ as sdk_version  # type: ignore[attr-defined]

    doc = {"format": FORMAT, "version": VERSION, "sdk": str(sdk_version),
           "program": {"name": r.name, "source": r.source, "filename": _portable_path(r.filename), "line_offset": r.line_offset,
                       **({"linemap": {str(k): [_portable_path(f), n] for k, (f, n) in r.linemap.items()}}
                          if r.linemap else {})},
           "arguments": r.args, "wiring_names": r.wiring_names, "wiring_profile": r.wiring_profile,
           "options": r.options, "firmware": r.firmware, "plan": r.plan}
    if r.simulated:
        doc["simulated"] = True
        doc["simulator"] = r.simulator
    doc.update(_result_doc(r))
    return doc


def save_result(r: SequenceResult, path: Any) -> str:
    """Write ``r`` to ``path`` (a ``.seq.json.gz`` name is the convention); returns the path."""
    data = json.dumps(dump_result(r), separators=(",", ":"), default=str).encode("utf-8")
    p = os.fspath(path)
    tmp = p + ".tmp"
    with open(tmp, "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
            gz.write(data)
    os.replace(tmp, p)
    return p


def _build_timing(d: Mapping[str, Any]) -> SequenceTiming:
    names = {f.name for f in dataclasses.fields(SequenceTiming) if f.init}
    t = SequenceTiming(**{k: v for k, v in d.items() if k in names and k not in ("fpga", "yield_info")})
    yi = d.get("yield_info")
    if isinstance(yi, Mapping):
        yn = {f.name for f in dataclasses.fields(YieldInfo) if f.init}
        t.yield_info = YieldInfo(**{k: v for k, v in yi.items() if k in yn})
    fpga = d.get("fpga")
    if isinstance(fpga, Mapping):                    # older files have none
        fn = {f.name for f in dataclasses.fields(FpgaTiming) if f.init}
        t.fpga = FpgaTiming(**{k: v for k, v in fpga.items() if k in fn and k != "broken"})
        br = fpga.get("broken")
        if isinstance(br, Mapping):
            bn = {f.name for f in dataclasses.fields(FpgaBroken) if f.init}
            t.fpga.broken = FpgaBroken(**{k: v for k, v in br.items() if k in bn})
    return t


def _build(doc: Mapping[str, Any]) -> SequenceResult:
    def build(cls: Any, d: Mapping[str, Any]) -> Any:
        names = {f.name for f in dataclasses.fields(cls) if f.init}
        return cls(**{k: v for k, v in d.items() if k in names})

    def renamed(d: Mapping[str, Any], names: Mapping[str, str]) -> Dict[str, Any]:
        back = {old: new for new, old in names.items()}
        return {back.get(k, k): v for k, v in d.items()}

    def build_step(d: Mapping[str, Any]) -> SequenceStep:
        d = renamed(d, _STEP_SAVED)
        d["reply"] = d.get("value")      # saved as ``data``: the whole reply; ``value`` is derived from it
        d["value"] = _read_value(d["reply"])
        cw = d.pop("collided_with", None)
        no = int(d.pop("task", 0) or 0)
        step = build(SequenceStep, {k: v for k, v in d.items() if k != "waited_for"})
        step.task_no = no
        step.task = "body" if not no else f"task {no}"
        if isinstance(cw, Mapping):
            step.waited_for = StepRef(task_no=int(cw.get("task") or 0), i=int(cw.get("i") or 0))
        return step

    def build_fault(d: Mapping[str, Any]) -> SequenceFault:
        d = renamed(d, _FAULT_SAVED)
        no = int(d.pop("task", 0) or 0)
        f = build(SequenceFault, d)
        f.task_no, f.task = no, ("body" if not no else f"task {no}")
        return f

    r = SequenceResult(
        status=str(doc.get("status", "done")), value=doc.get("value"), verdict=str(doc.get("verdict", "passed")),
        verdict_reason=str(doc.get("verdict_reason") or ""), attempt=int(doc.get("attempt", 1) or 1),
        run_id=int(doc.get("run_id", 0) or 0), mark_steps=doc.get("mark_steps"),
        steps=[build_step(s) for s in doc.get("steps") or []],
        faults=[build_fault(f) for f in doc.get("faults") or []],
        checks=[build(SequenceCheck, c) for c in doc.get("checks") or []],
        prints=[build(SequencePrint, c) for c in doc.get("prints") or []], prints_dropped=int(doc.get("prints_dropped") or 0),
        timing=_build_timing(doc["timing"]) if doc.get("timing") else None,
        trigger_out=build(TriggerOut, doc["trigger_out"]) if doc.get("trigger_out") else None,
        t0_source=str(doc.get("t0_source") or "timer"),
        start_on=build(StartOn, doc["start_on"]) if doc.get("start_on") else None,
        t0_edge_fpga_ticks=doc.get("t0_edge_fpga_ts"), steps_cut=int(doc.get("steps_cut", 0) or 0),
        steps_truncated=(StepsTruncated.from_saved(doc["steps_truncated"])
                         if isinstance(doc.get("steps_truncated"), Mapping) else None),
        capture=SequenceCapture.from_saved(doc["capture"]) if doc.get("capture") else None,
        monitors=[build(MonitorStats, m) for m in doc.get("monitors") or []],
        tasks=[build(SequenceTask, renamed(t, _TASK_SAVED)) for t in doc.get("tasks") or []],
        safe_state=build(SafeStateReport, doc["safe_state"]) if doc.get("safe_state") else None,
        link=build(LinkReport, doc["link"]) if doc.get("link") else None,
        max_duration=[build(MaxDurationEntry, m) for m in doc.get("max_duration") or []],
        capture_checks=[build(CheckResult, renamed(c, _FAULT_SAVED)) for c in doc.get("check_results") or []])
    return r._with_clock()._with_tasks()           # a file saved before the capture kept its ppm


def load_result(path: Any) -> SequenceResult:
    """Read a saved run (:func:`save_result`). The result is marked ``reevaluated``."""
    try:
        with gzip.open(os.fspath(path), "rb") as f:
            doc = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise BenchPodError(f"{path}: not a saved sequence run ({exc})") from exc
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise BenchPodError(f"{path}: not a saved sequence run (format {doc.get('format') if isinstance(doc, dict) else None!r})")
    if int(doc.get("version", 0) or 0) > VERSION:
        raise BenchPodError(f"{path}: saved by a newer SDK (file version {doc.get('version')}); update embeddedci")
    r = _build(doc)
    prog = doc.get("program") or {}
    r.name, r.source = str(prog.get("name") or ""), str(prog.get("source") or "")
    r.filename, r.line_offset = str(prog.get("filename") or ""), int(prog.get("line_offset") or 0)
    lm = prog.get("linemap")
    r.linemap = ({int(k): (str(v[0]), int(v[1])) for k, v in lm.items()} if isinstance(lm, dict) and lm else None)
    r.args = dict(doc.get("arguments") or {})
    r.wiring_names = dict(doc.get("wiring_names") or {})
    r.wiring_profile = dict(doc.get("wiring_profile") or {})
    r.options = dict(doc.get("options") or {})
    r.firmware = str(doc.get("firmware") or "")
    r.plan = list(doc.get("plan") or [])
    r.simulated = bool(doc.get("simulated"))
    r.simulator = str(doc.get("simulator") or ("model" if r.simulated else ""))
    attempts: List[SequenceResult] = []
    for a in doc.get("attempts") or []:
        ar = _build(a)
        ar.source, ar.plan, ar.wiring_names = r.source, r.plan, r.wiring_names
        ar.reevaluated = True
        attempts.append(ar)
    r.attempts = attempts
    r.reevaluated = True
    for c in r.capture_checks:
        c.reevaluated = False       # as they were when saved; checks run now are marked
    return r
