"""The SDK's sequence results and plans as the MCP tools' compact models (run_sequence, check_sequence)."""

from __future__ import annotations

from typing import Any, List, Optional

from . import models as m

#: Findings the timing summary reports when the pod's own load is this high (percent of the body).
_HIGH_LOAD_PCT = 60.0


def us(seconds: Optional[float]) -> Optional[float]:
    return None if seconds is None else round(seconds * 1e6, 1)


def _t(seconds: Optional[float]) -> str:
    """A time for the summary: microseconds below 1 ms, else milliseconds."""
    if seconds is None:
        return "?"
    return f"{seconds * 1e6:.0f} us" if abs(seconds) < 1e-3 else f"{seconds * 1e3:.2f} ms"


def _fpga_row(f: Any) -> m.SequenceFpgaRow:
    broken = f.broken
    return m.SequenceFpgaRow(
        ppm=f.ppm, lead_min_ns=f.lead_min_ns, lead_min_step=f.lead_min_step, slack_ns=f.slack_ns,
        broken=None if broken is None else {"off_plan": broken.off_plan, "flags": broken.flags,
                                            "not_applied": broken.not_applied, "failed": broken.failed,
                                            "off_max_ns": broken.off_max_ns})


def _timing_health(t: Any) -> List[str]:
    out: List[str] = []
    broken = None if t.fpga is None else t.fpga.broken
    if broken is not None:
        out.append(f"hard guarantee broken: {broken.off_plan} step(s) off plan (worst {broken.off_max_ns} ns), "
                   f"{broken.not_applied} not applied, {broken.failed} failed; those steps carry a timing fault "
                   "with guarantee_broken (fails by default)")
    if t.misses:
        over = t.max_misses is not None and t.misses > t.max_misses
        out.append(f"{t.misses} timing miss(es)" + (f", over max_misses={t.max_misses}: the pod stopped the body"
                                                     if over else
                                                     (f" (max_misses={t.max_misses})" if t.max_misses is not None
                                                      else "")))
    if t.load_pct is not None and t.load_pct >= _HIGH_LOAD_PCT:
        out.append(f"pod load {t.load_pct:.0f} % of the body: steps and monitor samples may run late")
    if t.late_decisions:
        out.append(f"{t.late_decisions} decision(s) came late and moved the timeline "
                   f"(largest {_t(t.late_decision_max)})")
    yi = t.yield_info
    if yi is not None and yi.busy:
        out.append(f"{yi.busy} command(s) waited until the run ended (busy_kind {yi.busy_kind}); with monitors "
                   "running, ping and status are answered between samples only when every is 400 us or more")
    return out


def _timing_row(t: Any) -> m.SequenceTimingRow:
    yi = t.yield_info
    return m.SequenceTimingRow(
        bounded_steps=t.bounded_steps, hard_steps=t.hard_steps, max_late_us=us(t.max_late),
        max_late_step=t.max_late_step, max_masked_us=us(t.max_masked), misses=t.misses, max_misses=t.max_misses,
        load_pct=t.load_pct, monitor_us=None if t.monitor_ns is None else round(t.monitor_ns / 1e3, 1),
        yields=t.yields, late_decisions=t.late_decisions, late_decision_max_us=us(t.late_decision_max),
        fpga=None if t.fpga is None else _fpga_row(t.fpga),
        yield_info=None if yi is None else m.SequenceYieldRow(
            tick=yi.tick, mon_sleep=yi.mon_sleep, served=yi.served, busy=yi.busy, busy_kind=yi.busy_kind,
            serve_max_ns=yi.serve_max_ns),
        health=_timing_health(t))


def _step_row(s: Any) -> m.SequenceStepRow:
    return m.SequenceStepRow(
        i=s.i, line=s.line, section=s.section, command=s.cmd, planned_us=us(s.planned), issued_us=us(s.issued),
        late_us=us(s.late), ok=s.ok, level=s.level, resource=s.resource, effect_us=us(s.effect),
        masked_us=us(s.masked), late_ns=s.late_ns, conflict_with=s.conflict_with, trigger=s.trigger,
        chained=s.chained, measured_us=us(s.measured), error_us=us(s.error),
        measured_width_us=us(s.measured_width), measured_end_us=us(s.measured_end), measured_ok=s.measured_ok,
        tol_us=us(s.tol), iter=list(s.iter), after_decision=s.after_decision, after_edge=s.after_edge,
        wait=s.wait_kind, edge_time_us=us(s.edge_time), waited_us=us(s.waited),
        expired=s.expired, ran_bounded=s.ran_bounded, guarantee_broken=s.guarantee_broken, data=s.data,
        task=s.task, collided_with=None if s.collided_with is None else {"task": s.collided_with.task,
                                                                         "i": s.collided_with.i})


def _fault_row(f: Any) -> m.SequenceFaultRow:
    return m.SequenceFaultRow(
        category=f.cat, owner=f.owner, line=f.line, step=f.step, code=f.code, message=f.message, action=f.action,
        monitor=f.monitor, task=f.task, guarantee_broken=f.guarantee_broken,
        max_misses_exceeded=f.max_misses_exceeded)


def _task_row(t: Any) -> m.SequenceTaskRow:
    return m.SequenceTaskRow(task=t.task, name=t.name, line=t.line, start_us=us(t.start), end_us=us(t.end),
                             outcome=t.outcome)


def _monitor_row(x: Any) -> m.SequenceMonitorRow:
    return m.SequenceMonitorRow(
        m=x.m, name=x.name, line=x.line, every_us=us(x.every), on_fail=x.on_fail, confirm=x.confirm,
        samples=x.samples, violations=x.violations, read_errors=x.read_errors,
        first_violation_us=us(x.first_violation), first_value=list(x.first_value), min=list(x.min),
        max=list(x.max), max_gap_us=us(x.max_gap), slipped=x.slipped, max_slip_us=us(x.max_slip),
        tripped=x.tripped, reaction_us=us(x.reaction))


def _truncated(tr: Any) -> Optional[dict]:
    if tr is None or not tr.dropped:
        return None
    return {"dropped": tr.dropped, "per_step": [
        {"i": s.i, "count": s.count, "faults": s.faults, "late_min_us": us(s.late_min),
         "late_max_us": us(s.late_max), "late_mean_us": us(s.late_mean)} for s in tr.per_step]}


def summary(result: Any) -> str:
    """What to read first: the verdict and why, the faults that failed the run (line numbers are in the
    `source` text), what safe_state did and what is wrong with the timing."""
    lines = [f"{result.verdict} (status {result.status})" + (f": {result.verdict_reason}" if result.verdict_reason else "")]
    for f in result.faults:
        if f.action in ("fail", "") or f.action.startswith("retry"):
            where = f" at line {f.line}" if f.line else ""
            lines.append(f"fault {f.cat} ({f.owner}){where}: {f.message}".rstrip(": "))
    for t in result.tasks:
        if not t.done:
            who = f"task {t.task} '{t.name}'" if t.name else f"task {t.task}"
            if t.failed:
                lines.append(f"{who} (line {t.line}) failed at {_t(t.end)}: its fault stopped the body and every "
                             "other task")
            else:
                lines.append(f"{who} (line {t.line}) was cancelled at {_t(t.end)} before its last step")
    for s in result.steps:
        if s.collided_with is not None:
            lines.append(f"step {s.i} (line {s.line}) waited for step {s.collided_with.i} of "
                         + (f"task {s.collided_with.task}" if s.collided_with.task else "the body")
                         + " (both needed the pod at once)")
    mons = {x.m: x for x in result.monitors}
    ss = result.safe_state
    if ss is not None:
        who = ""
        if ss.monitor is not None:
            x = mons.get(ss.monitor)
            who = f" '{x.name}'" if x is not None and x.name else f" {ss.monitor}"
            if x is not None:
                who += f" (line {x.line})"
        text = f"run tripped: reason {ss.reason}{who}"
        if ss.trigger is not None:
            text += f" at {_t(ss.trigger)}"
        text += f"; safe_state first effect {_t(ss.first_effect)}, reaction {_t(ss.reaction)}"
        if not ss.ok:
            text += f"; {ss.failed_steps} safe_state step(s) FAILED"
        lines.append(text)
    for x in result.monitors:
        if ss is None and (x.violations or x.tripped):
            lines.append(f"monitor {x.name or x.m} (line {x.line}): {x.violations} of {x.samples} samples failed, "
                         f"first at {_t(x.first_violation)}, on_fail={x.on_fail}")
    for d in result.max_duration:
        if d.expired:
            lines.append(f"max_duration of {d.output} (line {d.line}) expired: held past {_t(d.limit)}, "
                         f"put back {_t(d.late)} after the limit")
    lk = result.link
    if lk is not None and lk.lost:
        lines.append(f"link lost ({lk.lost}) at {_t(lk.lost_at)}")
    if result.timing is not None:
        lines += _timing_health(result.timing)
    return "\n".join(lines)


def render_run(result: Any, notes: List[str], capture_row: Any, check_outcomes: Any) -> m.SequenceRunResult:
    late = [s for s in result.steps if s.late is not None]
    worst = max(late, key=lambda s: s.late or 0.0, default=None)
    t = result.timing
    start = result.start_on
    lk = result.link
    ss = result.safe_state
    return m.SequenceRunResult(
        summary=summary(result), status=result.status, verdict=result.verdict, value=result.value,
        steps=[_step_row(s) for s in result.steps],
        faults=[_fault_row(f) for f in result.faults],
        checks=[m.SequenceCheckRow(line=c.line, ok=c.ok, message=c.message) for c in result.checks],
        worst_late_us=None if worst is None else us(worst.late),
        worst_late_line=None if worst is None else worst.line,
        timing=None if t is None else _timing_row(t),
        trigger_out=None if result.trigger_out is None else m.SequenceTriggerOut(
            la=result.trigger_out.la, issued_us=us(result.trigger_out.issued),
            effect_us=us(result.trigger_out.effect), late_ns=result.trigger_out.late_ns,
            ok=result.trigger_out.ok, with_step=result.trigger_out.with_step),
        mark_steps=result.mark_steps, verdict_reason=result.verdict_reason,
        capture=capture_row, capture_checks=check_outcomes,
        monitors=[_monitor_row(x) for x in result.monitors], tasks=[_task_row(t) for t in result.tasks],
        safe_state=None if ss is None else m.SequenceSafeStateRow(
            reason=ss.reason, monitor=ss.monitor, trigger_us=us(ss.trigger), first_effect_us=us(ss.first_effect),
            reaction_us=us(ss.reaction), ok=ss.ok, failed_steps=ss.failed_steps, ignored=ss.ignored),
        link=None if lk is None else m.SequenceLinkRow(
            timeout_s=lk.timeout or None, last_seen_us=us(lk.last_seen), lost=lk.lost, lost_at_us=us(lk.lost_at)),
        max_duration=[m.SequenceMaxDurationRow(
            i=d.i, line=d.line, output=d.output, limit_us=us(d.limit), set_us=us(d.set), reset_us=us(d.reset),
            late_us=us(d.late), expired=d.expired, at_run_end=d.at_run_end, reset_ok=d.reset_ok)
            for d in result.max_duration],
        t0_source=result.t0_source,
        start_on=None if start is None else m.SequenceStartOn(
            la=start.la, edge=start.edge, timeout_s=start.timeout, seen=start.seen, waited_us=us(start.waited)),
        steps_truncated=_truncated(result.steps_truncated),
        attempts=result.attempt, run_id=result.run_id, table=result.timeline() if result.steps else "",
        warnings=notes)


def plan_step(s: Any) -> m.SequencePlanStep:
    return m.SequencePlanStep(
        i=s.i, line=s.line, section=s.section, command=s.cmd, planned_us=us(s.planned), request=s.request,
        refusal=s.refusal, level=s.level, resource=s.resource, effect_us=us(s.effect),
        conflict_with=s.conflict_with, chained=s.chained, loops=s.loops, after_edge=s.after_edge,
        after_decision=s.after_decision, wait=s.wait or None, max_duration_us=us(s.max_duration), task=s.task)


def plan_monitors(tl: Any) -> List[m.SequencePlanMonitor]:
    return [m.SequencePlanMonitor(m=x.m, name=x.name, line=x.line, read=x.read, every_us=us(x.every),
                                  cost_us=us(x.cost), load_pct=x.load_pct, on_fail=x.on_fail,
                                  confirm=x.confirm, scope=x.scope) for x in tl.monitors]


def plan_tasks(tl: Any) -> List[m.SequencePlanTask]:
    return [m.SequencePlanTask(task=t.task, name=t.name, line=t.line, join=t.join, start_us=us(t.start),
                               end_us=us(t.end), anchored=t.anchored) for t in tl.tasks]


def plan_conflicts(tl: Any) -> List[m.SequencePossibleConflict]:
    return [m.SequencePossibleConflict(i=c.i, task=c.task, other=c.other, other_task=c.other_task)
            for c in tl.conflicts_possible]


def plan_flow(tl: Any) -> List[m.SequenceFlowRow]:
    return [m.SequenceFlowRow(i=f.i, line=f.line, kind=f.kind, range=list(f.range) if f.range else None,
                              timeout_us=us(f.timeout), while_loop=f.while_loop, wait_for=f.wait_for,
                              fault=f.fault) for f in tl.flow]
