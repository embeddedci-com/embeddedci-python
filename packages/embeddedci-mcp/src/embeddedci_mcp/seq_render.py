"""The SDK's sequence results and plans as the MCP tools' compact models (run_sequence, check_sequence)."""

from __future__ import annotations

from typing import Any, List, Optional

from . import models as m

#: Findings the timing summary reports when the pod's own load is this high (percent of the body).
_HIGH_LOAD_PCT = 60.0


def us(seconds: Optional[float]) -> Optional[float]:
    return None if seconds is None else round(seconds * 1e6, 1)


def _t(seconds: Optional[float]) -> str:
    """A time for the summary, in the unit that reads best (800 ns, 3.2 us, 10 ms)."""
    from embeddedci.benchpod.sequences.result import format_time

    return "?" if seconds is None else format_time(seconds)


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
        i=s.i, line=s.line, section=s.section, command=s.cmd, planned_us=us(s.planned), started_us=us(s.started),
        late_us=us(s.late), ok=s.ok, level=s.level, resource=s.resource, effect_us=us(s.effect),
        masked_us=us(s.masked), late_ns=s.late_ns, overlapped_with=s.overlapped_with, trigger=s.trigger,
        chained=s.chained, measured_us=us(s.measured), measured_offset_us=us(s.measured_offset),
        measured_width_us=us(s.measured_width), measured_end_us=us(s.measured_end), measured_ok=s.measured_ok,
        tol_us=us(s.tol), iter=list(s.iter), after_decision=s.after_decision, after_edge=s.after_edge,
        wait=s.wait_kind, event_time_us=us(s.event_time), waited_us=us(s.waited),
        expired=s.expired, ran_bounded=s.ran_bounded, guarantee_broken=s.guarantee_broken, value=s.reply,
        task=s.task, waited_for=None if s.waited_for is None else {"task": s.waited_for.task,
                                                                         "line": s.waited_for.line})


def _fault_fix(f: Any) -> str:
    """What to do about a fault: the catalog's MCP fix for its code, else the category's usual one."""
    if f.code:
        try:
            from embeddedci.benchpod.errors import error_catalog

            fix = ((error_catalog().get("codes", {}).get(f.code) or {}).get("fix") or {}).get("mcp")
            if fix:
                return str(fix)
        except Exception:  # pragma: no cover - a catalog that cannot be read adds no fix
            pass
    return _CATEGORY_FIX.get(f.category, "")


#: The usual next step for a fault category that has no BP code.
_CATEGORY_FIX = {
    "timing": "a step started late: allow it with faults={'timing': 'warn'}, give the steps more room, or use a command that runs bounded",
    "expect": "the device did not do what the check expects: look at the capture and the device's own log",
    "wait_timeout": "the device did not answer in time: check its wiring and power, or give the wait more time",
    "deadline": "the code inside the deadline did not finish in time: give it more time or look at what it waits for",
}


def _fault_row(f: Any) -> m.SequenceFaultRow:
    return m.SequenceFaultRow(
        category=f.category, owner=f.owner, line=f.line, step=f.step, code=f.code, message=f.message, action=f.action,
        monitor=f.monitor, task=f.task, fix=_fault_fix(f), guarantee_broken=f.guarantee_broken,
        max_misses_exceeded=f.max_misses_exceeded)


def _task_row(t: Any) -> m.SequenceTaskRow:
    return m.SequenceTaskRow(name=t.name, line=t.line, start_us=us(t.start), end_us=us(t.end),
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
    """What to read first: the verdict with the numbers or the first failing fault and its fix, then the tasks,
    safe_state, monitors and timing problems (lines refer to the `source` text)."""
    failing = [f for f in result.faults if f.action in ("fail", "") or f.action.startswith(("fail", "retry"))]
    levels = ", ".join(f"{n} {lv}" for lv, n in result.levels.items())
    nsteps = len([s for s in result.steps if s.section == "body"]) or len(result.steps)
    if result.verdict == "passed":
        bits = [f"{nsteps} steps" + (f" ({levels})" if levels else "")]
        w = result.worst_late
        if w is not None and not result.simulated:
            bits.append(f"worst late {_t(w.late)} (line {w.line})")
        bits.append(f"{len(result.faults)} fault{'s' if len(result.faults) != 1 else ''}")
        end = max((s.planned for s in result.steps if s.section == "body" and s.planned is not None), default=None)
        if end is not None:
            bits.append(_t(end))
        head = "PASSED: " + ", ".join(bits)
    else:
        who = {"failed": " (device)", "error": " (bench)"}.get(result.verdict, "")
        head = result.verdict.upper() + who
        first = failing[0] if failing else None
        if first is not None:
            where = f"line {first.line}: " if first.line else ""
            code = f"{first.code} " if first.code else ""
            head += f": {where}{first.category}: {code}{first.message}".rstrip(": ")
            fix = _fault_fix(first)
            if fix:
                head += f". Fix: {fix}"
        elif result.verdict_reason:
            head += f": {result.verdict_reason}"
    lines = [head]
    for f in failing[1:]:
        where = f" at line {f.line}" if f.line else ""
        lines.append(f"fault {f.category} ({f.owner}){where}: {f.message}".rstrip(": "))
    for t in result.tasks:
        if not t.done:
            who = f"task '{t.name}'"
            if t.failed:
                lines.append(f"{who} (line {t.line}) failed at {_t(t.end)}: its fault stopped the body and every "
                             "other task")
            else:
                lines.append(f"{who} (line {t.line}) was cancelled at {_t(t.end)} before its last step")
    for s in result.steps:
        if s.waited_for is not None:
            lines.append(f"line {s.line} waited for line {s.waited_for.line} ({s.waited_for.task}): both needed "
                         "the pod at once")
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
    for fs in result.fault_sets:
        lines.append(f"fault set '{fs.get('name')}' (line {fs.get('line')}): {fs.get('switch_count', 0)} switch(es)"
                     + (f", {fs['noop']} no-op" if fs.get("noop") else ""))
    for st in result.stimuli:
        if st.get("started") is False:
            lines.append(f"stimulus {st.get('target')} (line {st.get('line')}) never started")
        elif st.get("late_ticks"):
            lines.append(f"stimulus {st.get('target')} (line {st.get('line')}): {st['late_ticks']} late tick(s)")
    tick = result.sensor_tick
    if tick and tick.get("slipped"):
        lines.append(f"sensor tick ({tick.get('tick_hz')} Hz): {tick['slipped']} of {tick.get('ticks')} ticks more "
                     f"than 50 us late, worst {tick.get('max_slip_us')} us")
    cap = result.capture
    trig = None if cap is None else cap.trigger
    if trig is not None and trig.get("triggered") is False:
        lines.append(f"capture step: no {trig.get('kind')} edge on LA{trig.get('la')} within "
                     f"{_t((trig.get('timeout_us') or 0) / 1e6)}; the window ends at the timeout")
    if result.timing is not None:
        lines += _timing_health(result.timing)
    return "\n".join(lines)


#: How far a step of a level may start after its plan before it is worth a look, in seconds.
_LEVEL_BOUND = {"hard": 84e-9, "bounded": 2e-6}


def _needs_a_look(s: Any, faulted: set) -> bool:
    if not s.ok or s.line in faulted or s.waited_for is not None or s.wait_kind or s.expired:
        return True
    if s.guarantee_broken or s.ran_bounded or s.overlapped_with is not None:
        return True
    bound = _LEVEL_BOUND.get(s.level)
    return bound is not None and s.late is not None and s.late > bound


def render_run(result: Any, notes: List[str], capture_row: Any, check_outcomes: Any,
               steps: str = "problems") -> m.SequenceRunResult:
    late = [s for s in result.steps if s.late is not None]
    worst = max(late, key=lambda s: s.late or 0.0, default=None)
    t = result.timing
    start = result.start_on
    lk = result.link
    ss = result.safe_state
    faulted = {f.line for f in result.faults if f.line}
    listed = ([] if steps == "none" else list(result.steps) if steps == "all"
              else [s for s in result.steps if _needs_a_look(s, faulted)])
    return m.SequenceRunResult(
        summary=summary(result), status=result.status, verdict=result.verdict, value=result.value,
        steps=[_step_row(s) for s in listed], steps_listed=steps,
        faults=[_fault_row(f) for f in result.faults],
        program_checks=[m.SequenceCheckRow(line=c.line, ok=c.ok, message=c.message) for c in result.checks],
        prints=[m.SequencePrintRow(line=p.line, t_us=us(p.t), text=p.text, sec=p.sec, task=p.task) for p in result.prints],
        prints_dropped=result.prints_dropped,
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
        fault_sets=result.fault_sets, stimuli=result.stimuli, sensor_tick=result.sensor_tick,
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
        attempts=result.attempt, run_id=result.run_id, table=result.table() if result.steps else "",
        warnings=notes)


def plan_step(s: Any, debug: bool = False) -> m.SequencePlanStep:
    return m.SequencePlanStep(
        i=s.i, line=s.line, section=s.section, command=s.cmd, planned_us=us(s.planned), request=s.request if debug else {},
        refusal=s.refusal, level=s.level, resource=s.resource, effect_us=us(s.effect),
        overlapped_with=s.overlapped_with, chained=s.chained, loops=s.loops, after_edge=s.after_edge,
        after_decision=s.after_decision, wait=s.wait or None, max_duration_us=us(s.max_duration), task=s.task)


def plan_monitors(tl: Any) -> List[m.SequencePlanMonitor]:
    return [m.SequencePlanMonitor(m=x.m, name=x.name, line=x.line, read=x.read, every_us=us(x.every),
                                  cost_us=us(x.cost), load_pct=x.load_pct, on_fail=x.on_fail,
                                  confirm=x.confirm, scope=x.scope) for x in tl.monitors]


def plan_tasks(tl: Any) -> List[m.SequencePlanTask]:
    return [m.SequencePlanTask(name=t.name, line=t.line, cancel_at_end=t.cancel_at_end, start_us=us(t.start),
                               end_us=us(t.end), anchored=t.anchored) for t in tl.tasks]


def plan_conflicts(tl: Any) -> List[m.SequencePossibleConflict]:
    return [m.SequencePossibleConflict(line=c.line, task=c.task, other_line=c.other_line, other_task=c.other_task)
            for c in tl.possible_conflicts]


def plan_flow(tl: Any) -> List[m.SequenceFlowRow]:
    return [m.SequenceFlowRow(i=f.i, line=f.line, kind=f.kind, range=list(f.range) if f.range else None,
                              timeout_us=us(f.timeout), while_loop=f.while_loop, wait_for=f.wait_for,
                              fault=f.fault) for f in tl.flow]


def drop_debug(result: m.SequenceRunResult) -> None:
    """Take the executor's own numbers out of a run result (``detail="debug"`` keeps them)."""
    t = result.timing
    if t is None:
        return
    t.yield_info = None
    if t.fpga is not None:
        t.fpga.lead_min_ns = None
        t.fpga.lead_min_step = None
        t.fpga.slack_ns = None
