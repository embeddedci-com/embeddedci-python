# Timed sequences: reference

Timing levels, run options, the result and the limits. For a guided start see the [tutorial](sequences.md).

## Timing levels

Every step of the timed body runs at one of three levels, and the result says which:

| Level | What happens at the step's deadline | The step starts within |
|---|---|---|
| `hard` | nothing on the CPU: a timer edge applies the FPGA frames armed before it (see [Hard timing](sequences-how-it-works.md#hard-timing); pod firmware 4.1.0 or later) | one FPGA clock (41.7 ns), checked on the FPGA's timestamp |
| `bounded` | only an FPGA write the pod built before the run, with interrupts masked | 2 us of its planned time |
| `best_effort` | the step's whole command, as a single command would run | the command's own time (tens of us to ms) |

A step is `bounded` when its command is split into a prepared write (below) and the pod knows the
state of the pin before the run. `prepare()` and `finally` steps are always best effort. A pin that an
earlier best-effort step may change (a `pull`, `la_dir`, a bus start or stop, the I/O voltage)
makes the steps after it on that pin best effort. `fn.plan()` shows the level each step has by
its command; the pod can still downgrade a step when the state of its pin is not known before the
run, and the result's `level` is what happened.

The commands that run `bounded` today:

| Call | Bounded when | Resource |
|---|---|---|
| `bp.gpio(pin).high()`, `.low()`, `.set()`, `.open_drain()`, `.input()`, `.release()` | one pin; in 5 V mode the step does not change the pin's pull-up | `fpga` |
| `bp.gpio(pin).pulse(width, count)`, `bp.la_step(...)` | no step train started before the run is still running | `stepper` (and `fpga`) |
| `bp.trigger_out(pin, pulse, polarity, level)` | always (it is refused anywhere else) | `stepper` for a pulse, `fpga` for a level |
| `bp.dac_output(path, volts=...)` | with a level; analog module v3r2 or later; the path is already routed (an earlier `dac_output` or the state before the run, no other analog command in between); no DAC waveform plays | `fpga` |
| `bp.power_on(...)`, `bp.power_off()` | the `5v` or `external` supply, no delay, and no delayed power change pending (before the run or earlier in it); `3v3` and `1v8` run best effort; power steps need 0.6 ms between them | `power_i2c` |
| `bp.can.write(id, data)` | at most 32 data bytes | `can1` |
| `bp.spi.xfer(...)` | at most 12 bytes; CS not held by an earlier transfer; an SPI session open (before the run, or `spi.start` earlier in the program) | `bus` |
| `bp.i2c.write(addr, data)` | 1 to 6 bytes; an I2C session open (before the run, or `i2c.start` earlier in the program) | `bus` |
| `bp.adc_read(source)` | no `range`; the source has been routed for 20 ms (before the run, or by an earlier step such as `dac_output("cal1")` for `cal1`), no other analog command in between; reads need 0.2 ms between them | `adc` |
| `bp.sensor.fault(...)` with `no_response` or `bus_stuck`, `bp.sensor.fault_clear(...)` | an I2C or SPI sensor emulation running before the run (`bus_stuck`: I2C only); no other fault on it (or one with a duration); no stimulus switching its faults; no other sensor step or `fpga_image` earlier in the program | `fpga` |

Every other command (`pull`, `la_dir`, I2C reads, bus starts and stops, ...) runs best effort for now.

Steps with nothing between them (no `sleep` or `at`) chain: such a step runs as soon as the
previous step on its resource is done, and every later step moves with it until the next `at`.
`bp.gpio("STROBE").high()` directly followed by `bp.gpio("STROBE").low()` is a strobe about 12 us
wide. The result marks a moved step `chained` with its moved `planned` time.

Before the run the pod checks the schedule. Only a gap the program asks for (a `sleep` or `at`) that
is shorter than the resource needs is a conflict: two bounded writes closer than the first one's
write plus a guard (about 7 us per pin on the FPGA link, 13 us for a step train), or a step train
that starts while another still runs. It is refused with `SequenceScheduleError` (`BP0110`) at the
later step's line, and nothing ran, as is a write that would hold interrupts off for more than 60
us. The error names both steps and the shared `resource`; steps on different resources may
overlap. `fn.plan()` runs the same check offline.

```python
from embeddedci.benchpod import on_pod, sleep, ms, us

@on_pod(require="bounded", trigger_out="READY", mark_steps="NRST")
def wake_edge(bp):
    bp.gpio("WAKE").high()                  # bounded: lands within 2 us of 0
    sleep(1 * ms)
    bp.gpio("WAKE").low()                   # bounded: 1 ms after the first
    sleep(100 * us)
    bp.trigger_out("BOOT0", 5 * us)         # a 5 us marker pulse for a scope

def test_wake_edge(benchpod):
    r = wake_edge(benchpod)
    assert r.timing.bounded_steps == 3
    assert r.timing.max_late < 2 * us
```

### Run options

| Option | Value | Effect |
|---|---|---|
| `require` | `"bounded"` | refuse the run with `SequenceLevelError` (`BP0111`) at the first body step that would run best effort; nothing ran. `"hard"` refuses it at the first body step that would run below hard (bounded or best effort; `required` is `"hard"`, `level` is what the step would run at). Hard needs pod firmware 4.1.0 or later and enough room between steps, see [Hard timing](sequences-how-it-works.md#hard-timing). |
| `trigger_out` | a pin | a 1 us high pulse on the pin at t0 (the first step of the body), for a scope or logic analyzer. When the first bounded step is within about 23 us of t0 the pulse rides in that step's write (the result's `trigger_out.with_step`) and lands a few us before t0 |
| `mark_steps` | a pin | driven low before t0, then toggled with every body step: in the same write as a bounded step, as the step starts for a best-effort one, and driven low again when the body ends (done, failed or aborted). The mark edge of a bounded step comes about 7 us after the step's own edge |
| `allow_overlap` | `True` | steps that collide on one resource run anyway and the later one is marked (`overlapped_with`) instead of the run being refused. A write that would hold interrupts off over 60 us is always refused |

A pin option is an LA channel number, `"LA9"` or a wiring name. The options go on `@on_pod(...)`,
`on_pod_source(...)`. A pod whose firmware is too old for an option raises `UnsupportedFeatureError`
before anything is sent, instead of running the program without the option.

`bp.trigger_out(pin, pulse=None, polarity="high", level=None)` is a step: a pulse of `pulse`
seconds (default 1 us; `polarity="low"` pulses low on a pin that is already driven high), or, with
`level`, the pin driven (`1` asserts it, `0` puts it back to idle). It always runs bounded and the
pod refuses it in `prepare()` and `finally`. Outside a sequence it raises `TimelineError` (use
`benchpod.gpio(pin).pulse(width)` for a single pulse).

### What the result says

```python
step = r.steps[0]
step.level, step.resource               # "hard" or "bounded", "fpga"
step.effect                             # seconds from t0 until the change reached the pin
step.masked, step.late_ns               # how long interrupts were off; how late the write started
step.overlapped_with, step.trigger        # an allow_overlap pair; a trigger_out step
step.chained                            # moved after the previous step (no sleep or at before it)
step.fpga_ticks, step.ran_bounded         # hard steps: the effect on the FPGA counter; arm failed, ran bounded
step.guarantee_broken                   # a hard step off its plan by more than one FPGA clock
t = r.timing                            # bounded_steps, hard_steps, max_late, max_late_step, max_masked, max_post
t.fpga                                  # clk_hz, t0_ts, ppm, arm_ns, status_ns, slack_ns, prep_ns, check_ns, gap_ns, lead_min_ns, lead_min_step, broken
p = r.trigger_out                       # the trigger_out option's pulse: la, issued, effect, late_ns, with_step
```

`print(r.table())` has a `level` column. A bounded step that starts more than 2 us after its
planned time adds a fault of category `timing`. Its default action is `warn`: the step ran, and
`status` and the verdict do not change. Set `faults={"timing": "fail"}` to fail the test on it.

## The result

```python
r = pin_pulse(benchpod)
print(r)                    # PASSED: pin_pulse 4 steps, worst late 3.2 us (line 6), then the table
r.value, r.status           # what the function returned; done, failed or aborted
r.verdict                   # passed, failed, error or inconclusive (see Verdicts)
r.levels                    # {"hard": 3, "bounded": 1}: body steps per timing level
r.worst_late                # the step that started latest after its plan (seconds)
r.steps                     # SequenceStep: line, call, planned, started, late (seconds), level, ok, value,
                            # task (its name, "body" for the body), section ("prepare", "body", "cleanup")
r.tasks["heartbeat"]        # SequenceTask by name: number, name, line, start, end, outcome, steps, waited_for
r.faults                    # SequenceFault: category, owner, message, step, line, code, action, level
r.checks                    # SequenceCheck: the check() calls and assert statements of the body
r.capture_checks            # CheckResult: the checks of a capture
r.timing, r.trigger_out     # SequenceTiming and TriggerOut: see Timing levels (None when not reported)
r.attempt, r.attempts       # which try this is, and the earlier results of a retried run
r.source, r.run_id
print(r.table())            # a text table of the steps
r.assert_timing(tol=100 * us)
```

`print(r)` is the summary line, the table and one line per fault. `repr(r)` is one short line. Times are
seconds since the start of the body (prepare steps have none) and print in the unit that reads best
(`800 ns`, `3.2 us`, `10 ms`, `1.25 s`). `late` is how far a step started after its planned time. For a
best-effort step that is measured, not enforced: `assert_timing` is where a test says how much lateness
it accepts, and it raises `SequenceTimingError`, listing the worst steps. A bounded step has the 2 us
bound of its level.

A step's `diagnostics` holds how the pod ran it: the executor's own numbers (masked interrupt time, FPGA
timestamps, moved starts). They follow the firmware: read them to understand a run, do not build tests on
them. `r.diagnostics` does the same for the whole run. The older `step.masked`, `step.fpga_ticks` and the like
are the same values. `task_no` (and `other_task_no` on a possible conflict) is the task's number, for code that
needs it; use the name otherwise.

A failing verdict raises when you call the function, so a result you hold normally passed.
`r.faults` lists every fault whatever the policy did. A `SequenceFault` has `category`,
`owner` (`bench` or `dut`), `message`, `step`, `line`, `task` (the task's name), `code` (a BP code, when there
is one), and what the policy did with it: `action`, `level` and `attempt`. A timeline's `r.clock` is a
`ClockModel` (`min_rtt`, `accept_rtt`, `sigma`, `drift_ppm`, `drift_unc_ppm`, `margin`, `samples`, `fitted`,
`rejected_rtt`, `rejected_outliers`, in seconds) built with `ClockModel.from_stats`.

## Limits in this release

* At most 16 KB of source and 512 steps; the body may run up to 60 s (`timeout` up to 600 s).
* Only the commands in [Timing levels](#timing-levels) run bounded, and the ones that write the FPGA run
  hard when the steps are about 41 us or more apart, 45 us or more inside a loop ([Hard timing](sequences-how-it-works.md#hard-timing)). Every other command runs whole
  at its step's deadline, so its effect lands a few microseconds to a few hundred microseconds
  after its planned time, depending on the command. Read `late` and `level` in the result.
* While a sequence runs, the pod answers other commands with `busy`; `status` and `ping` still answer.
* Safety: at most 4 monitors (40 % of the pod together), 16 `safe_state` steps and 100 ms of sleep in them, 8 outputs
  with a `max_duration`; see [Safety](sequences-how-to.md#safety).
* Tasks: at most 3, at the top level of the body, no `monitor()` inside a task and no `mark_steps` with tasks; see
  [Tasks](sequences-how-to.md#tasks).
* Control flow has the limits in [Control flow](sequences-how-to.md#control-flow): loop bounds known before the run, at most 10000
  iterations and 4 nested loops, `while` only inside a deadline, 16 variables, `at()` not after or inside a
  block. The result lists the first 128 step occurrences.
* Calling functions: at most 8 functions in one source, calls 3 deep (calls and blocks together 5 deep); see
  [Calling functions](sequences-how-to.md#calling-functions).
* A run's capture holds 65 536 LA samples at 12 MS/s (5.4 ms), 2 097 152 from 3 MS/s down; see
  [Measured runs](sequences-how-to.md#measured-runs).

## Words the SDK adds to the pod's language

The pod's compiler reads a small language. The SDK rewrites these before it sends the text, without moving a
line, so an error still points at your line:

| You write | The pod reads |
|---|---|
| `with prepare():` | `with setup():` |
| `with task(name="x"):` (waits for the body) and `cancel_at_end=True` | `task(join=True)` and `join=False` (`join=True` or `join=False` written in the source is passed on as it is) |
| `assert cond, "message"` | `check(cond, "message")` |
| `n += 1`, `n -= x`, `n *= 2` | `n = n + 1` and so on |
| `3.2 < v < 3.4` (a name or number in the middle) | `(3.2 < v and v < 3.4)` |
| `v.voltage` and `v.value` of an `adc_read` | `v`: inside a sequence the read is the number |
| `power_on(supply="3v3")` | `power_on(rail="3v3")` |

Not available: the conditional expression `a if c else b` (use `if` and `else` statements) and `+=` on anything
but a plain variable.
