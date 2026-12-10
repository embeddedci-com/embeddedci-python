# Timed sequences

A timed sequence is a short program that runs on the pod, on the pod's own clock. You write it as
a normal Python function, and the pod runs each step at its deadline instead of waiting for a
network round trip between steps. Use it when the order and the spacing of pin changes, power,
CAN frames or UART bytes matter to the device under test.

Timed sequences need pod firmware with the `sequences` feature (the `sequence` command). On older
firmware the call raises `UnsupportedFeatureError` before anything is sent; check ahead with
`benchpod.supports("sequences")`.

## Three examples

### A pulse on a pin

```python
from embeddedci.benchpod import on_pod, sleep, ms, us

@on_pod
def pin_pulse(bp, width=1 * ms):
    bp.gpio("WAKE").high()
    sleep(width)
    bp.gpio("WAKE").low()

def test_wake_pulse(benchpod):
    r = pin_pulse(benchpod)                 # calling it runs it on the pod
    r.assert_timing(tol=100 * us)           # no step started more than 100 us late
```

`@on_pod` sends the function's source to the pod, which compiles it and runs it. The function is
not run by Python: `bp` names the pod's commands, and `sleep` waits on the pod. Each step's
deadline is counted from the start of the sequence, so waits never add up drift.

### Boot into the bootloader

```python
from embeddedci.benchpod import on_pod, sleep, ms

@on_pod
def bootloader(bp):
    with prepare():                           # untimed: open things before the clock starts
        bp.can.start(500000)
    try:                                    # the timed body
        bp.power_off()
        sleep(50 * ms)
        bp.gpio("BOOT0").high()
        bp.power_on()
        sleep(5 * ms)
        bp.gpio("NRST").pulse(2 * ms)
        sleep(2 * ms)
        bp.can.write(0x7F, b"\x01")         # the bootloader's first request
    finally:                                # always runs, even after a fault
        bp.gpio("BOOT0").release()
```

`prepare()` is for slow configuration, `try` is the timed body, and `finally` always runs on the
pod, also after a fault, an abort or a lost connection.

### Check the DUT is ready

```python
from embeddedci.benchpod import on_pod, check, sleep, ms

@on_pod
def ready_after_power_on(bp, settle=20 * ms):
    bp.power_on("3v3")
    sleep(settle)
    ready = bp.gpio("READY").read()
    check(ready, "READY did not go high in time")
    return ready

def test_ready(benchpod):
    assert ready_after_power_on(benchpod, settle=15 * ms).value == 1
```

A read can be assigned (`v = bp.adc_read("ext")`), used in a `check(...)` condition and returned.
Waiting for an edge on a pin is [`bp.wait_for`](#waiting-for-an-edge). Branching on a read needs a pod with `sequence_flow`, see [Control flow](#control-flow).

## Calling a function

`fn(benchpod, *args, **kwargs)` compiles the function on the pod, runs it, applies the fault policy and returns a `SequenceResult`.
Arguments after `benchpod` are numbers, strings, bytes or lists of those. Pin and supply names
(`"WAKE"`, `"uart_rx"`, `"supply"`) are resolved on the pod from the connection's wiring profile,
of which the SDK sends the roles (`uart_rx`, `supply`, ...) and the signals the sequence, its arguments and its options name (the pod refuses more than 511 bytes); a pin can also be a number (`bp.gpio(5)`) or `"LA5"`.

```python
@on_pod(faults={"bus": "warn"}, timeout=10, async_=None, require=None, trigger_out=None,
        mark_steps=None, allow_overlap=None, capture=None)
def f(bp): ...
```

* `faults`: the function's level of the fault policy (see below).
* `timeout`: the longest body time in seconds (default 60, at most 600).
* `async_`: `True` starts the run and polls it, `False` waits for one reply, `None` (default)
  picks. A run planned to take more than 2 s (5 s over the cloud) is started and polled, so Ctrl-C
  aborts it on the pod at once (`finally` runs, and the SDK waits briefly for it). The plan comes
  from the sequence engine when it is installed; without it the `timeout` decides, and a run with
  neither is one request. A short run is one request. An interrupt during a one-request run sends
  `abort`, but the pod handles it after that run ends. On the cloud a function without a `timeout`
  is polled.
* `require`, `trigger_out`, `mark_steps`, `allow_overlap`: the timing options, see
  [Timing levels](#timing-levels).
* `capture`: record the pins during the run and measure the steps, see [Measured runs](#measured-runs).
* `safe_state_on`, `link_timeout`: see [Safety](#safety).

The pod keeps one program for all clients. A pod with `prog_hash` (the `compile` reply names the program) is compiled
once per program on a connection, and every run names the program it expects: when another client loaded something else
meanwhile, the pod answers `BP0106` (`seq_no_program`) and the SDK compiles again and retries. A pod without `prog_hash`
is compiled before every run.

`fn.source` is the text sent to the pod. For text you build at run time, or read from a file, use
`on_pod_source(text, filename="seq.py")`; it returns the same kind of function. The decorator
needs the function's source file, so it works in test modules and scripts; where the source is not
available it raises `SequenceSourceError`, which says to use `on_pod_source`.

## What goes in a sequence

A sequence is a strict subset of Python: one function whose body has

* calls on `bp` that mirror SDK methods: `bp.gpio("WAKE").high()`, `.low()`, `.pulse(1 * ms)`,
  `.release()`, `bp.power_on("3v3")`, `bp.dac_output("5v", volts=1.5)`,
  `bp.can.write(0x123, b"\x01")`, `bp.i2c.write_read(0x48, b"\x00", 2)`, `bp.adc_read("ext")`.
  Each call becomes exactly one pod command. The full list is the table in
  `embeddedci/benchpod/sequences/builtins.json` (generated in the firmware, the same table the
  pod compiles with). The SDK methods that have no call (flashing, `open_uart`, captures, `generate`,
  `replay`, `wait_for_level`, ...) are listed in its `not_available` with the reason.
* `sleep(1 * ms)` and `at(5 * ms)` (an absolute time since the start of the body; it must not go
  backwards)
* `x = expr` with numbers and strings, `check(cond, "message")`, `fail("message")`, `return`
* `with prepare():` and `try` / `finally`
* control flow (pod firmware with `sequence_flow`): `if` / `elif` / `else`, `for i in range(...)`, `while` inside
  `with deadline(T):`, `break`, `continue`, variables and bit operators: see [Control flow](#control-flow)
* safety (pod firmware with `sequence_safety`): `with safe_state():`, `monitor(...)` and `max_duration=` on output
  calls: see [Safety](#safety)
* units: `s ms us ns V mV A mA uA Hz kHz MHz`, plain numbers in seconds, volts, amps and hertz

The names `sleep`, `at`, `check`, `fail`, `setup`, `deadline`, `safe_state`, `monitor` and the units live in `embeddedci.benchpod.pod`
and can be imported from `embeddedci.benchpod`. They exist so editors and linters are happy;
calling one outside a sequence raises an error that points to `@on_pod`. (`import *` does not
import them, so it does not shadow your own `s`, `V` or `check`.)

`import`, `class`, `lambda`, `time.sleep`, two statements on one line (`a(); b()`: "expected the end of the line, found `;`"), a `while` outside `with deadline(...)` and a name that is not a
parameter or assigned are compile errors. A few commands run at the `bounded` timing level (see
[Timing levels](#timing-levels)); every other command runs whole at its deadline. Before anything
moves the pod checks every step against the same gates a single command meets (tier, leases,
analog board, DAC limits). A step the program gets wrong (a bad argument, a name the wiring does
not have, a call that is only for `prepare()` in the timed body) raises `SequenceCompileError` at
its line; a step a gate would refuse (the pod is leased, no analog board) is a `step_error` fault
with the gate's own code, and nothing ran.

A compile error points at your file and line, in the traceback and in the pytest report:

```
test_wake.py:12:5: time.sleep runs on the PC; use sleep(1 * ms) here
  fix: use sleep(...) from embeddedci.benchpod
```

## Timing levels

Every step of the timed body runs at one of three levels, and the result says which:

| Level | What happens at the step's deadline | The step starts within |
|---|---|---|
| `hard` | nothing on the CPU: a timer edge applies the FPGA frames armed before it (see [Hard timing](#hard-timing); gateware 70 and later) | one FPGA clock (41.7 ns), checked on the FPGA's timestamp |
| `bounded` | only an FPGA write the pod built before the run, with interrupts masked | 2 us of its planned time |
| `best_effort` | the step's whole command, as a single command would run | the command's own time (tens of us to ms) |

A step is `bounded` when its command is split into a prepared write (below) and the pod knows the
state of the pin before the run. `prepare()` and `finally` steps are always best effort. A pin that an
earlier best-effort step may change (a `pull`, `la_dir`, a bus start or stop, the I/O voltage)
makes the steps after it on that pin best effort. `fn.timeline()` shows the level each step has by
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
overlap. `fn.timeline()` runs the same check offline.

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
| `require` | `"bounded"` | refuse the run with `SequenceLevelError` (`BP0111`) at the first body step that would run best effort; nothing ran. `"hard"` refuses it at the first body step that would run below hard (bounded or best effort; `required` is `"hard"`, `level` is what the step would run at). Hard needs gateware 70 and later and enough room between steps, see [Hard timing](#hard-timing). |
| `trigger_out` | a pin | a 1 us high pulse on the pin at t0 (the first step of the body), for a scope or logic analyzer. When the first bounded step is within about 23 us of t0 the pulse rides in that step's write (the result's `trigger_out.with_step`) and lands a few us before t0 |
| `mark_steps` | a pin | driven low before t0, then toggled with every body step: in the same write as a bounded step, as the step starts for a best-effort one, and driven low again when the body ends (done, failed or aborted). The mark edge of a bounded step comes about 7 us after the step's own edge |
| `allow_overlap` | `True` | steps that collide on one resource run anyway and the later one is marked (`conflict_with`) instead of the run being refused. A write that would hold interrupts off over 60 us is always refused |

A pin option is an LA channel number, `"LA9"` or a wiring name. The options go on `@on_pod(...)`,
`on_pod_source(...)` and `benchpod.sequence(...)`. A pod whose firmware has no timing levels
(features table revision below 31) raises `UnsupportedFeatureError` before anything is sent when
an option is set, instead of running the program without the option.

`bp.trigger_out(pin, pulse=None, polarity="high", level=None)` is a step: a pulse of `pulse`
seconds (default 1 us; `polarity="low"` pulses low on a pin that is already driven high), or, with
`level`, the pin driven (`1` asserts it, `0` puts it back to idle). It always runs bounded and the
pod refuses it in `prepare()` and `finally`. In a `with benchpod.sequence()` block call
`benchpod.trigger_out(...)`; outside a sequence it raises `SequenceRecordError` (use
`benchpod.gpio(pin).pulse(width)` for a single pulse).

### What the result says

```python
step = r.steps[0]
step.level, step.resource               # "hard" or "bounded", "fpga"
step.effect                             # seconds from t0 until the change reached the pin
step.masked, step.late_ns               # how long interrupts were off; how late the write started
step.conflict_with, step.trigger        # an allow_overlap pair; a trigger_out step
step.chained                            # moved after the previous step (no sleep or at before it)
step.fpga_ts, step.ran_bounded         # hard steps: the effect on the FPGA counter; arm failed, ran bounded
step.guarantee_broken                   # a hard step off its plan by more than one FPGA clock
t = r.timing                            # bounded_steps, hard_steps, max_late, max_late_step, max_masked, max_post
t.fpga                                  # clk_hz, t0_ts, ppm, arm_ns, status_ns, slack_ns, prep_ns, check_ns, gap_ns, lead_min_ns, lead_min_step, broken
p = r.trigger_out                       # the trigger_out option's pulse: la, issued, effect, late_ns, with_step
```

`print(r.timeline())` has a `level` column. A bounded step that starts more than 2 us after its
planned time adds a fault of category `timing`. Its default action is `warn`: the step ran, and
`status` and the verdict do not change. Set `faults={"timing": "fail"}` to fail the test on it.

## Hard timing

With gateware 70 or later (every image has it) a bounded step whose write goes to the FPGA (`gpio`,
`la_step`, `trigger_out`, `dac_output`, `adc_read`, `spi.xfer`, `i2c.write`, the sensor faults) runs
`hard` when there is room for its arm. Before the deadline the pod writes the step's FPGA frames into the
gateware's arm buffer over SPI, with interrupts on. At the deadline a timer compare raises a spare line
to the FPGA through DMA; the FPGA applies the armed frames on that edge and timestamps it on its own
24 MHz counter. Nothing is masked and the CPU is not involved at the deadline. Measured on the bench,
hard steps land within +-0.05 us of their plan and bounded steps within 0.2 us.

Before t0 the pod measures the FPGA clock against the sequence clock (the result's `timing.fpga.ppm`)
and places every edge on the FPGA counter, so the drift between the two clocks does not add up over a
long body.

**Spacing.** The arm (about 8.3 us plus 2 us per frame byte) and the status read after it (about 15 us)
need the FPGA link free. `gpio` steps about 41 us or more apart all run hard; closer steps alternate
hard and bounded or stay bounded. Inside a loop keep hard steps **45 us or more** apart: at 41 us an
iteration's second step now and then misses its edge. Steps on I2C (power) or CAN, `prepare()` and `finally` steps never
run hard. On older gateware every step stays bounded. `require="hard"` refuses a run with a step
that would not run hard, and names the step; `fn.timeline()` and `fn.check()` show the levels offline.

```python
@on_pod(require="hard")
def strobe(bp):
    bp.gpio("WAKE").high()
    sleep(100 * us)
    bp.gpio("WAKE").low()
    sleep(100 * us)
    bp.gpio("WAKE").high()

r = strobe(bp)
r.steps[0].level, r.steps[0].late_ns        # "hard", 30 (from the FPGA timestamp)
r.timing.hard_steps, r.timing.fpga.ppm      # 3, 39.2
```

What the result says about a hard step: `level="hard"`, `late_ns` from the FPGA timestamp (the edge
against the plan), `effect` (the plan plus `late_ns`), `fpga_ts` (the effect on the FPGA counter, in
24 MHz clocks, on the same scale as `timing.fpga.t0_ts`) and `masked` of 0. `r.timing` adds
`hard_steps` (`bounded_steps` counts the bounded ones only) and `fpga`, an `FpgaTiming` with `clk_hz`,
`t0_ts`, `ppm` and the executor's own times over the hard steps, in nanoseconds: the longest arm
(`arm_ns`) and status read (`status_ns`), the least time left between an arm's end and its edge
(`slack_ns`), the longest preparation of a step (`prep_ns`) and its checks (`check_ns`), and the
least time between a status read and the next arm (`gap_ns`), and the least time from reaching a hard step to its edge (`lead_min_ns`, at step `lead_min_step`).
`timing.fpga.broken` (`FpgaBroken`: `off_plan`, `flags`, `not_applied`, `failed`, `off_max_ns`) is set only when a
hard step did not hold its plan. `timing.fpga` is `None` when the sync
edges failed; the hard steps then ran bounded.

**The guarantee.** A hard step whose timestamp is off its plan by more than 84 ns (one FPGA clock plus
the counter's sync and the ratio's uncertainty), that was deferred because another frame was on the
link, that collided with another step, was replaced, or was not applied as armed, adds a `timing` fault
with `guarantee_broken` (`fault.guarantee_broken`, and the step says so too). A hard step whose arm
failed or ended too late runs bounded at once, late, with `ran_bounded` on the step, and has the same
fault. The run still completes, but **these faults fail the test by default**, whatever the tolerance
and unlike a late bounded step, which only warns. Relax it where you mean to:
`faults={"timing": "warn"}`, or `timing(max_misses=N)` to let `N` through (see [Fault policy](#fault-policy)).

## Waiting for an edge

A sequence can wait for the DUT: `bp.wait_for(rising("READY"), timeout=10 * ms)` stops the body until
that pin has the edge, and the steps after it are timed from the edge, on the pod's FPGA clock, not
from the moment the wait began. Needs pod firmware with the `sequence_wait` feature (features revision 34,
gateware 70 or later). `rising`, `falling` and `edge` (either edge) come from `embeddedci.benchpod.pod`
(`rising` and `falling` also from `embeddedci.benchpod`); a pin is a wiring name, an LA channel number
or `"LA5"`.

```python
from embeddedci.benchpod import on_pod, sleep, at, ms, us
from embeddedci.benchpod.pod import rising

@on_pod
def handshake(bp):
    try:
        bp.gpio("WAKE").high()
        bp.wait_for(rising("READY"), timeout=10 * ms)   # or falling(pin), edge(pin); wait_for("READY", edge="rising", timeout=...)
        bp.gpio("BOOT0").high()                         # 60 us after ACK's edge (the reaction time)
        sleep(100 * us)
        bp.gpio("BOOT0").low()                          # 160 us after the edge
        at(2 * ms)                                     # at() after a wait counts from its edge
        bp.gpio("WAKE").low()
    finally:
        bp.gpio("WAKE").low()
```

The timeout is required (above 0, at most 600 s). The FPGA latches the first matching edge after the wait
starts and timestamps it on its 24 MHz counter (2 to 3 clocks after the pin, the input's synchronizer), and
the pod polls for it. A step 100 us after the edge happens 100 us after the edge, within the hard bound
([Hard timing](#hard-timing)), however long the wait took.

**Reaction time.** The first step after the wait comes at least **60 us** after the edge: the pod sees the
edge within two status reads of the FPGA (about 26 us) and arms the next step (about 24 us for a `gpio`).
A wait with a timeout over 100 ms lets the pod do other work between polls, so its reaction time is
**2.06 ms**. A step planned closer to the edge moves to the reaction time and says `after_edge` (the steps
after it move with it until the next `at()`). A step planned at the same time as the wait (right before it,
with no `sleep()` between) gets the edge latch set just before it runs, so an edge that answers that step is
never missed; that step runs bounded or best effort, not hard.

**Result.** The wait is a step with `cmd == "wait_for"` (`r.waits` lists them; `step.is_wait`). It has
`la`, `edge`, `timeout`, `planned`, `issued` (when the latch was set), `end` (when the pod saw the edge),
`edge_time` (when the edge happened, seconds since t0), `waited` (from the latch to the edge) and `fpga_ts`
(the edge on the FPGA counter, the scale of `timing.fpga.t0_ts`; `edge_from_poll` is True instead when the sync
edges failed and the time is when the pod saw it). `seen_late` is set when the pod saw the edge later than its
detection time (a step before the wait that raised the pin early in its write): the steps after the wait move
by that much, so the first one keeps its reaction time. Times of the steps after a wait stay seconds from t0, so
a step's `planned` is the edge plus its offset. `r.timeline()` shows each wait's edge and `waited` in a `note`
column.

```python
r = handshake(bp)
w = r.waits[0]
w.edge_time, w.waited, w.fpga_ts      # 0.001204, 0.0012, 28884
r.steps[2].planned                    # edge_time + 60 us, if BOOT0 was planned right after the wait
```

**Timeout.** No edge within the timeout is a `wait_timeout` fault (owner: the DUT, fails by default): the wait
step says `ok=False`, the steps after it do not run and `finally` runs. Relax it with
`faults={"wait_timeout": "warn"}` where an absent edge is acceptable.

**Start on an edge.** `start_on` makes t0 the external edge: the pod prepares and arms the whole run, then
waits for the edge, and the body's steps keep their times from it. The first step comes at least the reaction
time after it (60 us, or 2.06 ms with the default `start_timeout`, which is over 100 ms: pass a
`start_timeout` of 100 ms or less to get 60 us).

```python
@on_pod(start_on=rising("READY"), start_timeout=2 * s)
def after_trigger(bp):
    bp.gpio("BOOT0").high()
    sleep(500 * us)
    bp.gpio("BOOT0").low()

r = after_trigger(bp)
r.t0_source        # "start_on" ("timer" for a run without it)
r.start_on         # StartOn(la=6, edge="rising", timeout=2.0, seen=True, waited=0.0034, seen_late=None)
r.t0_edge_fpga_ts  # the edge on the FPGA counter
```

`start_on` takes `rising(pin)`, `falling(pin)`, `edge(pin)`, a bare pin (rising) or `{"la": pin, "edge": ...}`;
`start_timeout` is in seconds (default 10, at most 600). No edge in time is a `start_timeout` fault (owner:
the bench, fails by default) and nothing in the body ran (`finally` did). The run's `timeout` counts from
t0's wait start, not the edge. `with benchpod.sequence(start_on=..., start_timeout=...)` takes both too.

**What the pod refuses** (`BP0113` `seq_wait_unavailable`, nothing ran; a `step_error` fault with the pod's
reason and fix): `gateware` (older than 70), `pin` (the pod drives the pin: an output, a bus or an emulation
on it, or the run's `trigger_out` or `mark_steps` pin; a step that makes it an output before the wait fails the
run at the wait), `trigger_out` (`start_on` with `trigger_out`: t0 is the external edge) and `capture`
(`start_on` with a run's `capture`). A pin must be an input, so give the DUT's signal a pull (or drive it from
the DUT) rather than from the pod.

**Captures.** `wait_for` works with `capture=`: the window grows by the waits' timeouts. Without a rate the pod
picks the fastest LA rate that holds that window, but not below 1 MS/s when the body has waits; a longer
window is truncated (`capture.error` says where), since the edge usually comes long before the timeout. The
default LA channels of a capture include each wait's pin (and `start_on`'s, where the pod allows it).

**Offline.** `fn.check()` compiles waits; `fn.timeline(wiring=...)` shows each wait's level `wait`, its
pin, edge and timeout in the `note` column, and the steps after it at their reaction time (`after_edge`),
without a pod. A `start_on` pin the wiring lacks stands in for a free channel.

## Control flow

A sequence can decide on the pod, on its own clock, without a round trip to the PC. Needs pod firmware with the
`sequence_flow` feature (features revision 35; an older pod is refused before anything is sent, with the
feature's name). The SDK sends the source as you wrote it: the pod's compiler does the work, so `fn.check()`
and the pytest report show its errors at your line.

```python
from embeddedci.benchpod import on_pod, sleep, ms, us, fail
from embeddedci.benchpod.pod import deadline

@on_pod
def ramp_check(bp, n=20):
    try:
        for i in range(n):                          # bounds known before the run
            bp.gpio("LA13").pulse(5 * us, 1)
            sleep(10 * ms)                          # the period: 10 ms, kept by the loop
        if bp.adc_read("ext") > 1.5:                # the read runs as its own step first
            bp.dac_output("3v3", 1.0)
        elif bp.gpio("READY").read() == 0:
            fail("not ready")
        else:
            return 0
        with deadline(50 * ms, fault=True):         # while runs only inside a deadline
            while bp.gpio("READY").read() == 0:
                sleep(100 * us)
        bp.wait_for(bp.adc_read("ext") > 1.2, timeout=20 * ms, every=200 * us)
        return 1
    finally:
        bp.dac_output("3v3", 0)
```

* **`if` / `elif` / `else`** on any expression. A read of the pod in a condition (`bp.adc_read(...)`,
  `bp.gpio(pin).read()`, any call that returns a value) runs as its own step just before the decision.
* **`for`** over `range(stop)` or `range(start, stop[, step])` with whole numbers known before the run (constants
  and parameters). A run makes at most 10000 loop iterations in all (nested loops multiply) and loops nest 4
  deep. The loop variable is a number in expressions and checks.
* **`while`** only inside `with deadline(T[, fault=True]):`, so every sequence ends in a known time. When the
  deadline runs out the run goes on after the block; with `fault=True` it is a `deadline` fault (the body
  stops, `finally` runs). `T` counts from the block's place on the timeline; deadlines nest 4 deep.
  `deadline` is in `embeddedci.benchpod.pod` (and `embeddedci.benchpod`); it only exists for editors, like `sleep`.
* **`break`** and **`continue`** work in both loops (not across a `with deadline` block); **`return`** may appear
  anywhere in the body or `finally`.
* **Variables.** A name assigned inside a block (or before it and again inside) is a variable of up to 16
  numbers: `n = n + 1` in a loop counts. Bit operators `& | ^ ~ << >>` work on whole numbers.
* **Arguments computed during the run.** A number argument may use the loop variable, a variable or a read
  result (`bp.gpio(13).pulse(i * us)`): the pod writes the request just before the step, so that step runs
  `best_effort` (`require="bounded"` refuses it). Pins, text, bytes and lists must be known before the run.
* Not yet: `at()` after or inside a block (use `sleep()`), and a `sleep()` whose time is only known during the run.

**Time.** Flow steps take no time on the plan. Every jump (the next iteration, the end of an `if` arm, a
`break`) moves the timeline so the step it lands on keeps its planned time from the jump: the loop above pulses
every 10 ms with no drift, and `hard` steps stay on the FPGA's clock. The pod decides once the steps before the
decision are done; a step planned less than **20 us** after that moves later and says `after_decision`.
`require="bounded"` and `require="hard"` refuse such a step (`SequenceLevelError`): put a `sleep(20 * us)`
before it. When a decision itself comes late (a slow read before it) the pod moves the timeline instead of
running the next step late: that step's `late` stays small, its `planned` moves, and `result.timing` counts it
in `late_decisions` and `late_decision_max`.

**Polled waits.** `bp.wait_for(condition, timeout=T, every=E)` reads until the condition is true: every `E`
(default **100 us** when the condition reads the ADC, **10 us** otherwise). `timeout` is required and its
expiry is a `wait_timeout` fault. The entry of a wait that was met has `edge_time`: the time of the read that met
it. The edge form `bp.wait_for(rising(pin), timeout=...)` is unchanged ([Waiting for an edge](#waiting-for-an-edge)).

**The result.** `r.steps` lists every occurrence of a step:

```python
r = ramp_check(benchpod, n=3)
for s in r.steps:
    print(s.static, s.iter, s.planned, s.late, s.after_decision, s.data)
# 4 (0,) 0.0 3e-06 False None        step 4 of the program, the first pass of its loop
# 4 (1,) 0.01 2e-06 False None
```

* `step.static` (the same as `step.i`) is the step's index in the program; `step.iter` is a tuple of the
  iteration numbers of the loops around it, outermost first (a `while` counts its passes from 0 like a `for`).
  `r.occurrences(4)` (or `r.occurrences("gpio.pulse")`) lists one step's occurrences, `r.deadlines` the
  deadline entries and `r.waits` the wait entries.
* `planned`, `issued`, `end` and `late` are on the run's own timeline, from the body's t0; the planned time is
  the one of that occurrence, so `late` is measured against it. `step.anchor` (seconds, 0 when not) is how far
  jumps and late decisions moved the timeline before that occurrence: its offset in the program is
  `planned - anchor`. `step.after_decision` is set for a step moved by the 20 us rule.
* `step.data` carries a read's value (`{"value": 1.6}`) or the reply of a call (`bp.power_status()`), each pass
  its own (the pod keeps at most 2 KB of them a run).
* A `with deadline` block and a polled `bp.wait_for(condition)` are entries of their own, `step.is_deadline` and
  `step.is_wait` (`wait_kind` `"poll"`), with `waited` (seconds) and `expired`. A step in a branch that was not
  taken is not listed.
* The pod lists the first **128** occurrences, in the order they finished, then each step's last one. Past that,
  `r.steps_truncated` (`StepsTruncated`) has `dropped` and, for every step that ran more than once, `per_step`
  (`StepStats`: `count`, `faults`, `late_min`, `late_max`, `late_mean`; `r.steps_truncated.stats(4)`). When the
  listed occurrences do not fit in the reply, `r.steps_cut` says how many at the end are left out. The faults and
  checks of the run cover every occurrence.
* `r.timeline()` has an `iter` column and a note for decisions, deadlines and waits; the counts of a truncated
  run are printed under it.
* Faults: `deadline` (a `fault=True` deadline ran out: owner DUT, **fails by default**, like `wait_timeout`;
  without `fault=True` the pod reports no fault and the test passes, with `expired` true on the entry) and
  `wait_timeout` (a polled wait ran out). Relax them like any category: `@on_pod(faults={"deadline": "warn"})`.

**Measured runs.** Each occurrence is matched to its own edge in the capture (`measured`, `error`), and
`after=step(4, iter=2)` (or `line(12, iter=(1, 0))`) in a check names one pass. With control flow the pod sizes the
capture window for the longest path: every pass of a `for`, and a `with deadline(T)` block for its whole `T`. The
rate then stays at 1 MS/s or faster, so a long window is cut short (`capture.error`) instead of slowed down.

**The capture's clock.** The LA and ADC samples run on the FPGA's clock and the result's times on the sequence
clock, tens of ppm apart: about 90 us after a 2.35 s wait. The SDK applies `timing.fpga.ppm` when it matches
steps to the capture (and `SequenceCapture.la_time()`, `la_edges()` and the traces give times on the sequence
clock), so a step's `measured` is comparable with its `planned` however long the run. `capture.ppm` is the rate
used (`capture.clock_scale` is `1 + ppm / 1e6`); a run without hard steps has none and no correction. Without it the SDK widens the match window by 100 ppm of the step's time, and `assert_timing` and `sleep(..., tol=)` are `inconclusive` when that much clock error could hide or fake a miss (a run with hard steps, a wait or `start_on` has the correction). Your own code that reads `capture.la` directly is on
the FPGA's clock: use `capture.la_time(index)` and `capture.la_index(seconds)`.

**Offline.** `fn.check()` compiles any of this without a pod. `fn.timeline()` lists each program step once, at
its first pass, with `loops` (how many loops are around it), `after_decision`, and `Timeline.flow` (`FlowStep`:
loops with their `range` (a `while` has `while_loop` set), decisions, deadlines with `timeout` and `fault`, polled waits). Printing it shows them
under the table. `require=` is checked on the plan.

## Waiting for UART and CAN

A sequence can wait for the DUT's serial traffic and time its next steps from the moment the pod saw it, like
an edge wait. Needs `sequence_flow` (features revision 35).

```python
@on_pod
def boot_and_react(bp):
    with prepare():
        bp.can.start(500000)
    try:
        bp.power_on("5v")
        bp.uart.wait_for(b"APP_OK", timeout=5 * s)         # rx, tx, baud: the wiring's uart_rx, uart_tx, uart_baud
        bp.gpio("WAKE").pulse(100 * us)                    # 60 us after the pod saw APP_OK
        bp.can.wait_for(0x123, timeout=50 * ms, data=b"\x01", ext=False)
        bp.gpio("BOOT0").high()                            # 60 us after the CAN frame
    finally:
        bp.power_off("5v")
```

* `bp.uart.wait_for(pattern, timeout=, rx=, tx=, baud=)` arms the pod's UART when the step's time comes (its FIFO
  emptied: only bytes received after that count) and waits until the last bytes received are `pattern` (1 to 32
  bytes). `rx`, `tx` and `baud` default to the wiring's `uart_rx`, `uart_tx` and `uart_baud`; a run sends the SDK's
  wiring (including `uart_baud`), so they are your profile's, not the pod's stored one. The wait claims the UART's
  pins and holds RX high with its pull-up; it puts them back outside the timed path (about 1.5 ms) in the first gap
  of 3 ms or more before a timed step, before a best-effort step or another UART wait, or at the end of its section.
  A UART session (`uart_proxy_start`) holding the UART refuses the run (`BP0113`, reason `uart`).
* `bp.can.wait_for(id, timeout=, data=, ext=False)` waits for a received frame with that id (29 bits with
  `ext=True`) whose data starts with `data` (any data without it). CAN must be started (`bp.can.start(...)` in
  `prepare()`, or before the run), else the step faults. When the step's time comes the frames already received are
  dropped, and the frames the wait reads are consumed (a later `can_read` sees the ones after the match).
* **Reaction time: 60 us** after the pod saw the bytes or the frame, whatever the timeout (there is no 2.06 ms as
  for an edge wait: the time is already when the pod saw them), and `hard` steps after it run hard. A step planned
  closer moves to it and says `after_edge`.
* **How soon the pod sees a UART or CAN match:** the pod reads the FIFO without a break while bytes or frames
  arrive, so `edge_time` is about 0.1 ms after the last stop bit when the pattern comes in a stream of bytes. When the
  pattern arrives after a quiet line, it is up to **1 ms** (measured 0.04 to 0.39 ms on the bench). A wait with a
  `timeout` of 100 ms or less reads without a break, so its match is seen within about 0.1 ms. `edge_time` is the
  time the pod saw the bytes, not the time on the wire.
* The result entry is `step.cmd == "uart.wait_for"` or `"can.wait_for"`, `wait_kind` `"uart"` or `"can"`, with
  `edge` set to the same word, `edge_time` (when the pod saw it), `waited`, `timeout` and, for a UART wait, `la`
  (the rx pin); a CAN wait has no `la`. A timeout is a `wait_timeout` fault (owner DUT, fails by default).
* A default capture around a UART wait records the wiring's UART pins.

## Safety

A sequence can watch the device under test while its body runs and put the bench into a safe state when something
goes wrong, without waiting for the PC. This needs pod firmware with the `sequence_safety` feature (features table
revision 36); a program that uses it on older firmware raises `UnsupportedFeatureError` before anything is sent.

```python
from embeddedci.benchpod import on_pod
from embeddedci.benchpod.pod import monitor, safe_state, prepare, sleep, ms, us

@on_pod(timeout=5)
def charge(bp):
    with prepare():
        bp.power_on("5v")
    with safe_state():                  # runs on an emergency, before finally
        bp.gpio("CHG_EN").low()
        bp.power_off("5v")
    try:
        monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state", name="estop")
        bp.gpio("CHG_EN").high(max_duration=50 * ms)
        sleep(40 * ms)
        bp.gpio("CHG_EN").low()
    finally:
        bp.power_off("5v")
```

`safe_state` and `monitor` are language words like `setup` and `deadline` (importable from `embeddedci.benchpod.pod`
and `embeddedci.benchpod`; calling one outside a sequence raises an error that points to `@on_pod`). The pod's
compiler parses them, the SDK only checks that the pod has the feature.

### `with safe_state():`

Comes after `with prepare():` and before the body, and does not run in place. It holds at most 16 calls and `sleep()`s
(at most 100 ms of sleep in all), straight-line: `gpio` high, low, set, open_drain, input and release, `trigger_out`,
`dac_output` with a level, `dac_stop`, `power_off`, `current_out`, `set_reset`, `can.write` and the `sensor` fault and
stop calls; no reads, checks, flow or `max_duration`. It runs when the body is tripped, then `finally` runs:

| `result.safe_state.reason` | Trigger |
|---|---|
| `monitor` | a monitor with `on_fail="safe_state"` |
| `link` | the run's connection closed, or `link_timeout` passed without a command on it |
| `abort` | Ctrl-C (the SDK's abort) |
| `timeout` | the run's `timeout` |
| `max_duration` | an output held past its `max_duration` |
| `max_misses` | more timing misses than `max_misses` |
| `fault` | any other fault that stops the body, with `safe_state_on="any_fault"` |

By default (`safe_state_on="emergency"`) a failed `check()`, `fail()`, a step error or a wait timeout stops the body and
runs `finally` only. The steps start as soon as possible, one after the other: a step runs `bounded` when the body never
changes its pin, else best effort (`safe_state` steps are in `r.steps` with `section == "safe_state"`). A step that
fails does not stop the others; the result has a `safe_state` fault (owner bench). A second trip during `safe_state` or
`finally` is only counted (`ignored`). Without a `safe_state` block, a trip stops the body and runs `finally`.

### `monitor(condition, every=, on_fail=, confirm=, name=)`

Checks `condition` (what must hold) on its own schedule while the body runs. As one of the first statements of the
body it watches the whole body; `with monitor(...):` at the top level of the body watches that block. The condition
reads at most two values, each `bp.gpio(pin).read()` or `bp.adc_read(source)`, with numbers, parameters, comparisons
and `and`, `or`, `not` around them; `lambda: condition` means the same. At most 4 monitors a run.

| Read | `every` | Default | Pod time per sample |
|---|---|---|---|
| GPIO | 50 us to 10 s | 100 us | 15 us |
| ADC | 500 us to 10 s | 1 ms | 100 us |

The pod refuses an ADC monitor with an `every` under 500 us (`BP0115`, `reason` `period`).

While a monitor runs, the pod answers `ping`, and a `sequence` `status` or `abort` line of up to 159 characters, between
samples, so an `abort` stops a monitor run. It answers only where an answer (about 330 us) fits before the next
sample, so with `every` under about 400 us (use 400 us or more) the answers wait for a gap of 1.5 ms with no sample
or for the run's end. `r.timing.yield_info` (`YieldInfo`) says how it went: `tick`, `mon_sleep`, `served`, `busy`,
`busy_kind` (12: commands held aside; 13: more pings than one answer; 14: a command on a sync run's own connection;
15: a command other than ping), `serve_max_ns`, `serve_parts_ns` and `head`.

The monitors together may take at most 40 % of the pod's time. Timed steps come first: a sample due during a step's
window runs right after it (`slipped`, `max_slip` in the result). A sample violates when the condition is false or its
read fails; after `confirm` violations in a row (1 to 16, default 1) the monitor acts on `on_fail`: `"fault"` (default:
a `monitor` fault, the body goes on and the test fails), `"abort"` (the body stops, `finally` runs) or `"safe_state"`
(the body stops, `safe_state` then `finally`; needs a `safe_state` block). A gap between two samples longer than twice
`every` is a `timing` fault (a warning; it does not count for `max_misses`). The ADC source of a monitor must be routed
in `prepare()` (20 ms before the monitor starts), and a run with an ADC monitor cannot also have `capture=`.

The pod refuses a monitor it cannot run with `BP0115` (`reason`: `kind`, `period`, `load`, `adc_route`, `adc_source`
or `count`; the error's fix says what to change). `fn.timeline()` lists each monitor with its cost and share of the
pod (`Timeline.monitors`, a list of `PlannedMonitor` with `read`, `every`, `cost`, `load_pct`; and `monitor_load_pct`) before you run it.

### `max_duration=`

On `gpio` high, low, set and open_drain, `dac_output` with a level, `power_on` and `current_out` in the body (a time known
before the run): the output may stay away from its default (a pin's state before the run, 0 V, off, 0 A) for at most that
long. A step with `max_duration` starts or restarts the output's timer; a later write of the default stops it. When the
timer runs out the pod puts the output back at once, records a `max_duration` fault (owner DUT) and trips (`safe_state`,
then `finally`). An output still timed when the run ends is put back too (`at_run_end`). At most 8 outputs. A body's last
`sleep()` holds the run, so the timer keeps running during it.

### Link loss

A run whose connection closes trips at once (reason `link`, a `connection` fault), sync or async: a Ctrl-C during a
one-request run closes the connection and the pod runs `safe_state` and `finally` itself. For a connection that
is still open but dead (a cable pulled, a WebSocket that dropped without a close) the run has a heartbeat: any command
that arrives on the run's connection keeps it alive, and the SDK's `status` polls are those commands. After
`link_timeout` seconds without one the pod trips.

| Run option | Value | Effect |
|---|---|---|
| `link_timeout` | seconds (0.2 to 600), `None` or 0 for off; default 2 s on the LAN and USB, 10 s over the cloud | the heartbeat; applies to async runs (a sync run sends no commands while it runs, so the SDK does not send it) |
| `safe_state_on` | `"emergency"` (default) or `"any_fault"` | which faults run `safe_state` |
| `max_misses`, `miss_ignore` | from the fault policy | see below |

The poll interval of the SDK stays under a quarter of `link_timeout`. `link_timeout` and `safe_state_on` go on
`@on_pod(...)`, `on_pod_source(...)` and `benchpod.sequence(...)`.

When the link breaks during a run (sync or async), the pod trips and keeps the result. The SDK reconnects (retrying for
up to 10 s in all) and reads that result by its `run_id`, so the test gets the real result, with its `link`,
`safe_state` and faults, and the policy applies to it as usual. If the result cannot be read, the run has a `connection`
fault that says so. After Ctrl-C in a one-request run the SDK drops the connection, reconnects, aborts and reads the
result. Without `sequence_safety` the SDK does not reconnect (a sync run's id is unknown there) and reports the
`connection` fault as before.

### `timing(max_misses=N)` on the pod

A `timing(max_misses=N)` action for `timing` at the function, test, session or project level (see
[Fault policy](#fault-policy)) is also sent to the pod as `max_misses=N`: on miss N + 1 (a bounded step late past its
bound, or a hard step off its plan) the pod stops the body and trips (`max_misses`, `safe_state`, then `finally`). A
step with its own policy for `timing` (`bp.gpio("A").high(faults={"timing": "ignore"})`) is sent in `miss_ignore`
and not counted. The SDK's own count of timing faults stays, so a pod without the feature behaves as before and the
two agree. The fault of the miss after `max_misses` has `max_misses_exceeded` set. `monitor_gap` faults, late decisions and best-effort lateness are not misses.

### Numbers

Measured on a bench pod with a logic analyzer (the pod's firmware docs have the method):

| What | Time |
|---|---|
| GPIO monitor: from the violating sample to the first bounded GPIO write of `safe_state` | about 44 us (the bound is 50 us) |
| from the pin's edge: at most `every` plus `max_slip` more | for `every=100 * us` about 210 us |
| ADC monitor | the same plus the read (about 100 us) |
| link loss: from the pod's detection to `safe_state`'s first effect | about 12 us |
| `max_duration` expiry to a bounded GPIO reset (a pin the body only writes levels to) | about 13 us |
| `max_duration` of a DAC level (when no other body step uses the analog path) | bounded, within about 10 to 100 us |
| `max_duration` of a rail (`power_on`), `current_out`, or a pin whose mode changes in the body | best effort, through the command: about 0.1 to 1.3 ms late (`late`) |
| a safe state that starts with a power step | adds the I2C write, about 0.3 ms |

A rail's `reset_ok` says the switch turned off; the rail itself takes milliseconds to fall, and the pod's current monitor
converts about every 3 ms, so a `power_status` right after the reset can still read the old voltage: wait 10 ms first.
DAC, rail and current outputs are best effort in the sense that the effect time is the command's, not a guarantee.

### What the result says

```python
r.monitors                  # MonitorStats per monitor: m, name, line, every, on_fail, confirm, start, end, samples,
                            # violations, read_errors, first_violation, first_value, min, max, max_gap, slipped,
                            # max_slip, tripped, reaction
r.safe_state                # SafeStateReport or None: reason, monitor, trigger, first_effect, reaction, ok,
                            # failed_steps, ignored
r.link                      # LinkReport or None: timeout, last_seen, lost (None, "closed" or "timeout"), lost_at
r.max_duration              # MaxDurationEntry per timed output: i, line, output ("LA13", "dac:cal1", "rail:5v",
                            # "current_out"), limit, set, reset, late, expired, at_run_end, reset_ok
r.timing.misses, r.timing.max_misses, r.timing.load_pct, r.timing.monitor_ns, r.timing.yields, r.timing.yield_info
```

`r.timing.load_pct` is the pod's busy share of the body (masked windows, arms, posts and monitor samples),
`monitor_ns` the monitors' CPU time and `yields` how often the pod gave the network and its watchdog a tick in a
stretch of steps closer than 1.5 ms. All of it is saved with `r.save()` and read back by `SequenceResult.load()`.
A tripped run has the verdict `failed` (a DUT fault: a monitor or `max_duration`), `error` (a bench fault: a
`safe_state` step or the connection) or `inconclusive` (an abort or a timeout with nothing failing).

## Tasks

A task runs a block of the body next to it, on its own times: a heartbeat on one pin while the body boots the
device, a stimulus on a second pin while the first one is measured. This needs pod firmware with the
`sequence_tasks` feature (features table revision 37); a program with a task on older firmware raises
`UnsupportedFeatureError` before anything is sent.

```python
from embeddedci.benchpod import on_pod
from embeddedci.benchpod.pod import task, sleep, ms, us

@on_pod
def heartbeat_and_boot(bp):
    bp.gpio("NRST").high()
    with task(name="heartbeat"):         # starts here, runs next to the body
        for i in range(20):
            bp.gpio("WAKE").high()
            sleep(500 * us)
            bp.gpio("WAKE").low()
            sleep(500 * us)
    bp.wait_for(bp.gpio("READY").read() == 1, timeout=50 * ms)
    bp.gpio("BOOT0").pulse(100 * us)
```

`task` is a language word like `setup` and `deadline` (importable from `embeddedci.benchpod.pod` and
`embeddedci.benchpod`; the pod's compiler parses it).

* `with task(name="...", join=False):` goes at the top level of the body: not in a loop, a branch, a deadline or
  another block. At most 3 tasks a sequence. `name` (1 to 23 characters) names the task in the result and in errors.
* The task starts when the body reaches it. Its times count from the body's `t0` at that point and `at()` in a task
  counts from the task's start. The body goes on with the statement after the block at once.
* A task holds what the body may hold (calls, `sleep`, loops, branches, waits, deadlines), except `monitor()`
  (not yet). Variables are shared with the body. `return` ends the task, and takes no value. `mark_steps` cannot run
  with tasks yet.
* A task ends at its last step (`done`), or when the body ends: with `join=True` the body's end waits for the task;
  without it a task still running is cancelled and the step that was next does not run (`cancelled`).
* A fault in the body or in a task (a failed `check`, a wait timeout, a deadline fault, a step error) stops every
  cursor: the task that faulted ends `failed`, the others `cancelled`, then `safe_state` (when the fault trips it) and
  `finally` run as without tasks. The fault policy applies to the fault as to any other; a fault that stops the run
  without failing it (`faults={"wait_timeout": "warn"}`) gives the verdict `inconclusive`.
* The pod runs, among the body, the tasks and the monitors, the item that is due first (ties: the body, then the
  tasks in source order). A cursor in a wait is parked: the others keep running.

### Resources

Two cursors may not use one resource while both run. The pod checks it before anything runs and refuses with `BP0114`
(`seq_resource_shared`); the SDK raises `SequenceResourceError` at the later step's line, with `task` and `other_task`
(the task names, or `"body"`), `step`, `other`, `other_line` and `resource`. `fn.check()`, `fn.timeline()` and
`fn.simulate()` raise it too, without a pod.

| Resource | Rule |
|---|---|
| an LA pin a cursor writes (`LA5`) | one cursor writes it; the others may read it. An edge wait on a pin another cursor drives is `BP0113` |
| the stepper, the edge latch, the soft UART, CAN receive | one cursor |
| the DAC path | one cursor a path (`dac_stop` stops them all) |
| analog routing and the ADC | routing not next to another cursor's `adc_read`; concurrent reads use one source |
| the power rail, `current_out`, nRST | one cursor each |
| SPI, I2C, CAN, the sensor | one cursor the bus (`can.write` from any cursor) |

Steps with fixed times in two cursors are checked as one schedule: two bounded writes too close are `BP0110`
(`SequenceScheduleError`), and `allow_overlap=True` runs them. A step the planner cannot place (after a wait or a
decision, in a later pass of a loop) may meet another cursor's step at run time: `fn.timeline()` lists those pairs in
`conflicts_possible`, and `require="hard"` refuses them (`BP0111`, `SequenceLevelError`). At run time the later step
waits for the earlier one.

### What the result says

```python
r.tasks                     # SequenceTask per task, in source order: task (1 to 3), name, line, start, end,
                            # outcome ("done", "cancelled" or "failed"), and done / cancelled / failed
r.task_named("heartbeat")   # one task by its name
r.task_steps("heartbeat")   # its steps; r.task_steps("body") are the body's
step.task                   # 0 for a step of the body, else its task's number; a task's steps have section "body"
step.collided_with          # StepRef(task, i) when the step waited for another cursor's step, else None
fault.task                  # the task whose step faulted, 0 for the body
```

Step times are seconds from the body's first `t0` for every cursor. `r.timeline()` adds a `task` column and a line per
task, and says which step waited for which. `fn.timeline()` has a `task` per planned step, `tasks` (`PlannedTask`:
`name`, `join`, `start`, `end`, `anchored`) and `conflicts_possible` (`PossibleConflict`).

`fn.simulate()` runs the tasks as cursors on the virtual clock: starts, joins, cancels, a task's waits and faults. As
every step takes no time there, two cursors never wait for each other and `collided_with` stays `None`.

## Checking without a pod

```python
info = pin_pulse.check()                    # compile only: raises SequenceCompileError at the bad line
info.params, info.steps, info.prog_bytes    # a SequenceInfo
tl = pin_pulse.timeline(width=2 * ms)       # planned steps and times
print(tl)
```

`check()` and `timeline()` run the pod's compiler as WebAssembly in your process (the SDK carries
the file, `sequences/sensor_def.wasm`; `sensor_def.wasm.json` beside it records the firmware commit
it was built from). They need the optional engine: `pip install 'embeddedci[sequences]'`. Without it
they raise `EngineUnavailableError` with that hint. Calling a function on a pod never needs it.
`timeline(*args, wiring=None, **kwargs)` takes the function's arguments and, optionally, a
`Wiring` to resolve names against (without one, a name that is not a number is an error). It
returns a `Timeline` with `steps` (each has `cmd`, the call such as `gpio.high`, `section`,
`planned`, `request` (the JSON command the pod will send), and for a body step `level`, `resource`
and `effect`), `duration`, `total` and `refusals` (empty today: the planner reports a refusal as
an error, among them a schedule conflict as `SequenceScheduleError` and, with `require="bounded"`,
a best-effort step as `SequenceLevelError`). The function's timing options apply. It does not run
the gate checks: those need the pod's state, so the levels are the ones by command; the pod can
downgrade a bounded step.

### Simulating a run

`simulate()` runs the function without a pod, on inputs you script, and returns the same
`SequenceResult` a call on a pod returns. Use it to test a program's logic (its branches, loops,
waits, deadlines, monitors and checks) before a pod is free, or in CI where there is none:

```python
from embeddedci.benchpod import on_pod, Wiring
from embeddedci.benchpod.pod import sleep, check, rising, ms, us

@on_pod
def pulse_and_ack(bp, width=1 * ms):
    bp.gpio("WAKE").high()
    sleep(width)
    bp.gpio("WAKE").low()
    bp.wait_for(rising("READY"), timeout=10 * ms)
    sleep(100 * us)
    v = bp.gpio("READY").read()
    check(v == 1, "READY high after the ack")
    return v

wiring = Wiring.coerce({"version": 2, "signals": [{"name": "WAKE", "la": 3}, {"name": "READY", "la": 4}]})
r = pulse_and_ack.simulate(wiring=wiring, inputs={"READY": [(0, 0), (3 * ms, 1)]})
r.simulated                 # True
r.value                     # 1
print(r.timeline())         # the wait saw the edge at 3 ms; the read ran at 3.1 ms
```

`simulate(*args, inputs=None, replies=None, wiring=None, **kwargs)` takes the function's arguments
(those after `benchpod`) and `wiring` as `timeline()` does. The program is compiled and planned by
the pod's compiler first, so it raises the same errors as `timeline()` (`SequenceCompileError`,
`SequenceScheduleError`, `SequenceLevelError`). Then a model of the pod's executor runs it:

* `inputs` is what the program reads and waits on. A key is a pin (a wiring name, an LA number or
  `"LA5"`) or an ADC source (`"ext"`); its value is a number that never changes, or a list of
  `(time, value)` points, where a value holds from its time until the next point and the input is
  0 before the first point. Times are seconds since t0 (the start of the body; with `start_on`,
  since the start of the wait for its edge). `"uart"` is a list of `(time, bytes)`, the bytes the
  pod receives; `"can"` is a list of `(time, id, data)` or `(time, id, data, ext)`, the frames it
  receives. A `bp.gpio(pin).read()` gives 0 or 1, a `bp.adc_read(source)` the value in volts. A
  read of a pin the program drives gives the level it drives.
* `replies` gives the data of the calls that return a reply (`i2c.read`, `spi.xfer`,
  `power_status`, ...): `{"i2c.read": {"data": [1, 2]}}`, or a list of replies used in order. A call
  without one gets `{}`.
* An input the program reads or waits on and `inputs` does not have raises
  `SequenceSimulationError`, naming it. A wait whose edge, bytes or frame does not come within its
  timeout is a `wait_timeout` fault, as on the pod.

The result has the pod's shape: the steps (every occurrence, with `iter`, and the first 128 then
each step's last, as the pod lists them), `faults`, `checks`, `value`, `monitors`, `safe_state`
and `max_duration`. The function's fault policy applies as in a real call: a failing fault raises
`SequenceFaultError`, with the result in `err.result`. `r.simulated` is True, and a saved simulated
result stays marked.

What the model keeps from the pod: the timeline rules (`sleep()` and `at()`, `at()` after a wait
counting from its edge, a step 60 us after a wait's edge or 2.06 ms after one with a timeout over
100 ms, 20 us after a decision, chained steps as the plan has them), the expression rules, reads in
a condition running as their own steps, deadlines, polled waits on their `every`, monitors (with no
samples during an edge wait, as on the pod), `max_duration` timers, the run's `timeout`, `safe_state`
and `finally`.

What it does not model, so check these on a pod:

* How long a command takes: every step takes no time, so a decision after a slow step (an ADC read,
  an I2C transfer) comes earlier than on the pod. The result has no `issued`, `late`, `effect` or
  `timing`, and `assert_timing()` raises `SequenceSimulationError` on it. The levels are the plan's.
* Gate checks and refusals by a command's handler (a pin in use, CAN not started), and errors a
  command returns: every command succeeds.
* UART bytes and CAN frames are seen when they arrive; the pod sees them up to about 1 ms later.
* A `max_duration` on a pin assumes the pin was released before the run, as the plan does.
* `capture=`, `trigger_out`, `mark_steps`, the link timeout, aborts and retries.

## The result

```python
r = pin_pulse(benchpod)
r.value, r.status           # what the function returned; done, failed or aborted
r.verdict                   # passed, failed, error or inconclusive (see Verdicts)
r.steps                     # SequenceStep: planned, issued, end, late (seconds), line, cmd, section, data,
                            # level, resource, effect, masked, late_ns, conflict_with, trigger; with control
                            # flow one per occurrence: static, iter, anchor, after_decision, expired
r.steps_truncated           # StepsTruncated: occurrences the pod did not list (None normally)
r.timing, r.trigger_out     # SequenceTiming and TriggerOut: see Timing levels (None when not reported)
r.faults, r.checks          # SequenceFault, SequenceCheck
r.attempt, r.attempts       # which try this is, and the earlier results of a retried run
r.source, r.run_id
print(r.timeline())         # a text table of the steps
r.assert_timing(tol=100 * us)
```

Times are seconds since the start of the body (setup steps have none). `late` is how far a step
started after its planned time. For a best-effort step that is measured, not enforced:
`assert_timing` is where a test says how much lateness it accepts, and it raises
`SequenceTimingError`, listing the worst steps. A bounded step has the 2 us bound of its level.

A failing verdict raises when you call the function, so a result you hold normally passed.
`r.faults` lists every fault whatever the policy did. A `SequenceFault` has `cat` (the category),
`owner` (`bench` or `dut`), `message`, `step`, `line`, `code` (a BP code, when there is one), and
what the policy did with it: `action`, `level` and `attempt`.

## Recording a few calls

For a few straight-line steps you can skip the function and record ordinary SDK calls:

```python
with benchpod.sequence() as seq:
    benchpod.gpio("WAKE").high()            # recorded, not sent
    seq.sleep(1 * ms)
    benchpod.gpio("WAKE").low()
print(seq.source)                           # the text that was compiled and run
seq.result.assert_timing(tol=100 * us)
```

Inside the block, `BenchPod` methods that send one pod command are recorded, and each is turned
back into the sequence call that makes it. On leaving the block the sequence is compiled and run
like an `@on_pod` function. `seq.sleep(t)` and `seq.at(t)` add timing; `with seq.setup():` and
`with seq.finally_():` pick the section; `with seq.step_faults(bus="ignore"):` sets the fault
policy for the calls inside. `benchpod.sequence(...)` takes the same options as `@on_pod` (`faults`,
`timeout`, `async_`, the timing options `require`, `trigger_out`, `mark_steps`, `allow_overlap` and the safety options
`safe_state_on`, `link_timeout`) and returns a `SequenceRecorder`; its `recording()` says whether the current thread is inside the
block (calls from other threads are sent as usual).

Do your setup (a bus, wiring) before the block. A call that has no sequence command, or needs a
reply halfway, raises `SequenceRecordError` naming the command (and the reason, for the calls the
table lists as not available), and nothing runs. A recorded read returns an empty dict that is
filled after the block with the step's value: `{"value": 3.3}` for `adc_read` (volts). A step's
reply is also in `seq.result.steps[i].data`. For anything longer, write a function.

The SDK claims a pin (`benchpod.gpio(3)`: output, starting low) and sets its level in separate
commands; in the block each is one call (`bp.gpio(3).low()`, then `bp.gpio(3).high()`). A level
set on a pin claimed before the block is recorded with the pin's mode, which the recorder reads
from the pod (it is the one command the block sends); claim an open-drain pin inside the block if
the pod cannot say. A group (`gpio_pins`) becomes one call per pin. A pin read (`read_gpio`) has no
pin in its command, so write that in an `@on_pod` function.

## Fault policy

The pod reports every fault of a run; the SDK decides what each one means for the test.

| Category | Example | Owner | Default |
|---|---|---|---|
| `step_error` | the pod refused a step before it ran, or failed one (carries the code) | bench | fail |
| `connection` | the link dropped mid-run (`finally` ran on the pod); the pod reports it itself when the run's connection closed or its heartbeat ran out | bench | fail |
| `safe_state` | a step of the `safe_state` block failed (the others still ran) | bench | fail |
| `monitor` | a `monitor(...)` with `on_fail="fault"` saw its condition fail | DUT | fail |
| `max_duration` | an output was held past its `max_duration=` | DUT | fail |
| `start_timeout` | a start trigger never came | bench | fail |
| `timing` | a bounded step started more than 2 us after its planned time; a step outside a tolerance you gave; a hard step that broke its guarantee | bench | warn (fail for a tolerance you gave, and for a broken hard guarantee) |
| `capture` | the run's capture failed or could not be read back | bench | warn |
| `unsplit` | a step ran its whole command at its deadline | bench | ignore |
| `expect` | a `check` or `fail` in the sequence | DUT | fail |
| `bus` | I2C NACK, CAN error frames, UART framing error | DUT | fail |
| `power` | eFuse trip, overcurrent, rail out of range | DUT | fail |
| `wait_timeout` | a wait ended without its event (an edge, UART bytes, a CAN frame, a polled condition) | DUT | fail |
| `deadline` | a `with deadline(T, fault=True)` block ran out (the test's own limit on the DUT) | DUT | fail |

Actions: `fail`, `warn`, `ignore`, and `retry(n)` (run the whole sequence again, up to `n` more
times; bench faults only). Set one with a category, with `bench` or `dut` (every category with
that owner except `unsplit`, which you name on its own), or with a BP code such as `"BP0042"`,
the finest level.

Where it is set, most specific first:

1. the step: `bp.can.write(0x1, b"", faults={"bus": "ignore"})` inside a function
2. the function: `@on_pod(faults={"bus": "warn"})`, or `benchpod.sequence(faults=...)`
3. the test: `@pytest.mark.benchpod_faults(bus="warn")` (a mark closer to the test wins over one on
   its class or module)
4. the session: `benchpod.faults.set(bus="warn")` (`FaultPolicy`: `set`, `set_code`, `clear`, `get`)
5. the project: `--benchpod-faults bench=retry(2),dut=fail` on the command line, or
   `[tool.benchpod.faults]` in `pyproject.toml` (the command line wins)
6. the defaults above

```toml
# pyproject.toml
[tool.benchpod.faults]
bench = "retry(2)"      # flaky bench faults are retried and recorded
dut = "fail"            # DUT faults always fail
```

Whatever the action, every fault and every attempt stays in the result: `ignore` only means
"not shown", and a retried pass keeps its failed attempts in `r.attempts`. `fail` raises
`SequenceFaultError` (a DUT fault) or `SequenceBenchError` (a bench fault); both are
`AssertionError`s with the fault list and `.result`. Under pytest a bench fault is reported as
ERROR instead of FAILED, because the device under test is not to blame. `warn` raises a
`BenchPodFaultWarning` (so `-W error::BenchPodFaultWarning` also works), as does each retried
attempt. A run that stopped early with no failing fault has the verdict `inconclusive` and warns.

A `timing` fault with `guarantee_broken` (a hard step that missed its guarantee, see
[Hard timing](#hard-timing)) fails by default, whatever the tolerance; name `timing="warn"` or
`timing(max_misses=N)` at the step, function, test, session or project level to allow it.
A `timing` fault from a bounded step that started late is a warning by default (the step ran);
`bench="fail"` or `timing="fail"` makes it fail the test. A `timing` fault from a tolerance you gave
(`sleep(..., tol=)`, `assert_timing(tol=)`) fails by default. `timing(max_misses=N)` as the action
(`faults={"timing": timing(max_misses=2)}`, or `--benchpod-faults timing=timing(max_misses=2)`) lets
the first `N` timing faults of a run through as warnings and fails the rest. A `capture` fault
(the pod could not keep the capture, or the SDK could not read it back) is a warning by default; a
check or tolerance that needed the data makes the verdict `inconclusive` (see
[Verdicts](#verdicts)).

## Measured runs

A run can check itself. With `capture=` the pod records its own pins (and the ADC, if asked) on the
same clock as the steps while the body runs. After the run the SDK reads the samples back, finds
when each step's effect really reached the pins, and gives you the traces and checks on them. Use
it to show that a pulse was 100 us and not 140, that an I2C write started when planned, that the
supply settled in time, or that the device answered within a limit.

Measured runs need pod firmware with the `sequence_capture` feature; `capture=` on a pod without it
raises `UnsupportedFeatureError` before anything is sent (check with
`benchpod.supports("sequence_capture")`). Matching steps to the capture needs the sequence engine
(`pip install 'embeddedci[sequences]'`), which plans each step's pin and data; without it the capture
and the signal checks still work, `measured` stays `None`, and a `capture` fault says so.

```python
from embeddedci.benchpod import on_pod, sleep, ms, us, rising, step

@on_pod(capture={"la": ["WAKE", "READY"], "adc": "ext"})    # what the checks below look at
def wake(bp):
    bp.gpio("WAKE").high()
    sleep(1 * ms, tol=5 * us)               # the next step must land within 5 us of plan
    bp.gpio("WAKE").low()

def test_wake(benchpod):
    r = wake(benchpod)                      # raises when a tolerance is missed
    assert abs(r.steps[1].error) < 5 * us   # measured minus planned, seconds
    r.assert_timing(tol=5 * us)             # every measured step within 5 us of plan
    r.responds_within("READY", rising, within=500 * us, after=step(0))
    r.stays_in("ext", 3.2, 3.4, during=(0.2 * ms, 1 * ms), strictness=0.99)
```

### The option

`@on_pod(capture=True)` records every LA channel the program drives, plus the wiring's pins of the
buses it uses (the pod always records all 14 channels; the list says which ones the run is about).
`capture={...}` sets it yourself; the same goes for `benchpod.sequence(capture=...)` and
`on_pod_source(...)`:

| Key | Value | Default |
|---|---|---|
| `la` | channels: numbers, `"LA5"` or wiring names | the channels the program drives |
| `adc` | `True` (as routed), a source (`"ext"`, `"cal1"`, `"cal2"`, `"current_in"`) or `{"source": "ext", "rate_hz": 400000}` | no ADC |
| `pre` | how long before t0 the capture starts, seconds (`100 * us`) | 100 us |
| `post` | how long after the body's last step it goes on, seconds (`1 * ms`) | 1 ms |
| `rate` | the LA sample rate, hertz (24 MHz divided by a whole number, at most 12 MS/s) | the fastest rate whose memory holds the window |

The sample memory limits the window: 5.4 ms at 12 MS/s, 49 ms at 4 MS/s, 0.69 s at 3 MS/s and 21 s
at 100 kS/s (the ADC holds 5.2 s at 400 kS/s). A longer window is cut, not refused: the capture
holds the part from `pre` on and says `truncated`. The pod refuses a capture it cannot arm with
`BP0112` (`seq_capture_unavailable`, with a `reason`: `rate`, `memory`, `bandwidth`, `engine`,
`gateware` or `board`, and the fix); nothing ran. A body step that needs the capture engine
(`adc_read`, `adc_range`) cannot run in the body of a captured run.

### What a step gets

| Field | Meaning |
|---|---|
| `measured` | when the effect was seen, seconds since t0, or `None` |
| `measured_width` | a pulse's width |
| `measured_end` | a pulse's trailing edge, or the end of a decoded frame |
| `measured_ok` | a frame step: the decoded bytes equal the bytes sent |
| `error` | `measured` minus `planned`, seconds |
| `capture_missed` | the capture should show this step (a pin write, a frame) and nothing in it matched: `assert_timing` is then `inconclusive` instead of falling back to the pod's own lateness |
| `tol` | the step's tolerance, when `sleep(..., tol=)` gave one |

What each step is matched to:

* `gpio` levels, `trigger_out`, `mark_steps`: the nearest edge of the right direction on its pin
  (an edge is used by one step only). `gpio.pulse` and `la_step`: the first edge, then the width.
* `spi.xfer`: chip select falling is `measured`, chip select rising `measured_end`, and the frame is
  decoded with the SPI decoder (`measured_ok`). `i2c.write`: the START condition, the STOP, and the
  I2C decoder's address and bytes. UART writes (when the program has them) the start bit, with the
  UART decoder. Bus pins come from the program's `*.start` step, else the wiring.
* `dac_output`, `power_on`, `power_off`: the time the ADC trace crosses 50 % between the level before
  and the level after, when the capture has the ADC and the change is over 20 mV. Else `None`.
* everything else: `None`.

An edge between sample `i - 1` and `i` is placed at `i - 0.5`, so a measured time is within half a
sample of the edge; `r.capture.t0_uncertainty_ns` is how well the pod places t0 in the samples
(100 ns). A step is searched for within 25 us of its effect when it is bounded, and from 50 us
before its issue time to 2 ms after it when it is best effort.

### The capture

`r.capture` is a `SequenceCapture`: the pod's report (`la_rate_hz`, `la_t0_sample`, `adc_rate_hz`,
`adc_source`, `pre_us`, `post_us`, `t0_uncertainty_ns`, `truncated`, `error`) and the traces. `r.capture.la`
is a `LaCapture` and `r.capture.adc` a `Capture` (volts and counts), both with `t0` set (seconds
from the first sample to t0), so the existing decoders and analyses run on them:

```python
r.capture.la.decode("i2c", sda=1, scl=2)
r.capture.la_edges(3, "rising")             # (seconds since t0, level) pairs
t, volts = r.capture.adc_trace()            # times since t0
```

More on `SequenceCapture`: `la_t0_sample` and `adc_t0_sample` (where t0 falls in each stream, with a
fraction), `stop_us` (the last kept sample), `la_channels` (the channels the run asked about),
`kept` (False when the pod kept no samples; `error_reason` says why), `has_la` and `has_adc` (the
trace is there), `read_error` (why the SDK could not read it back), `la_time(i)` and `adc_time(i)`
(seconds since t0 of a sample), `la_span()` and `adc_span()` (first and last sample time),
`la_trace(ch)`. The result also keeps what saving needs: `r.wiring_names`, `r.options` (the options
sent), `r.line_offset`, and each step's `call` (the call that made it, `"gpio.high"`, set in a
measured run). `to_saved()`, `from_saved()` and `set_traces()` are what `save`, `load` and the read-back use.

### Checks

Checks run on the host, after the run, on the capture. Each returns a `CheckResult` (`status`,
`measured`, `message`, `at`; it is true when it passed). A signal is a wiring name or LA number
(digital, from the LA) or `"ext"` or another ADC source (analog). `after=` is a time since t0, a
step (`step(4)` by index, `step("power_on")` the first step of that call, `line(12)` the first step
on that line); `during=(start, stop)` is seconds since t0.

| Check | Passes when |
|---|---|
| `r.assert_timing(tol=)` | every body step is within `tol` of plan: by its `error` when measured, else by how late the pod started it |
| `r.stays_in(signal, lo, hi, during=, strictness=1.0)` | at least `strictness` of the samples in the window are in `lo..hi` |
| `r.settles_within(signal, target, tol=, within=, after=)` | the signal is within `target +- tol` at most `within` after `after`, and stays there to the end of the capture |
| `r.responds_within(signal, edge, within=, after=)` | the signal has a `rising` or `falling` edge at most `within` after `after` |
| `r.cycle_time(signal, period, tol=, during=)` | every period between rising edges in the window is `period +- tol` |

A failing check adds a fault to `r.faults` and the fault policy decides what it means, like any
fault. The signal checks add `expect` (owner DUT, fails by default); `assert_timing` adds `timing`
(owner bench, fails by default because you gave a tolerance). Failing by default means the check
raises (`SequenceFaultError`, or `SequenceBenchError` for a bench fault, which `SequenceTimingError`
is too); `faults={"expect": "warn"}` warns instead and the check returns its failed `CheckResult`.
A check that needs data the capture lacks (no capture, the capture failed, the window is outside
it) is `inconclusive`: it adds a `capture` fault and the verdict becomes `inconclusive`.

### Tolerances on steps

`sleep(1 * ms, tol=50 * us)` sets the tolerance of the next step. The SDK carries it as metadata (the
pod's compiler does not see it). After a captured run each such step is checked against its `error`:
a step outside it adds a `timing` fault that fails by default, and a step that could not be measured
leaves the verdict `inconclusive`. In a run without `capture=` the tolerance is not checked and the
SDK warns.

### Verdicts

`r.verdict` is one of:

| Verdict | Meaning | pytest |
|---|---|---|
| `passed` | the body ran to its end and no fault failed it | passes |
| `failed` | a fault owned by the device under test failed it (`expect`, `bus`, `power`, `wait_timeout`) | FAILED |
| `error` | a bench fault failed it (`step_error`, `timing`, `connection`, ...) | ERROR |
| `inconclusive` | no fault failed it, but its evidence is missing: the body ended early, or the capture failed while a check or a tolerance needed it (`r.verdict_reason` says why) | FAILED with the reason |

`--benchpod-inconclusive=skip` (or `benchpod_inconclusive = skip` in the ini file) skips such a test
instead. A failing verdict raises when the function is called or the check runs, so the exception
carries the result (`e.result`).

`retry(n)` reruns the whole sequence for a bench fault; every attempt stays in `r.attempts` (each
with its own capture and faults) and goes into the saved run.

### Saved runs

```python
r.save("wake.seq.json.gz")                  # one file: JSON with the capture's samples, gzip
old = SequenceResult.load("wake.seq.json.gz")
old.stays_in("ext", 3.2, 3.4)               # every check works offline; the result is marked
assert old.check_results[-1].reevaluated    # reevaluated=True
```

The file holds the program source, its arguments, the wiring, the firmware version, the run options,
the planned steps, the steps with their measured fields, the faults, the checks, the capture and the
earlier attempts. With `--embeddedci-upload` (or any run folder: `--embeddedci-run-dir`) the pytest
plugin saves the sequences of each test as `seq/<n>-<name>.seq.json.gz` in the run folder and lists
them in the case's `sequence_runs`; the upload sends them with the run, for passing tests too.

### An HTML report

A saved run, or the runs of a whole test session, can be read as one HTML file that needs no pod, no web
app and no other files (inline CSS and SVG, no scripts), so it can be attached to a CI run or mailed.

```bash
pytest --benchpod-html=report.html                      # every sequence run of the session, per test
python -m embeddedci.benchpod.sequences.report wake.seq.json.gz -o wake.html    # saved runs
```

`benchpod_html = report.html` in the ini file does the same as the option (a relative path counts from the
directory pytest was started in). The report lists, per test (the failed ones open):

- the test's outcome and the run's verdict, with the reason of an `inconclusive` one;
- the faults, each with its `file:line`, the source line, its category, step and what the fault policy
  did with it (`fail`, `warn`, `retry(n)`), and the checks that held or failed;
- the step table: the file line, section, task, command and timing level, the planned time, the time the
  step actually started and how late that was (a wait also says which edge it saw and when), plus
  the measured time and error of a run with a capture;
- the tasks, the monitors with their counts, what `safe_state` did, `max_duration` outputs, the link, and the
  timing summary (hard and bounded steps, worst lateness, timing misses, pod load);
- a timing chart (one row per body step, grouped by task: a diamond at the planned time, a bar from the start to the
  end of the step, the task spans behind their rows, a dashed line where `safe_state` ran) and a chart of
  each step's lateness;
- the program's source, with the lines that faulted or failed a check marked.

The report is written when the session ends, and only for tests that ran a timed sequence (the line
`BenchPod sequence report: <path>` says where). A retried sequence has a section per attempt. The option does
not work with `pytest-xdist` workers (each worker would see only its own tests); run the suite without `-n`
for the report, or make the report afterwards from the saved runs of a run folder
(`--embeddedci-run-dir`) with the command above. The `benchpod seq show FILE` command of the CLI prints a
saved run as text.

## Timeline mode

Needs pod firmware with the `sequence_timeline` feature. On any other pod, entering the block raises
`UnsupportedFeatureError` before anything is sent; `@on_pod` functions and `with benchpod.sequence()` blocks work
there as before.

Timeline mode keeps a test in ordinary Python and still runs its commands at times on the pod's clock:

```python
from embeddedci.benchpod import ms

def test_pulse(benchpod):
    with benchpod.timeline(lead=50 * ms) as tl:
        benchpod.gpio("FOOBAR").high()
        benchpod.sleep(1 * ms)              # moves the timeline; nothing sleeps on this computer
        benchpod.gpio("FOOBAR").low()
        v = benchpod.adc_read("ext")        # a read waits for its value: a sync point
        assert v.voltage > 3.0              # plain Python, after the sync point
        benchpod.can_write(0x123, b"\x01")  # the timeline goes on from the read, plus the lead
    print(tl.result.verdict, tl.result.clock["drift_ppm"])
```

How it works:

* The SDK keeps a virtual clock. The timeline starts at the pod's clock plus `lead`, and only `benchpod.sleep()`,
  `tl.sleep()` and `tl.at()` move it (`sleep` and `at` from `embeddedci.benchpod.pod` do the same inside the block).
  Each SDK call that is one pod command is stamped with the timeline's time and queued on the pod, which runs it then,
  with the same executor and timing levels as an `@on_pod` sequence. `tl.now` is the timeline's time in seconds.
* A read (any call that returns a value: `adc_read`, `gpio(pin).read()`, `i2c` and `spi` transfers, `power_status`
  ...) is a sync point: the SDK waits for the value and returns the SDK's usual result object. After it, the timeline
  goes on from the pod's clock plus `lead`. So the time between a read and the next command is not timed: when a
  decision must happen on the pod at a known time, write an `@on_pod` function.
* `tl.sync()` is a sync point without a read: it waits until the pod ran everything sent so far, reports the faults,
  and restarts the timeline from the pod's clock plus `lead`. Use it after the test spent time on something else.
* The `lead` absorbs the network and the Python code between commands: 50 ms by default on the LAN and USB, 500 ms over
  the cloud. Time spent in Python does not move the timeline, so a test that computes for longer than the lead makes
  the next commands late: call `tl.sync()` first.
* A command that reaches the pod after its time runs at once and is a `timing` fault with `late_arrival` (and
  `late_us` in `fault.raw`). With the default policy it is a warning at the line of the command;
  `faults={"timing": "fail"}`, or `tol=` on the `sleep` before it, makes it fail the test.
* Faults (a refused command, a step error, a late arrival, a bus fault) are raised at the next sync point (a read,
  `tl.sync()` or the end of the block), with the file and line of the command. A fault the policy fails also stops
  the timeline on the pod at once: the pod drops what is queued and runs `finally`.
* The pod's clock is modelled from clock reads: the smallest round trips, a decaying fit of offset and drift, and
  outlier rejection. Commands are stamped against the latest the pod's clock can be, so a stamp is never in the
  pod's past because the model was optimistic. `tl.result.clock` has the model's numbers (`min_rtt_ms`,
  `drift_ppm`, `sigma_us`, `margin_us` ...).
* A heartbeat thread sends batched commands when they are due and polls the pod when nothing was sent for a quarter
  of `link_timeout` (2 s by default, 10 s over the cloud). If this computer goes quiet for longer (a crash, a lost
  link), the pod stops the timeline: `safe_state`, then `finally`, then a `connection` fault.

Commands for when the timeline ends, or trips, are declared at the start of the block:

```python
with benchpod.timeline() as tl:
    with tl.safe_state():                   # on a lost link, the timeout or an abort, before finally
        benchpod.gpio("EN").low()
    with tl.finally_():                     # always, at the end
        benchpod.target_power("5v", on=False)
    benchpod.gpio("EN").high()
    ...
```

### Monitors and tasks on a timeline

Needs pod firmware with the `sequence_timeline_guard` feature (and `sequence_tasks` for a task); on any other pod,
entering the block raises `UnsupportedFeatureError` before anything is sent.

`guard=` takes an `@on_pod` function that the pod runs next to the timeline. It holds only what runs beside the timed
commands: `with prepare():`, `with safe_state():`, `monitor(...)` statements, `with task(...):` blocks, and optionally a
`try:` around the monitors and tasks with a `finally:`. The timed commands stay in the `with benchpod.timeline()`
block.

```python
from embeddedci.benchpod import on_pod, ms, us
from embeddedci.benchpod.pod import monitor, safe_state, sleep, task

@on_pod
def charger_guard(bp):
    with safe_state():                  # on a monitor trip, a lost link, the timeout or an abort
        bp.gpio("CHG_EN").low()
    monitor(bp.gpio("ESTOP").read() == 0, every=100 * us, on_fail="safe_state", name="estop")
    with task(name="watchdog"):         # runs next to the timeline, on the pod
        for _ in range(600):
            bp.gpio("WDI").high()
            sleep(1 * ms)
            bp.gpio("WDI").low()
            sleep(9 * ms)

def test_charge(benchpod):
    with benchpod.timeline(guard=charger_guard) as tl:
        benchpod.gpio("CHG_EN").high()
        benchpod.sleep(500 * ms)
        assert benchpod.adc_read("ext").voltage < 4.2
        benchpod.gpio("CHG_EN").low()
    print(tl.result.monitors, tl.result.tasks)
```

* A monitor watches from the timeline's start to its end, with the rules in [Safety](#safety): at most 4, 40 % of the
  pod's time together, timed commands first (a sample due during a command's window runs right after it).
  `with monitor(...):` (a block) is refused in a guard.
* A task starts when the timeline opens and runs next to its commands. At most 3 tasks; when the timeline ends a task
  still running is cancelled, unless `join=True` (the end waits for it). A command on a pin or bus a task uses is
  refused (`BP0114`, a `step_error` at the command's line); a command that collides with a task's step at run time is
  a `timing` fault.
* A monitor with `on_fail="safe_state"` (or `"abort"`) stops the timeline on the pod at once: the queued commands are
  dropped, the tasks are cancelled, then `safe_state` and `finally` run. The test gets the `monitor` fault at its next
  sync point, with the monitor's file and line, as the fault policy says. With `on_fail="fault"` the timeline stops
  only when the policy fails `monitor` faults (the default).
* `tl.safe_state()` and `tl.finally_()` still work with a guard that has none of its own.
* The guard's own `faults=`, `timeout` and run options are not used: the timeline's options apply.
* `tl.result.monitors`, `tl.result.safe_state` and `tl.result.tasks` (`SequenceTask`, see [Tasks](#tasks)) come
  from the pod, with lines in the guard's file; the tasks' steps are in `tl.result.steps`.

What can be on a timeline: the commands a sequence has (the built-in table in [What goes in a sequence](#what-goes-in-a-sequence)),
except setup commands (`set_la_voltage`, `fpga_image`, `calibration`). Anything else (flashing, captures that stream,
the UART bridge, wiring changes) raises `TimelineError`: call it before or after the block. While a timeline is open
the pod runs only its timed commands; `status` and `ping` still answer. Claim pins before the block (or inside it with
`benchpod.gpio(pin, "output")`): the pod does not answer pin questions while a timeline runs.

Options of `benchpod.timeline()`: `lead` (2 ms to 10 s, default `"auto"`), `faults` (the fault policy, as in
`@on_pod`), `timeout` (the longest the timeline stays open, up to 600 s), `link_timeout`, `safe_state_on` (as in
`@on_pod`) and `report` (`"all"`: the pod reports every command's times, not only reads and failures).

The block returns a `TimelineSession`; after it, `tl.result` is a `TimelineResult`, a `SequenceResult` with:

```python
r = tl.result
r.verdict          # passed, failed, error or inconclusive, as for a sequence
r.steps            # the commands the pod reported (reads, failures; every one with report="all"), then finally
r.faults           # every fault, with its action; step is the command's number, line its line
r.items            # commands sent
r.late_arrivals    # timing faults with late_arrival
r.lead             # seconds
r.clock            # the clock model: min_rtt_ms, accept_rtt_ms, sigma_us, drift_ppm, drift_unc_ppm, margin_us ...
r.sites            # {command number: (file, line)}
```

A fault the policy fails raises `SequenceFaultError` (a DUT fault) or `SequenceBenchError` (a bench fault) out of the
block; a call that cannot be on a timeline, or a timeline the pod stopped for another reason, raises `TimelineError`.

## Limits in this release

* At most 16 KB of source and 512 steps; the body may run up to 60 s (`timeout` up to 600 s).
* Only the commands in [Timing levels](#timing-levels) run bounded, and the ones that write the FPGA run
  hard when the steps are about 41 us or more apart, 45 us or more inside a loop ([Hard timing](#hard-timing)). Every other command runs whole
  at its step's deadline, so its effect lands a few microseconds to a few hundred microseconds
  after its planned time, depending on the command. Read `late` and `level` in the result.
* While a sequence runs, the pod answers other commands with `busy`; `status` and `ping` still answer.
* Safety: at most 4 monitors (40 % of the pod together), 16 `safe_state` steps and 100 ms of sleep in them, 8 outputs
  with a `max_duration`; see [Safety](#safety).
* Tasks: at most 3, at the top level of the body, no `monitor()` inside a task and no `mark_steps` with tasks; see
  [Tasks](#tasks).
* Control flow has the limits in [Control flow](#control-flow): loop bounds known before the run, at most 10000
  iterations and 4 nested loops, `while` only inside a deadline, 16 variables, `at()` not after or inside a
  block. The result lists the first 128 step occurrences.
* A run's capture holds 65 536 LA samples at 12 MS/s (5.4 ms), 2 097 152 from 3 MS/s down; see
  [Measured runs](#measured-runs).
