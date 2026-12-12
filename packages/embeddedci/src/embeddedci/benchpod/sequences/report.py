"""An HTML report of timed-sequence runs: one self-contained file (inline CSS and SVG, no scripts, no
external assets) that opens in any browser and can be attached to a CI run.

Two ways to make one:

* ``pytest --benchpod-html=report.html`` (or the ini option ``benchpod_html``) writes a report of every
  sequence run the session made, grouped by test (see :class:`~embeddedci.benchpod.pytest_plugin`);
* ``python -m embeddedci.benchpod.sequences.report run.seq.json.gz [more.seq.json.gz ...] -o run.html``
  reads saved runs (:meth:`SequenceResult.save`, or the ``seq/<n>-<name>.seq.json.gz`` files of a test run
  folder) and needs no pod and no test session.

The report reads the saved document (the format of :func:`~embeddedci.benchpod.sequences.store.dump_result`),
not the SDK's result objects: every number is looked up under the names a time has had (``late``,
``late_s``, ``late_ms``, ``late_us``, ``late_ns``), so a renamed field does not break it. The one place that
touches the SDK's objects is :func:`document_of`.
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = ["TestEntry", "document_of", "load_document", "render_report", "write_report", "main"]

FORMAT = "embeddedci-sequence-run"
#: The longest step list drawn in the timing chart; the table lists every step.
CHART_ROWS = 120


# ---- reading the saved document ----------------------------------------------------------------------------

def document_of(result: Any) -> Dict[str, Any]:
    """The saved document of a :class:`SequenceResult` (the only use of the SDK's objects in this module)."""
    from .store import dump_result

    return json.loads(json.dumps(dump_result(result), default=str))


def load_document(path: Any) -> Dict[str, Any]:
    """Read a saved run, gzip-compressed or plain JSON. Raises ValueError for anything else."""
    p = os.fspath(path)
    with open(p, "rb") as f:
        data = f.read()
    try:
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        doc = json.loads(data.decode("utf-8"))
    except (OSError, EOFError, ValueError) as exc:
        raise ValueError(f"{p}: not a saved sequence run ({exc})") from exc
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        fmt = doc.get("format") if isinstance(doc, dict) else None
        raise ValueError(f"{p}: not a saved sequence run (format {fmt!r})")
    if int(doc.get("version", 0) or 0) > 1:
        raise ValueError(f"{p}: saved by a newer SDK (file version {doc.get('version')}); update embeddedci")
    return doc


_UNITS = (("", 1.0), ("_s", 1.0), ("_ms", 1e-3), ("_us", 1e-6), ("_ns", 1e-9))


def _sec(d: Optional[Mapping[str, Any]], *names: str) -> Optional[float]:
    """A time of the document in seconds, under any of its names and units."""
    if not d:
        return None
    for name in names:
        for suffix, scale in _UNITS:
            v = d.get(name + suffix)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v) * scale
    return None


def _num(d: Optional[Mapping[str, Any]], name: str) -> Optional[float]:
    v = (d or {}).get(name)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _int(d: Optional[Mapping[str, Any]], name: str, default: int = 0) -> int:
    v = (d or {}).get(name)
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def _list(v: Any) -> List[Dict[str, Any]]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


# ---- formatting --------------------------------------------------------------------------------------------

def fmt_time(s: Optional[float], signed: bool = False) -> str:
    """Seconds in natural units: ``850 ns``, ``12.5 us``, ``1.250 ms``, ``2.5 s``."""
    if s is None:
        return "-"
    a = abs(s)
    sign = "+" if signed and s > 0 else ""
    if a == 0:
        return "0 us"
    if a < 1e-6:
        return f"{sign}{s * 1e9:.0f} ns"
    if a < 1e-3:
        v = f"{s * 1e6:.1f}".rstrip("0").rstrip(".")
        return f"{sign}{v} us"
    if a < 1:
        return f"{sign}{s * 1e3:.3f} ms"
    return f"{sign}{s:.3f} s"


def _esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _verdict_class(v: str) -> str:
    return {"passed": "ok", "failed": "bad", "error": "bad", "inconclusive": "warn", "skipped": "warn"}.get(v, "mute")


def _badge(text: str, cls: Optional[str] = None) -> str:
    return f'<span class="badge {cls or _verdict_class(text)}">{_esc(text)}</span>'


# ---- one run -----------------------------------------------------------------------------------------------

@dataclass
class _Step:
    i: int
    line: int
    cmd: str
    section: str
    task: str                      # "" for the body
    level: str
    planned: Optional[float]
    issued: Optional[float]
    end: Optional[float]
    late: Optional[float]
    ok: bool
    measured: Optional[float]
    error: Optional[float]
    notes: List[str]


def _task_label(v: Any, tasks: List[Dict[str, Any]]) -> str:
    """The name of a step's task: given by name, or by number (1 to 3: source order)."""
    if v in (None, 0, ""):
        return ""
    if isinstance(v, str):
        return v
    for t in tasks:
        if _int(t, "task") == v and isinstance(t.get("name"), str) and t["name"]:
            return t["name"]
    return f"task {v}"


def _steps(doc: Mapping[str, Any]) -> List[_Step]:
    tasks = _list(doc.get("tasks"))
    out: List[_Step] = []
    for s in _list(doc.get("steps")):
        notes: List[str] = []
        if s.get("ok") is False:
            notes.append("failed")
        if s.get("ran_bounded"):
            notes.append("ran bounded")
        if s.get("guarantee_broken"):
            notes.append("guarantee broken")
        if s.get("chained"):
            notes.append("chained")
        if s.get("trigger"):
            notes.append("trigger")
        cw = s.get("collided_with")
        if isinstance(cw, dict):
            who = _task_label(cw.get("task"), tasks) or "body"
            notes.append(f"waited for step {_int(cw, 'i')} of {who}")
        edge, waited = _sec(s, "edge_time", "measured"), _sec(s, "waited")
        if s.get("cmd") in ("wait_for", "uart.wait_for", "can.wait_for") and s.get("la") is not None:
            if edge is not None:
                notes.append(f"{s.get('edge') or 'edge'} on LA{s.get('la')} at {fmt_time(edge)}"
                             + (f", waited {fmt_time(waited)}" if waited is not None else ""))
            elif s.get("ok") is False:
                notes.append(f"no {s.get('edge') or 'edge'} on LA{s.get('la')}"
                             + (f" within {fmt_time(_sec(s, 'timeout'))}" if _sec(s, 'timeout') is not None else ""))
        if s.get("expired") is True:
            notes.append("ran out")
        out.append(_Step(
            i=_int(s, "i"), line=_int(s, "line"), cmd=str(s.get("cmd", "")), section=str(s.get("section") or s.get("sec") or "body"),
            task=_task_label(s.get("task"), tasks), level=str(s.get("level", "") or ""),
            planned=_sec(s, "planned"), issued=_sec(s, "issued"), end=_sec(s, "end"),
            late=(_num(s, "late_ns") / 1e9 if _num(s, "late_ns") is not None else _sec(s, "late")), ok=s.get("ok") is not False,
            measured=_sec(s, "measured") if s.get("cmd") not in ("wait_for",) else None, error=_sec(s, "error"), notes=notes))
    return out


def _fault_severity(f: Mapping[str, Any]) -> str:
    action = str(f.get("action", "") or "")
    if action.startswith("retry"):
        return "retried"
    if action in ("warn", "ignore"):
        return "warning"
    if action == "fail":
        return "fault"
    if f.get("guarantee_broken") or f.get("max_misses_exceeded"):
        return "fault"
    return "warning" if f.get("cat") in ("timing", "capture", "unsplit") else "fault"


def _source_line(doc: Mapping[str, Any], line: int) -> str:
    prog = doc.get("program") or {}
    src = str(prog.get("source") or "")
    idx = line - _int(prog, "line_offset") - 1
    lines = src.split("\n")
    return lines[idx].strip() if src and 0 <= idx < len(lines) else ""


def _where(doc: Mapping[str, Any], line: Any) -> str:
    prog = doc.get("program") or {}
    fn = str(prog.get("filename") or "")
    if not isinstance(line, int) or line <= 0:
        return ""
    mapped = (prog.get("linemap") or {}).get(str(line))
    if mapped:
        return f"{mapped[0]}:{mapped[1]}"
    return f"{fn}:{line}" if fn else f"line {line}"


# ---- the timing chart --------------------------------------------------------------------------------------

def _nice_step(span: float, target: int = 6) -> float:
    raw = span / target
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def _axis_unit(span: float) -> Tuple[str, float]:
    if span < 1e-3:
        return "us", 1e-6
    if span < 1:
        return "ms", 1e-3
    return "s", 1.0


def _fmt_tick(v: float) -> str:
    return f"{v:.6g}"


def _timeline_svg(doc: Mapping[str, Any], steps: List[_Step]) -> str:
    """Steps over time: one row per body step, grouped by task. A short bar from the step's start to its end
    (a wait: from its plan to the edge), a diamond at the planned time, a red ring on a step with a fault. The
    row's lateness is too small for this axis, so it is a second chart (:func:`_late_svg`)."""
    body = [s for s in steps if s.section == "body" and (s.planned is not None or s.issued is not None)]
    if not body:
        return ""
    shown = body[:CHART_ROWS]
    lanes: List[str] = []
    for s in shown:
        if s.task not in lanes:
            lanes.append(s.task)
    lanes.sort(key=lambda t: (t != "", t))
    order = [s for lane in lanes for s in shown if s.task == lane]
    fault_steps = {f.get("step") for f in _list(doc.get("faults")) if _fault_severity(f) == "fault"}
    warn_steps = {f.get("step") for f in _list(doc.get("faults")) if _fault_severity(f) != "fault"}
    times = [t for s in shown for t in (s.planned, s.issued, s.end) if t is not None]
    tasks = _list(doc.get("tasks"))
    for t in tasks:
        times += [x for x in (_sec(t, "start"), _sec(t, "end")) if x is not None]
    ss = doc.get("safe_state") if isinstance(doc.get("safe_state"), dict) else None
    trig = _sec(ss, "trigger") if ss else None
    if trig is not None:
        times.append(trig)
    lo, hi = min(0.0, min(times)), max(times)
    if hi - lo <= 0:
        hi = lo + 1e-6
    step = _nice_step(hi - lo)
    unit, scale = _axis_unit(hi - lo)
    hi = math.ceil(hi / step) * step if hi / step - math.floor(hi / step) > 1e-9 else hi

    left, right, top, row = 190, 24, 26, 18
    width = 940
    height = top + row * len(order) + 34
    plot = width - left - right

    def x(t: float) -> float:
        return left + (t - lo) / (hi - lo) * plot

    parts = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="Steps over time" '
             f'xmlns="http://www.w3.org/2000/svg">']
    # tick grid
    k = math.ceil(lo / step - 1e-9)
    while k * step <= hi + step * 1e-9:
        t = k * step
        parts.append(f'<line class="grid" x1="{x(t):.1f}" y1="{top - 4}" x2="{x(t):.1f}" y2="{top + row * len(order)}"/>')
        parts.append(f'<text class="axis" x="{x(t):.1f}" y="{top + row * len(order) + 14}" text-anchor="middle">{_esc(_fmt_tick(t / scale))}</text>')
        k += 1
    parts.append(f'<text class="axis" x="{left + plot}" y="{top + row * len(order) + 28}" text-anchor="end">time since the start of the body ({unit})</text>')
    # task spans behind their rows
    for lane in lanes:
        rows = [n for n, s in enumerate(order) if s.task == lane]
        t = next((t for t in tasks if _task_label(t.get("name") or t.get("task"), tasks) == lane), None) if lane else None
        a, b = (_sec(t, "start"), _sec(t, "end")) if t else (None, None)
        if lane and a is not None and b is not None and rows:
            parts.append(f'<rect class="span" x="{x(a):.1f}" y="{top + row * rows[0]}" width="{max(x(b) - x(a), 1):.1f}" '
                         f'height="{row * len(rows)}"><title>{_esc(lane)}: {_esc(fmt_time(a))} to {_esc(fmt_time(b))}</title></rect>')
    if trig is not None:
        parts.append(f'<line class="trip" x1="{x(trig):.1f}" y1="{top - 4}" x2="{x(trig):.1f}" y2="{top + row * len(order)}"/>'
                     f'<text class="axis trip-label" x="{x(trig) + 3:.1f}" y="{top - 8}">safe_state ({_esc(ss.get("reason", ""))})</text>')
    # rows
    prev_lane = None
    for n, s in enumerate(order):
        y = top + row * n
        if s.task != prev_lane and n:
            parts.append(f'<line class="lane" x1="4" y1="{y}" x2="{width - right}" y2="{y}"/>')
        prev_lane = s.task
        label = f"#{s.i} L{s.line} {s.cmd}" + (f" [{s.task}]" if s.task else "")
        parts.append(f'<text class="lbl" x="{left - 8}" y="{y + 13}" text-anchor="end">{_esc(label[:34])}</text>')
        start = s.issued if s.issued is not None else s.planned
        end = s.end if s.end is not None else start
        if s.cmd.endswith("wait_for") and s.planned is not None and s.end is not None:
            start = s.planned
        cls = "bar" + (" bad" if s.i in fault_steps or not s.ok else " warn" if s.i in warn_steps else "")
        tip = (f"#{s.i} line {s.line} {s.cmd}: planned {fmt_time(s.planned)}, started {fmt_time(s.issued)}, "
               f"late {fmt_time(s.late, True)}")
        if start is not None and end is not None:
            w = max(x(end) - x(start), 2.5)
            parts.append(f'<rect class="{cls}" x="{x(start):.1f}" y="{y + 4}" width="{w:.1f}" height="10" rx="2"><title>{_esc(tip)}</title></rect>')
        if s.planned is not None:
            cx, cy = x(s.planned), y + 9
            parts.append(f'<path class="plan" d="M{cx:.1f} {cy - 6} l5 6 l-5 6 l-5 -6 z"><title>{_esc("planned " + fmt_time(s.planned))}</title></path>')
    parts.append('</svg>')
    note = ""
    if len(body) > CHART_ROWS:
        note = f'<p class="note">The chart shows the first {CHART_ROWS} of {len(body)} body steps.</p>'
    legend = ('<p class="legend"><span class="key plan-key"></span>planned time '
              '<span class="key bar-key"></span>step (start to end; a wait: plan to edge) '
              '<span class="key warn-key"></span>step with a warning '
              '<span class="key bad-key"></span>failed step '
              '<span class="key span-key"></span>task</p>')
    return "".join(parts) + legend + note


def _late_svg(steps: List[_Step]) -> str:
    """How late each step started, as bars (the timeline's axis cannot show microseconds against milliseconds)."""
    rows = [s for s in steps if s.section == "body" and s.late is not None][:CHART_ROWS]
    if not rows:
        return ""
    peak = max(max(abs(s.late or 0) for s in rows), 1e-9)
    unit, scale = _axis_unit(peak)
    left, right, top, bar = 190, 24, 6, 14
    width = 940
    height = top + (bar + 4) * len(rows) + 24
    plot = width - left - right
    parts = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="Lateness per step" xmlns="http://www.w3.org/2000/svg">']
    for n, s in enumerate(rows):
        y = top + (bar + 4) * n
        w = max(abs(s.late or 0) / peak * plot, 1.0)
        label = f"#{s.i} L{s.line} {s.cmd}" + (f" [{s.task}]" if s.task else "")
        parts.append(f'<text class="lbl" x="{left - 8}" y="{y + 11}" text-anchor="end">{_esc(label[:34])}</text>')
        parts.append(f'<rect class="bar late-{_esc(s.level or "none")}" x="{left}" y="{y}" width="{w:.1f}" height="{bar}" rx="2">'
                     f'<title>{_esc(fmt_time(s.late, True))} late</title></rect>')
        parts.append(f'<text class="axis" x="{left + w + 5:.1f}" y="{y + 11}">{_esc(fmt_time(s.late, True))}</text>')
    parts.append(f'<text class="axis" x="{left + plot}" y="{top + (bar + 4) * len(rows) + 16}" text-anchor="end">'
                 f'bar length: how late the step started after its planned time (full width = {_esc(_fmt_tick(peak / scale))} {unit})</text>')
    parts.append('</svg>')
    return "".join(parts)


# ---- sections of a run -------------------------------------------------------------------------------------

def _table(head: Sequence[str], rows: Iterable[Sequence[str]], cls: str = "") -> str:
    h = "".join(f"<th>{_esc(c)}</th>" for c in head)
    body = "".join("<tr>" + "".join(c if c.startswith("<td") else f"<td>{_esc(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f'<table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table>'


def _num_td(text: str, cls: str = "") -> str:
    return f'<td class="num {cls}">{_esc(text)}</td>'


def _faults_html(doc: Mapping[str, Any]) -> str:
    faults = _list(doc.get("faults"))
    if not faults:
        return ""
    items = []
    for f in faults:
        sev = _fault_severity(f)
        where = _where(doc, f.get("line"))
        src = _source_line(doc, f.get("line")) if isinstance(f.get("line"), int) else ""
        meta = ", ".join(x for x in (
            f"category {f.get('cat')}" if f.get("cat") else "",
            f"step {f.get('step')}" if f.get("step") is not None else "",
            f"code {f.get('code')}" if f.get("code") else "",
            f"policy: {f.get('action')}" + (f" ({f.get('level')})" if f.get("level") else "") if f.get("action") else "") if x)
        items.append(
            f'<li class="{"bad" if sev == "fault" else "warn"}">{_badge(sev, "bad" if sev == "fault" else "warn")} '
            f'<span class="where">{_esc(where)}</span> {_esc(f.get("message", ""))}'
            + (f'<pre class="src">{_esc(src)}</pre>' if src else "") + f'<span class="meta">{_esc(meta)}</span></li>')
    return f'<h4>Faults</h4><ul class="faults">{"".join(items)}</ul>'


def _checks_html(doc: Mapping[str, Any]) -> str:
    checks = _list(doc.get("checks"))
    if not checks:
        return ""
    rows = []
    for c in checks:
        ok = c.get("ok") is not False
        rows.append((f'<td>{_badge("ok" if ok else "FAILED", "ok" if ok else "bad")}</td>', _where(doc, c.get("line")), str(c.get("message", ""))))
    return "<h4>Checks</h4>" + _table(["", "where", "message"], rows)


def _steps_html(steps: List[_Step], has_capture: bool) -> str:
    if not steps:
        return "<p class=\"note\">The run listed no steps.</p>"
    tasked = any(s.task for s in steps)
    head = ["#", "line", "section"] + (["task"] if tasked else []) + ["command", "level", "planned", "actual", "late"]
    if has_capture:
        head += ["measured", "error"]
    head.append("notes")
    rows = []
    for s in steps:
        late_cls = ""
        if s.late is not None and s.late > 50e-6:
            late_cls = "warn"
        if not s.ok:
            late_cls = "bad"
        cells = [_num_td(str(s.i)), _num_td(str(s.line)), s.section] + ([s.task or "body"] if tasked else []) + [
            s.cmd, s.level or "-", _num_td(fmt_time(s.planned)), _num_td(fmt_time(s.issued)), _num_td(fmt_time(s.late, True), late_cls)]
        if has_capture:
            cells += [_num_td(fmt_time(s.measured)), _num_td(fmt_time(s.error, True))]
        cells.append(", ".join(s.notes))
        rows.append(cells)
    worst = max((s.late for s in steps if s.late is not None), default=None)
    foot = f'<p class="note">Worst lateness: {_esc(fmt_time(worst))}. "actual" is when the step started; times count from the start of the step\'s section (setup, body or finally).</p>' if worst is not None else ""
    return _table(head, rows, "steps") + foot


def _task_outcome(t: Mapping[str, Any]) -> str:
    for k in ("outcome", "end"):                # the SDK saves "outcome", the pod's own result calls it "end"
        if isinstance(t.get(k), str):
            return t[k]
    return "-"


def _tasks_html(doc: Mapping[str, Any]) -> str:
    tasks = _list(doc.get("tasks"))
    if not tasks:
        return ""
    rows = [(_num_td(str(_int(t, "task"))), str(t.get("name") or "-"), _num_td(str(_int(t, "line"))), _num_td(fmt_time(_sec(t, "start"))),
             _num_td(fmt_time(_sec(t, "end"))), _task_outcome(t))
            for t in tasks]
    return "<h4>Tasks</h4>" + _table(["task", "name", "line", "start", "end", "outcome"], rows)


def _monitors_html(doc: Mapping[str, Any]) -> str:
    out = ""
    mons = _list(doc.get("monitors"))
    if mons:
        rows = []
        for m in mons:
            extra = ", ".join(x for x in (
                f"{_int(m, 'slipped')} slipped (max {fmt_time(_sec(m, 'max_slip'))})" if _int(m, "slipped") else "",
                "tripped" if m.get("tripped") else "", f"reaction {fmt_time(_sec(m, 'reaction'))}" if m.get("tripped") and _sec(m, "reaction") is not None else "") if x)
            rows.append((_num_td(str(_int(m, "m"))), str(m.get("name") or "-"), _num_td(str(_int(m, "line"))), _num_td(fmt_time(_sec(m, "every"))),
                         str(m.get("on_fail", "")), _num_td(str(_int(m, "samples"))), _num_td(str(_int(m, "violations")), "bad" if _int(m, "violations") else ""),
                         _num_td(fmt_time(_sec(m, "first_violation"))), extra))
        out += "<h4>Monitors</h4>" + _table(["#", "name", "line", "every", "on fail", "samples", "violations", "first violation", ""], rows)
    ss = doc.get("safe_state")
    if isinstance(ss, dict):
        why = str(ss.get("reason", ""))
        if ss.get("monitor") is not None:
            why += f" (monitor {ss.get('monitor')})"
        bad = ss.get("ok") is False
        out += ('<h4>safe_state</h4><dl class="kv">'
                f"<dt>ran because</dt><dd>{_esc(why)}</dd><dt>trigger</dt><dd>{_esc(fmt_time(_sec(ss, 'trigger')))}</dd>"
                f"<dt>first effect</dt><dd>{_esc(fmt_time(_sec(ss, 'first_effect')))}</dd><dt>reaction</dt><dd>{_esc(fmt_time(_sec(ss, 'reaction')))}</dd>"
                f"<dt>result</dt><dd>{_badge('failed' if bad else 'ok', 'bad' if bad else 'ok')}"
                + (f" {_int(ss, 'failed_steps')} step(s) failed" if bad else "")
                + (f", {_int(ss, 'ignored')} later trip(s) ignored" if _int(ss, "ignored") else "") + "</dd></dl>")
    md = _list(doc.get("max_duration"))
    if md:
        rows = [(_num_td(str(_int(m, "line"))), str(m.get("output", "")), _num_td(fmt_time(_sec(m, "limit"))), _num_td(fmt_time(_sec(m, "set"))),
                 _num_td(fmt_time(_sec(m, "reset"))), "expired" if m.get("expired") else "at run end" if m.get("at_run_end") else "reset in time",
                 "ok" if m.get("reset_ok", True) is not False else "reset failed") for m in md]
        out += "<h4>max_duration</h4>" + _table(["line", "output", "limit", "set", "reset", "how", "reset"], rows)
    link = doc.get("link")
    if isinstance(link, dict) and (link.get("lost") or _sec(link, "timeout") is not None):
        lost = link.get("lost")
        lost_txt = f"{lost} at {fmt_time(_sec(link, 'lost_at', 'lost'))}" if lost else "no"
        out += ('<h4>Link</h4><dl class="kv">'
                f"<dt>heartbeat</dt><dd>{_esc(fmt_time(_sec(link, 'timeout')) if _sec(link, 'timeout') else 'off')}</dd>"
                f"<dt>last command seen</dt><dd>{_esc(fmt_time(_sec(link, 'last_seen')))}</dd>"
                f"<dt>lost</dt><dd>{_esc(lost_txt)}</dd></dl>")
    return out


def _timing_html(doc: Mapping[str, Any]) -> str:
    t = doc.get("timing")
    if not isinstance(t, dict):
        return ""
    kv: List[Tuple[str, str]] = [("hard steps", str(_int(t, "hard_steps"))), ("bounded steps", str(_int(t, "bounded_steps")))]
    ml = _sec(t, "max_late")
    if ml is not None:
        kv.append(("worst lateness", fmt_time(ml) + (f" (step {t.get('max_late_step')})" if t.get("max_late_step") is not None else "")))
    mm = _sec(t, "max_masked")
    if mm is not None:
        kv.append(("interrupts off up to", fmt_time(mm)))
    if t.get("misses") is not None:
        kv.append(("timing misses", f"{t.get('misses')}" + (f" of {t.get('max_misses')} allowed" if t.get("max_misses") is not None else "")))
    if t.get("load_pct") is not None:
        kv.append(("pod load", f"{t.get('load_pct')} %"))
    fp = t.get("fpga")
    if isinstance(fp, dict):
        if fp.get("ppm") is not None:
            kv.append(("FPGA clock vs sequence clock", f"{fp.get('ppm')} ppm"))
        if isinstance(fp.get("broken"), dict):
            kv.append(("hard guarantee", f"broken: {_int(fp['broken'], 'off_plan')} step(s) off plan, largest miss {_int(fp['broken'], 'off_max_ns')} ns"))
    elif _int(t, "hard_steps"):
        kv.append(("FPGA clock", "not synced: the hard steps ran bounded"))
    return "<h4>Timing</h4><dl class=\"kv\">" + "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in kv) + "</dl>"


def _source_html(doc: Mapping[str, Any]) -> str:
    prog = doc.get("program") or {}
    src = str(prog.get("source") or "")
    if not src:
        return ""
    off = _int(prog, "line_offset")
    marked = {f.get("line") for f in _list(doc.get("faults")) if isinstance(f.get("line"), int)}
    marked |= {c.get("line") for c in _list(doc.get("checks")) if c.get("ok") is False}
    lines = []
    for n, text in enumerate(src.rstrip("\n").split("\n"), 1):
        ln = n + off
        lines.append(f'<span class="ln{" hit" if ln in marked else ""}"><i>{ln}</i>{_esc(text)}\n</span>')
    return f'<details class="source"><summary>Source of {_esc(prog.get("name") or "the program")}</summary><pre>{"".join(lines)}</pre></details>'


def _run_html(doc: Mapping[str, Any], heading: str, rid: str) -> str:
    verdict = str(doc.get("verdict") or "passed")
    prog = doc.get("program") or {}
    steps = _steps(doc)
    reason = str(doc.get("verdict_reason") or "")
    meta = [("function", str(prog.get("name") or "-")), ("file", str(prog.get("filename") or "-"))]
    if doc.get("simulated"):
        meta.append(("how", "simulated on the host (no pod ran it)"))
    elif doc.get("firmware"):
        meta.append(("pod firmware", str(doc.get("firmware"))))
    if isinstance(doc.get("arguments"), dict) and doc["arguments"]:
        meta.append(("arguments", ", ".join(f"{k}={v}" for k, v in doc["arguments"].items())))
    meta.append(("t0", "an edge on a pin" if doc.get("t0_source") == "start_on" else "timer"))
    if doc.get("status") not in (None, "done"):
        meta.append(("status", str(doc.get("status"))))
    if doc.get("value") is not None:
        meta.append(("returned", json.dumps(doc.get("value"))))
    cap = doc.get("capture") if isinstance(doc.get("capture"), dict) else None
    if cap:
        meta.append(("capture", f"{cap.get('la_samples', 0)} LA samples" + (f" at {float(cap['la_rate_hz']) / 1e6:.3g} MS/s" if cap.get("la_rate_hz") else "")))
    parts = [f'<section class="run" id="{rid}"><h3>{_esc(heading)} {_badge(verdict)}</h3>']
    if reason:
        parts.append(f'<p class="reason">{_esc(reason)}</p>')
    parts.append('<dl class="kv">' + "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in meta) + "</dl>")
    parts.append(_faults_html(doc))
    parts.append(_checks_html(doc))
    parts.append("<h4>Steps</h4>" + _steps_html(steps, any(s.measured is not None for s in steps)))
    chart = _timeline_svg(doc, steps)
    if chart:
        parts.append("<h4>Timing chart</h4>" + chart)
        late = _late_svg(steps)
        if late:
            parts.append("<h4>Lateness</h4>" + late)
    parts.append(_tasks_html(doc))
    parts.append(_monitors_html(doc))
    parts.append(_timing_html(doc))
    parts.append(_source_html(doc))
    parts.append("</section>")
    return "".join(parts)


# ---- the report --------------------------------------------------------------------------------------------

@dataclass
class TestEntry:
    """One test of a session and the sequence runs it made. ``outcome`` is pytest's (``passed``, ``failed``,
    ``error``, ``skipped``); a file given on the command line is an entry whose outcome is the run's verdict."""

    __test__ = False                   # not a pytest test class, whatever the name says

    name: str
    outcome: str
    docs: List[Dict[str, Any]] = field(default_factory=list)
    duration: Optional[float] = None
    reason: str = ""


_CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1c2330;--mute:#5d6b82;--line:#d9dee7;--card:#f6f8fb;--ok:#1a7f4b;--bad:#c62828;--warn:#9a6700;--bar:#2f6fdb;--span:#e8eef9;--plan:#1c2330}
@media(prefers-color-scheme:dark){:root{--bg:#10151d;--fg:#e4e9f1;--mute:#9aa8bd;--line:#2b3442;--card:#171e29;--ok:#4cc38a;--bad:#ff7b72;--warn:#e3b341;--bar:#6ea0ff;--span:#1c2740;--plan:#e4e9f1}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1000px;margin:0 auto;padding:24px 16px 48px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0}h3{font-size:15px;margin:16px 0 6px}h4{font-size:13px;margin:16px 0 6px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em}
.sub{color:var(--mute);margin:0 0 16px}.summary{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0 20px}.summary .badge{font-size:13px;padding:3px 10px}
details.test{border:1px solid var(--line);border-radius:8px;margin:10px 0;background:var(--card)}details.test>summary{cursor:pointer;padding:10px 14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
details.test>summary h2{flex:1;min-width:220px;font-weight:600;word-break:break-all}.dur{color:var(--mute);font-size:12px}.inner{padding:0 14px 14px;border-top:1px solid var(--line);background:var(--bg)}
.badge{display:inline-block;border-radius:10px;padding:1px 8px;font-size:12px;font-weight:600;border:1px solid currentColor;vertical-align:middle}.badge.ok{color:var(--ok)}.badge.bad{color:var(--bad)}.badge.warn{color:var(--warn)}.badge.mute{color:var(--mute)}
table{border-collapse:collapse;width:100%;font-size:13px;margin:4px 0}th,td{text-align:left;padding:3px 8px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--mute);font-weight:600;white-space:nowrap}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}td.warn{color:var(--warn);font-weight:600}td.bad{color:var(--bad);font-weight:600}
.table-wrap{overflow-x:auto}dl.kv{display:grid;grid-template-columns:max-content 1fr;gap:2px 16px;margin:4px 0}dl.kv dt{color:var(--mute)}dl.kv dd{margin:0}
ul.faults{list-style:none;margin:0;padding:0}ul.faults li{border-left:3px solid var(--line);padding:4px 10px;margin:6px 0}ul.faults li.bad{border-color:var(--bad)}ul.faults li.warn{border-color:var(--warn)}
.where{font-family:ui-monospace,Menlo,Consolas,monospace;font-weight:600}.meta{display:block;color:var(--mute);font-size:12px}pre.src{margin:4px 0;padding:4px 8px;background:var(--card);border-radius:4px;font-size:12px;overflow-x:auto}
.reason{margin:2px 0 8px;color:var(--mute)}.note{color:var(--mute);font-size:12px;margin:4px 0}svg.chart{width:100%;height:auto;display:block;margin:4px 0}
svg .grid{stroke:var(--line);stroke-width:1}svg .lane{stroke:var(--line);stroke-width:1}svg .axis{fill:var(--mute);font-size:11px}svg .lbl{fill:var(--fg);font-size:11px;font-family:ui-monospace,Menlo,Consolas,monospace}
svg .bar{fill:var(--bar)}svg .bar.warn{fill:var(--warn)}svg .bar.bad{fill:var(--bad)}svg .plan{fill:none;stroke:var(--plan);stroke-width:1.2}svg .span{fill:var(--span)}svg .trip{stroke:var(--bad);stroke-dasharray:4 3}svg .trip-label{fill:var(--bad)}
svg .late-hard{fill:var(--ok)}svg .late-bounded{fill:var(--bar)}svg .late-best_effort{fill:var(--warn)}
.legend{font-size:12px;color:var(--mute);margin:2px 0}.key{display:inline-block;width:12px;height:10px;margin:0 4px 0 10px;vertical-align:middle;border-radius:2px}.plan-key{border:1.2px solid var(--plan);transform:rotate(45deg) scale(.8)}.bar-key{background:var(--bar)}.warn-key{background:var(--warn)}.bad-key{background:var(--bad)}.span-key{background:var(--span);border:1px solid var(--line)}
details.source summary{cursor:pointer;color:var(--mute);margin-top:14px}details.source pre{background:var(--card);padding:8px;border-radius:6px;overflow-x:auto;font-size:12px;margin:6px 0}.ln i{display:inline-block;width:3.2em;color:var(--mute);font-style:normal;text-align:right;padding-right:10px;user-select:none}.ln.hit{background:rgba(198,40,40,.18)}
footer{color:var(--mute);font-size:12px;margin-top:32px}
"""


def _wrap_tables(page: str) -> str:
    return page.replace("<table", '<div class="table-wrap"><table').replace("</table>", "</table></div>")


def render_report(entries: Sequence[TestEntry], title: str = "BenchPod sequence report",
                  generated: Optional[str] = None) -> str:
    """The report as one HTML string. ``generated`` is the line under the title (default: now, local time)."""
    when = generated if generated is not None else time.strftime("%Y-%m-%d %H:%M:%S")
    counts: Dict[str, int] = {}
    runs = 0
    for e in entries:
        counts[e.outcome] = counts.get(e.outcome, 0) + 1
        runs += len(e.docs)
    summary = "".join(f'<span class="badge {_verdict_class(k)}">{v} {_esc(k)}</span>' for k, v in sorted(counts.items(), key=lambda kv: (kv[0] != "failed", kv[0])))
    body = []
    for n, e in enumerate(entries):
        failing = e.outcome in ("failed", "error")
        dur = f'<span class="dur">{_esc(fmt_time(e.duration))}</span>' if e.duration is not None else ""
        inner = []
        if e.reason:
            inner.append(f'<p class="reason">{_esc(e.reason)}</p>')
        for k, doc in enumerate(e.docs):
            prog = doc.get("program") or {}
            attempts = _list(doc.get("attempts"))
            label = str(prog.get("name") or "sequence")
            if len(e.docs) > 1:
                label = f"{k + 1}. {label}"
            for a, att in enumerate(attempts, 1):
                att = {**att, "program": prog, "firmware": doc.get("firmware"), "arguments": doc.get("arguments")}
                inner.append(_run_html(att, f"{label}, attempt {a} of {len(attempts) + 1}", f"t{n}r{k}a{a}"))
            inner.append(_run_html(doc, label + (f", attempt {len(attempts) + 1} of {len(attempts) + 1}" if attempts else ""), f"t{n}r{k}"))
        body.append(f'<details class="test"{" open" if failing or len(entries) == 1 else ""}><summary><h2>{_esc(e.name)}</h2>'
                    f'{_badge(e.outcome)}{dur}</summary><div class="inner">{"".join(inner)}</div></details>')
    page = (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{_esc(title)}</title><style>{_CSS}</style></head><body><main>'
            f'<h1>{_esc(title)}</h1><p class="sub">{_esc(when)}: {len(entries)} {"test" if len(entries) == 1 else "tests"}, {runs} sequence {"run" if runs == 1 else "runs"}</p>'
            f'<div class="summary">{summary}</div>{"".join(body) or "<p>No sequence runs.</p>"}'
            f'<footer>Made by embeddedci (pytest --benchpod-html, or python -m embeddedci.benchpod.sequences.report). Times count from the start of each run\'s body unless a table says otherwise.</footer>'
            f'</main></body></html>\n')
    return _wrap_tables(page)


def write_report(path: Any, entries: Sequence[TestEntry], title: str = "BenchPod sequence report",
                 generated: Optional[str] = None) -> str:
    """Write :func:`render_report` to ``path`` (folders are created); returns the path."""
    p = os.fspath(path)
    parent = os.path.dirname(os.path.abspath(p))
    os.makedirs(parent, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(render_report(entries, title, generated))
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m embeddedci.benchpod.sequences.report",
        description="Make an HTML report of saved sequence runs (SequenceResult.save, or the seq/<n>-<name>.seq.json.gz "
                    "files of a test run folder). One self-contained file; no pod needed.")
    ap.add_argument("runs", nargs="+", metavar="RUN.seq.json.gz", help="saved runs, one report section each")
    ap.add_argument("-o", "--output", required=True, metavar="FILE.html", help="where to write the report")
    ap.add_argument("--title", default="BenchPod sequence report")
    args = ap.parse_args(argv)
    entries = []
    for p in args.runs:
        try:
            doc = load_document(p)
        except (OSError, ValueError) as exc:
            print(f"report: {exc}", file=sys.stderr)
            return 2
        entries.append(TestEntry(os.path.basename(p), str(doc.get("verdict") or "passed"), [doc]))
    path = write_report(args.output, entries, args.title)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":      # pragma: no cover
    raise SystemExit(main())
