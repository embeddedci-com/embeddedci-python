# Timed sequences: how-to guides

Short recipes. The [tutorial](sequences.md) comes first; every call and option is in the [reference](sequences-reference.md).

## Waiting for an edge

A sequence can wait for the DUT: `bp.wait_for(rising("READY"), timeout=10 * ms)` stops the body until
that pin has the edge, and the steps after it are timed from the edge, on the pod's FPGA clock, not
from the moment the wait began. Needs pod firmware 4.1.0 or later. `rising`, `falling` and `edge` (either edge) come from `embeddedci.benchpod.pod`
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
([Hard timing](sequences-how-it-works.md#hard-timing)), however long the wait took.

**Reaction time.** The first step after the wait comes at least **60 us** after the edge: the pod sees the
edge within two status reads of the FPGA (about 26 us) and arms the next step (about 24 us for a `gpio`).
A wait with a timeout over 100 ms lets the pod do other work between polls, so its reaction time is
**2.06 ms**. A step planned closer to the edge moves to the reaction time and says `after_edge` (the steps
after it move with it until the next `at()`). A step planned at the same time as the wait (right before it,
with no `sleep()` between) gets the edge latch set just before it runs, so an edge that answers that step is
never missed; that step runs bounded or best effort, not hard.

**Result.** The wait is a step with `cmd == "wait_for"` (`r.waits` lists them; `step.is_wait`). It has
`la`, `edge`, `timeout`, `planned`, `issued` (when the latch was set), `end` (when the pod saw the edge),
`event_time` (when the edge happened, seconds since t0), `waited` (from the latch to the edge) and `fpga_ticks`
(the edge on the FPGA counter, the scale of `timing.fpga.t0_ts`; `edge_from_poll` is True instead when the sync
edges failed and the time is when the pod saw it). `seen_late` is set when the pod saw the edge later than its
detection time (a step before the wait that raised the pin early in its write): the steps after the wait move
by that much, so the first one keeps its reaction time. Times of the steps after a wait stay seconds from t0, so
a step's `planned` is the edge plus its offset. `r.table()` shows each wait's edge and `waited` in a `note`
column.

```python
r = handshake(bp)
w = r.waits[0]
w.event_time, w.waited, w.fpga_ticks      # 0.001204, 0.0012, 28884
r.steps[2].planned                    # event_time + 60 us, if BOOT0 was planned right after the wait
```

**Timeout.** No edge within the timeout is a `wait_timeout` fault (owner: the DUT, fails by default): the wait
step says `ok=False`, the steps after it do not run and `finally` runs. Relax it with
`faults={"wait_timeout": "warn"}` where an absent edge is acceptable: the body still stops at the wait, so the test
does not fail but the verdict is `inconclusive`, and `r.verdict_reason` names the wait that timed out.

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
r.t0_edge_fpga_ticks  # the edge on the FPGA counter
```

`start_on` takes `rising(pin)`, `falling(pin)`, `edge(pin)`, a bare pin (rising) or `{"la": pin, "edge": ...}`;
`start_timeout` is in seconds (default 10, at most 600). No edge in time is a `start_timeout` fault (owner:
the bench, fails by default) and nothing in the body ran (`finally` did). The run's `timeout` counts from
t0's wait start, not the edge.

**What the pod refuses** (`BP0113` `seq_wait_unavailable`, nothing ran; a `step_error` fault with the pod's
reason and fix): `gateware` (too old for edge waits), `pin` (the pod drives the pin: an output, a bus or an emulation
on it, or the run's `trigger_out` or `mark_steps` pin; a step that makes it an output before the wait fails the
run at the wait), `trigger_out` (`start_on` with `trigger_out`: t0 is the external edge) and `capture`
(`start_on` with a run's `capture`). A pin must be an input, so give the DUT's signal a pull (or drive it from
the DUT) rather than from the pod.

**Captures.** `wait_for` works with `capture=`: the window grows by the waits' timeouts. Without a rate the pod
picks the fastest LA rate that holds that window, but not below 1 MS/s when the body has waits; a longer
window is truncated (`capture.error` says where), since the edge usually comes long before the timeout. The
default LA channels of a capture include each wait's pin (and `start_on`'s, where the pod allows it).

**Offline.** `fn.compile()` compiles waits; `fn.plan(wiring=...)` shows each wait's level `wait`, its
pin, edge and timeout in the `note` column, and the steps after it at their reaction time (`after_edge`),
without a pod. A `start_on` pin the wiring lacks stands in for a free channel.

## Control flow

A sequence can decide on the pod, on its own clock, without a round trip to the PC. Needs pod firmware 4.1.0 or later (an older pod is refused before anything is sent, with the
version it needs). The SDK sends the source as you wrote it: the pod's compiler does the work, so `fn.compile()`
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
expiry is a `wait_timeout` fault. The entry of a wait that was met has `event_time`: the time of the read that met
it. The edge form `bp.wait_for(rising(pin), timeout=...)` is unchanged ([Waiting for an edge](#waiting-for-an-edge)).

**The result.** `r.steps` lists every occurrence of a step:

```python
r = ramp_check(benchpod, n=3)
for s in r.steps:
    print(s.static, s.iter, s.planned, s.late, s.after_decision, s.value)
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
* `step.value` is a read's number (`1.6` for an ADC read in volts, `0` or `1` for a pin) or, for a call with several
  fields (`bp.power_status()`), its reply; `step.reply` is always the pod's whole reply (`{"value": 1.6}`), None when
  the call had none. Each pass has its own (the pod keeps at most 2 KB of them a run). Saved runs keep the reply
  under `data`, as before.
* A `with deadline` block and a polled `bp.wait_for(condition)` are entries of their own, `step.is_deadline` and
  `step.is_wait` (`wait_kind` `"poll"`), with `waited` (seconds) and `expired`. A step in a branch that was not
  taken is not listed.
* The pod lists the first **128** occurrences, in the order they finished, then each step's last one. Past that,
  `r.steps_truncated` (`StepsTruncated`) has `dropped` and, for every step that ran more than once, `per_step`
  (`StepStats`: `count`, `faults`, `late_min`, `late_max`, `late_mean`; `r.steps_truncated.stats(4)`). When the
  listed occurrences do not fit in the reply, `r.steps_cut` says how many at the end are left out. The faults and
  checks of the run cover every occurrence, and `assert_timing()` compares each step's `late_min` and `late_max` in
  `per_step` with its tolerance too.
* A result too large for the pod's reply buffer comes back with no steps (`r.steps_unavailable`): the run has a
  `step_error` fault and fails, because nothing in it says whether the steps were on time. Shorten the run, or
  print less and use fewer steps in loops.
* `r.table()` has an `iter` column and a note for decisions, deadlines and waits; the counts of a truncated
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

**Offline.** `fn.compile()` compiles any of this without a pod. `fn.plan()` lists each program step once, at
its first pass, with `loops` (how many loops are around it), `after_decision`, and `Plan.flow` (`FlowStep`:
loops with their `range` (a `while` has `while_loop` set), decisions, deadlines with `timeout` and `fault`, polled waits). Printing it shows them
under the table. `require=` is checked on the plan.

## Calling functions

A sequence can call other functions of its file, so a pulse or a read you use often is written once. The called
function takes the pod first, and the call is a statement of its own, all of an assignment, or all of a `return`:

```python
from embeddedci.benchpod import on_pod, sleep, check, us


def pulse(bp, pin, width=10 * us):
    bp.gpio(pin).high()
    sleep(width)
    bp.gpio(pin).low()


def settle(bp, src="ext"):
    v = bp.adc_read(src)
    return v * 2


@on_pod
def boot(bp, n=3):
    try:
        for i in range(n):
            pulse(bp, "WAKE", width=50 * us)
        v = settle(bp)
        check(v > 3.0, "rail low")
        return settle(bp, "cal1")
    finally:
        pulse(bp, "NRST")
```

`@on_pod` collects the functions the sequence calls as `name(bp, ...)` (and the ones they call), sends them before
the sequence in one source, and the pod copies each called body to its call. Nothing is added at run time: the steps
run as if you had written them where the call is, with the same timing. In the plan and the result each copy is its
own steps, and `step.line` is the line in the called function, so an error or a fault inside a helper points at the
helper's file and line. `fn.compile()`, `fn.plan()` and `fn.simulate()` take the calls the same way.

* Arguments are bound where the call is, by position or by keyword, with the function's defaults for the rest. The
  function sees only its own names, and they end with the call. A read in an argument runs as a step before the call.
* `return value` must be the last statement of a called function, at its top level. A call inside an expression
  (`settle(bp) + 1`) is refused: assign the result first.
* Calls may go in `with setup():`, the body, a task, `safe_state()` and `finally`, not in a fault set. A called
  function may use control flow and `with deadline(...)`, but no `monitor(...)`, `with monitor(...)` or `with task(...)`:
  put those in the sequence and call the function inside them.
* Refused: recursion, a function that is never called, a call without the pod first, a missing or unknown argument.
  At most 8 functions in one source, calls 3 deep, and calls count as blocks for the 5 levels of blocks inside each other.
* Helpers in the sequence's file must be above it. A helper may also come from another file
  (`from rigs import pulse`, then `pulse(bp)`; import it without `as`). Then the pod gets the helpers first, in one
  text, and its line numbers are lines of that text: refusals, faults and warnings name the right file and line
  (`rigs.py:12`), and in a result `r.where(line)` gives the `(file, line)` of any `line` it holds (a step's, a
  fault's, a print's; `r.linemap` is the table behind it, `None` when everything is in one file). (With `on_pod_source(text)` the text holds the helpers first and the sequence last.)
* Needs pod firmware 4.1.0 or later with `sequence_calls`; on an older pod the call raises `UnsupportedFeatureError`
  before anything is sent.

## Printing

`print(...)` (or `log(...)`, the same) in a sequence records a line in the run's result, with the time it ran:

```python
@on_pod
def sweep(bp, n=3):
    for i in range(n):
        v = bp.adc_read("ext")
        print("pass", i, "ext", v, "V")
        sleep(1 * ms)
```

```python
r = sweep(benchpod)
for p in r.prints:
    print(p.t, p.line, p.text)       # 4.1e-05 6 pass 0 ext 3.3 V
```

`r.prints` lists `SequencePrint` entries in the order they ran: `line` (the line in your file, also inside a called
function), `t` (seconds since the body's start; in `setup` and `finally` since the section's start), `text`, `sec`
(`setup`, `body`, `finally` or `task`) and `task` (the task's number for a task). `print(r)` shows them under the
faults. `r.prints_dropped` counts the lines the pod could not keep.

* The text is the values joined by a space: numbers (a read, a loop variable, a variable: taken when the line runs),
  text, bytes (`b'\x01'`) and lists of numbers.
* A print is a best-effort step that takes a few microseconds of the pod's time where it is; it sends no command.
* Allowed in `with setup():`, the body, tasks, called functions and `finally`; not in `with safe_state():` or a fault
  set. At most 8 values, 4 of them numbers; 120 characters a line; 64 lines a run. No `sep=`, `end=` or `file=`.
* `fn.simulate()` prints too, at the time of its model of the run.
* Needs pod firmware 4.1.0 or later with `sequence_print`; on an older pod the call raises `UnsupportedFeatureError`
  before anything is sent.

## Waiting for UART and CAN

A sequence can wait for the DUT's serial traffic and time its next steps from the moment the pod saw it, like
an edge wait. Needs pod firmware 4.1.0 or later.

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
  arrive, so `event_time` is about 0.1 ms after the last stop bit when the pattern comes in a stream of bytes. When the
  pattern arrives after a quiet line, it is up to **1 ms** (measured 0.04 to 0.39 ms on the bench). A wait with a
  `timeout` of 100 ms or less reads without a break, so its match is seen within about 0.1 ms. `event_time` is the
  time the pod saw the bytes, not the time on the wire.
* The result entry is `step.cmd == "uart.wait_for"` or `"can.wait_for"`, `wait_kind` `"uart"` or `"can"`, with
  `edge` set to the same word, `event_time` (when the pod saw it), `waited`, `timeout` and, for a UART wait, `la`
  (the rx pin); a CAN wait has no `la`. A timeout is a `wait_timeout` fault (owner DUT, fails by default).
* A default capture around a UART wait records the wiring's UART pins.

## Safety

A sequence can watch the device under test while its body runs and put the bench into a safe state when something
goes wrong, without waiting for the PC. This needs pod firmware 4.1.0 or later; a program that uses it on older firmware raises
`UnsupportedFeatureError` before anything is sent.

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
or `count`; the error's fix says what to change). `fn.plan()` lists each monitor with its cost and share of the
pod (`Plan.monitors`, a list of `PlannedMonitor` with `read`, `every`, `cost`, `load_pct`; and `monitor_load_pct`) before you run it.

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
| `link_timeout` | seconds (0.2 to 600), `None` or 0 for off; default 2 s on the LAN and USB, 10 s over the cloud | heartbeat for polled runs. In SDK 4.1.5 an explicit positive value selects polling even for a short run. Combining it with `async_=False` raises `ValueError` before the run starts. |
| `safe_state_on` | `"emergency"` (default) or `"any_fault"` | which faults run `safe_state` |
| `max_misses`, `miss_ignore` | from the fault policy | see below |

The poll interval of the SDK stays under a quarter of `link_timeout`. `link_timeout` and `safe_state_on` go on
`@on_pod(...)` and `on_pod_source(...)`.

When the link breaks during a run (sync or async), the pod trips and keeps the result. The SDK reconnects (retrying for
up to 10 s in all) and reads that result by its `run_id`, so the test gets the real result, with its `link`,
`safe_state` and faults, and the policy applies to it as usual. If the result cannot be read, the run has a `connection`
fault that says so. After Ctrl-C in a one-request run the SDK drops the connection, reconnects, aborts and reads the
result. On a pod without these safety features the SDK does not reconnect (a sync run's id is unknown there) and reports the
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
device, a stimulus on a second pin while the first one is measured. This needs pod firmware 4.1.0 or later; a program with a task on older firmware raises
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

* `with task(name="..."):` goes at the top level of the body: not in a loop, a branch, a deadline or
  another block. At most 3 tasks a sequence. `name` (1 to 23 characters) names the task in the result and in errors.
* The task starts when the body reaches it. Its times count from the body's `t0` at that point and `at()` in a task
  counts from the task's start. The body goes on with the statement after the block at once.
* A task holds what the body may hold (calls, `sleep`, loops, branches, waits, deadlines), except `monitor()`
  (not yet). Variables are shared with the body. `return` ends the task, and takes no value. `mark_steps` cannot run
  with tasks yet.
* A task ends at its last step (`done`), or when the body ends: the body's end waits for the task. With `cancel_at_end=True` a task still running when the body ends is
  cancelled and the step that was next does not run (`cancelled`).
* A fault in the body or in a task (a failed `check`, a wait timeout, a deadline fault, a step error) stops every
  cursor: the task that faulted ends `failed`, the others `cancelled`, then `safe_state` (when the fault trips it) and
  `finally` run as without tasks. The fault policy applies to the fault as to any other; a fault that stops the run
  without failing it (`faults={"wait_timeout": "warn"}`) gives the verdict `inconclusive`.
* The pod runs, among the body, the tasks and the monitors, the item that is due first (ties: the body, then the
  tasks in source order). A cursor in a wait is parked: the others keep running.

### Resources

Two cursors may not use one resource while both run. The pod checks it before anything runs and refuses with `BP0114`
(`seq_resource_shared`); the SDK raises `SequenceResourceError` at the later step's line, with `task` and `other_task`
(the task names, or `"body"`), `step`, `other`, `other_line` and `resource`. `fn.compile()`, `fn.plan()` and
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
decision, in a later pass of a loop) may meet another cursor's step at run time: `fn.plan()` lists those pairs in
`possible_conflicts`, and `require="hard"` refuses them (`BP0111`, `SequenceLevelError`). At run time the later step
waits for the earlier one.

### What the result says

```python
r.tasks                     # SequenceTask per task, in source order: task (1 to 3), name, line, start, end,
                            # outcome ("done", "cancelled" or "failed"), and done / cancelled / failed
r.task_named("heartbeat")   # one task by its name
r.task_steps("heartbeat")   # its steps; r.task_steps("body") are the body's
step.task                   # 0 for a step of the body, else its task's number; a task's steps have section "body"
step.waited_for          # StepRef(task, i) when the step waited for another cursor's step, else None
fault.task                  # the task whose step faulted, 0 for the body
```

Step times are seconds from the body's first `t0` for every cursor. `r.table()` adds a `task` column and a line per
task, and says which step waited for which. `fn.plan()` has a `task` per planned step, `tasks` (`PlannedTask`:
`name`, `join`, `start`, `end`, `anchored`) and `possible_conflicts` (`PossibleConflict`).

`fn.simulate()` runs the tasks as cursors on the virtual clock: starts, joins, cancels, a task's waits and faults. As
every step takes no time there, two cursors never wait for each other and `waited_for` stays `None`.

## Checking without a pod

```python
info = pin_pulse.compile()                    # compile only: raises SequenceCompileError at the bad line
info.params, info.steps, info.prog_bytes    # a CompiledSequence
tl = pin_pulse.plan(width=2 * ms)       # planned steps and times
print(tl)
```

`compile()`, `plan()` and `simulate()` run the pod's compiler as WebAssembly in your process (the SDK carries
the file, `sequences/sequence_engine.wasm`; `sequence_engine.wasm.json` beside it records the firmware commit
it was built from). They need the optional engine: `pip install 'embeddedci[sequences]'`. Without it
they raise `EngineUnavailableError` with that hint. The extra is for working without a pod (check, plan,
simulate, matching a capture to steps); calling a function on a pod never needs it.
`plan(*args, wiring=None, **kwargs)` takes the function's arguments and, optionally, a
`Wiring` to resolve names against (without one, a name that is not a number is an error). It
returns a `Plan` with `steps` (each has `cmd`, the call such as `gpio.high`, `section`,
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
r.simulator                 # "executor": the pod's own executor, on a virtual clock
r.value                     # 1
print(r.table())         # the wait saw the edge at 3 ms; the read ran at 3.1 ms
```

`simulate(*args, inputs=None, replies=None, wiring=None, **kwargs)` takes the function's arguments
(those after `benchpod`) and `wiring` as `plan()` does. The program is compiled and planned by
the pod's compiler first, so it raises the same errors as `plan()` (`SequenceCompileError`,
`SequenceScheduleError`, `SequenceLevelError`). Then the pod's own sequence executor, compiled to
WebAssembly into the same engine file, runs it on a virtual clock and a scripted world instead of
the hardware. `r.simulator` says who ran it: `"executor"`, or `"model"` for the SDK's own Python
model of the executor, which runs the program when the engine file has no executor (an older
file) or the executor's prepare step refuses the program on the simulated pod.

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
each step's last, as the pod lists them), `faults`, `checks`, `value`, `monitors`, `safe_state`,
`max_duration` and, with the executor, the timing of each step (`issued`, `late`, `effect`) and
the run's `timing`. The function's fault policy applies as in a real call: a failing fault raises
`SequenceFaultError`, with the result in `err.result`. `r.simulated` is True, and a saved simulated
result stays marked.

With the executor the program runs the pod's own code, so what the pod decides in software is the
pod's: the timeline rules, the expressions, deadlines, polled waits on their `every`, monitors,
`max_duration` timers, the run's `timeout`, `safe_state`, `finally`, tasks, the planning of hard
steps (the FPGA's strobe and the edge latch for `wait_for`) and the fault wording. The virtual
pod has a cost for each command (a target power change 300 us, an I2C transfer 250 us, a GPIO
write 30 us, and so on) and an FPGA counter at 24 MHz, so a wait sees its edge to within one
41.7 ns clock, UART bytes and CAN frames when the executor next polls for them, and a decision
after a slow step comes later, as it does on the pod. The times are the simulation's: they follow
the firmware's logic and a cost table, not a measurement of a pod.

What it does not model, so check these on a pod:

* The cost of a command is a typical one, not yours: use a pod to see how long your DUT's
  I2C transfer really takes. `assert_timing()` raises `SequenceSimulationError` on a simulated
  result.
* Gate checks and refusals by a command's handler (a pin in use, CAN not started), and errors a
  command returns: every command succeeds.
* A `max_duration` on a pin assumes the pin was released before the run, as the plan does.
* `capture=` (the run has no capture data), `trigger_out`, `mark_steps`, the link timeout, aborts
  and retries: they are left out of the run. A program the executor's prepare step refuses on the
  simulated pod runs on the SDK's model (`r.simulator == "model"`), which keeps
  every step at its planned time.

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
| `capture_timeout` | a capture step with `require_trigger=True` saw no edge within its `timeout` | DUT | fail |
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

A `wait_timeout`, `start_timeout` or `deadline` fault always stops the body on the pod (`finally` still runs),
whatever the policy: `"warn"` or `"ignore"` only keep the test from failing. The verdict is then `inconclusive`, and
`r.verdict_reason` says which fault stopped the run, for example "the wait_for at line 12 timed out (wait_timeout:
warn) and stopped the body; the steps after it did not run".

Where it is set, most specific first:

1. the step: `bp.can.write(0x1, b"", faults={"bus": "ignore"})` inside a function
2. the function: `@on_pod(faults={"bus": "warn"})`, 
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
[Hard timing](sequences-how-it-works.md#hard-timing)) fails by default, whatever the tolerance; name `timing="warn"` or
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
    assert abs(r.steps[1].measured_offset) < 5 * us   # measured minus planned, seconds
    r.assert_timing(tol=5 * us)             # every measured step within 5 us of plan
    r.responds_within("READY", rising, within=500 * us, after=step(0))
    r.stays_in("ext", 3.2, 3.4, during=(0.2 * ms, 1 * ms), strictness=0.99)
```

### The option

`@on_pod(capture=True)` records every LA channel the program drives, plus the wiring's pins of the
buses it uses (the pod always records all 14 channels; the list says which ones the run is about).
`capture={...}` sets it yourself; the same goes for
`on_pod_source(...)`:

| Key | Value | Default |
|---|---|---|
| `la` | channels: numbers, `"LA5"` or wiring names | the channels the program drives |
| `adc` | `True` (as routed), a source (`"ext"`, `"cal1"`, `"cal2"`, `"current_in"`) or `{"source": "ext", "rate_hz": 400000}` | no ADC |
| `uart` | `True` for the wired RX line or `{"rx": "LA3", "baud": 115200}`. Accepts `parity` and `stop_bits` from the wiring or overrides. | off |
| `power` | `"5v"` or `"external"` for the DUT supply monitor. Requires firmware feature `sequence_power_capture` and a direct USB or LAN connection. | off |
| `pre` | how long before t0 the capture starts, seconds (`100 * us`) | 100 us |
| `post` | how long after the body's last step it goes on, seconds (`1 * ms`) | 1 ms |
| `rate` | the LA sample rate, hertz (24 MHz divided by a whole number, at most 12 MS/s) | the fastest rate whose memory holds the window |

The sample memory limits the window: 5.4 ms at 12 MS/s, 49 ms at 4 MS/s, 0.69 s at 3 MS/s and 21 s
at 100 kS/s (the ADC holds 5.2 s at 400 kS/s). A longer window is cut, not refused: the capture
holds the part from `pre` on and says `truncated`. The pod refuses a capture it cannot arm with
`BP0112` (`seq_capture_unavailable`, with a `reason`: `rate`, `memory`, `bandwidth`, `engine`,
`gateware` or `board`, and the fix); nothing ran. A body step that needs the capture engine
(`adc_read`, `adc_range`) cannot run in the body of a captured run.

### UART and supply current on the same timeline

To inspect a boot, connect the DUT TX to the pin named `uart_rx` in the wiring profile.
In this example the pod already supplies the target and the test fixture controls reset.
Start the boot during the observation window. Capturing a rail does not switch it on.

```python
from embeddedci.benchpod import on_pod, sleep, ms

@on_pod(capture={"uart": True, "power": "5v", "rate": 1_000_000, "pre": 20 * ms})
def observe(bp):
    sleep(500 * ms)
    bp.ping()

def test_boot(benchpod):
    cap = observe(benchpod).capture
    assert not cap.truncated and not cap.read_error
    assert cap.power and cap.power.samples and not cap.power.truncated
    t, amps, volts = cap.power_trace()
    for when, line in cap.uart_log():
        print(when, line)
```

Both methods return times in seconds from the start of the body. Negative values precede
t0. Each log entry starts at its first byte and retains the newline or trailing partial
line. `uart_frames()` gives individual bytes and framing errors in microseconds from t0.
The SDK decodes the FPGA waveform after the run, so `bp.uart.wait_for` can use the same
RX line. Its event time is when the pod saw a match. The capture records the bits on
the pin. UART requests default to eight times the baud rate, within the LA limits.
The pod rounds to a clock divider and truncates a long window instead of slowing the
sampling rate. Explicit rates must still give at least two samples per bit after rounding.
At 1 MS/s a 115200 baud line has about 8.7 samples per bit and fits about 2.1 seconds.
USB serial and continuous console sessions use separate APIs.

`cap.power` is a normal `PowerProfile` with its own relative timestamps. `power_trace()`
aligns them to t0 without applying the FPGA frequency correction. The pod targets 200 Hz
and keeps up to 2048 individual readings. Supply samples are taken only during executor
yields. Dense steps, short waits and safety handling can leave gaps. Compare adjacent
timestamps before attributing a current change to a log line. Each point timestamps the
shunt register read and carries the most recent voltage, typically refreshed every 10 ms.
The monitor averages over its conversion period. A short spike may be missed.

An empty, truncated or mismatched profile raises a capture fault (a warning by default).
A partial profile remains available. Finish reading any standalone power profile before
the run. The saved sequence includes the UART settings and power samples.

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
assert old.capture_checks[-1].reevaluated    # reevaluated=True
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

## Capture as a step

Needs pod firmware with the `sequence_capture_step` feature. `bp.capture(...)` in the body records like the run's
`capture=` option, but around its own step: the window counts from the step's planned time `T`, not from t0.

```python
@on_pod
def alarm_latency(bp):
    try:
        bp.gpio("CHG_EN").high()
        sleep(10 * ms)
        bp.capture(la=["READY", "LA6"], trigger=rising("READY"), pre=1 * ms, post=2 * ms, timeout=50 * ms)
        bp.gpio("CHG_EN").low()
        sleep(60 * ms)
    finally:
        bp.gpio("CHG_EN").low()

r = alarm_latency(benchpod)
print(r.capture.window_us, r.capture.trigger)    # [from, to] after t0; {"triggered": True, "t_us": ...}
```

| Argument | Value | Default |
|---|---|---|
| `la` | LA channels: numbers, `"LA5"` or wiring names | none |
| `adc` | `True` (as routed) or a source: `"ext"`, `"cal1"`, `"cal2"`, `"current_in"` | no ADC |
| `rate_hz`, `adc_rate_hz` | the LA and ADC rates (at most 12 MS/s and 400 kS/s) | the fastest LA rate that holds the window; ADC 400 kS/s |
| `pre`, `post` | seconds before and after: without a trigger the window is `[T - pre, T + post]`; with one, `post` after the edge and up to `pre` before it | 0, 1 ms |
| `trigger` | `rising(pin)`, `falling(pin)` or `edge(pin)` | none |
| `timeout` | with `trigger`: how long from `T` it waits for the edge (needed with `trigger`) | |
| `require_trigger` | `True`: no edge within `timeout` is a `capture_timeout` fault (DUT-owned, fails by default) | `False` |

`la` or `adc` must be given, and every value must be known before the run. The body's steps go on while it
records. One capture per program: the step or the option, not both. The pod refuses what it cannot arm with
`BP0112` and a `reason` (`one_capture`, `memory`, `pre_before_t0`, `anchor` for a wait or control flow before the
step or `start_on`, `latch_in_use`, `engine`, `schedule`, `args`); nothing ran. In the result `r.capture` has
`step` (the step's number), `window_us` (`[from, to]` microseconds after t0, which may start before it) and, with
a trigger, `trigger` (`kind`, `la`, `timeout_us`, `triggered`, `exact`, `t_us`, `sample`). A capture step does not
match the other steps to the capture (`measured` stays `None`).

## Fault sets

Needs pod firmware with the `sequence_faults` feature. A fault set groups faults that one statement switches on
and off together; the pod puts back what they changed. Declare the sets at the top of the function, after
`with setup():` and `with safe_state():`:

```python
@on_pod
def brownout_test(bp):
    with setup():
        bp.can.start(500_000)
    with fault_set("bad_link"):             # nothing runs here: the set is only declared
        bp.gpio("READY").low()
        bp.sensor.fault("env", "no_response")
        bp.can.fault(0x100, "skip")
    try:
        sleep(10 * ms)
        fault_on("bad_link")                # the actions, in order
        bp.wait_for(rising("NRST"), timeout=200 * ms)
        if fault_active("bad_link"):
            fault_off("bad_link")           # the restores, in reverse order
    finally:
        fault_off("bad_link")
```

A set holds at most 8 actions (`bp.gpio(pin)` writes, `bp.sensor.fault`, `bp.can.fault`), a program at most 4 sets
and 16 actions in all. Every set still on is switched off when the body ends, before `finally`. A set can switch
itself: `with fault_set("stuck_low", when=bp.adc_read("ext") > 1.5, until=bp.gpio("ACK").read() == 1,
duration=5 * ms, every=500 * us, confirm=2):`. `when` switches it on (once a run), `until` off, `duration` off
that long after each switch-on (up to an hour); the conditions are sampled like a `monitor`'s and count against
the same budget. With gateware 71 or later `when` and `until` may be an edge, `rising(pin)`, `falling(pin)` or
`edge(pin)`, which the FPGA replays within a few clocks (one such set per program; no step then runs hard, and
`bp.wait_for` on an edge and `start_on` are refused). A set that cannot run is refused with `BP0116`
(`seq_fault_set_unavailable`) and a `reason`: `too_many`, `action`, `restore`, `latch_in_use` or `gateware`.

`bp.can.fault(id, action, byte=0, xor=255, count=0, every=1, ext=False, mask=None)`,
`bp.can.fault_remove(id, action, ext=False)` and `bp.can.fault_clear()` also work outside a set
(see `BenchPod.can_fault`).

The result has `r.fault_sets`: per set `name`, `line`, `duration_us`, `switches` (the first 8: `on`, `source`
(`step`, `when`, `until`, `duration` or `end`), `t_us` after t0, `step`, `took_us`; an edge adds `edge`, `level`
and `deferred`), `switch_count` and `noop`.

## Stimulus on sensors and DAC outputs

Needs pod firmware with the `sequence_stimulus` (sensors) or `sequence_stimulus_dac` feature.
`stimulus(target, *segments, repeat=False, name=None)` plays values over time from the step's planned time. The
target is `"instance.param"` of a running sensor emulation, or a DAC output (`"3v3"`, `"5v"`, `"12v"`, `"cal1"`;
add `rate=` there):

```python
# on a sensor: start the emulation before the run (bp.sensors.start(...))
def heat(bp):
    try:
        stimulus("env.temperature_c", hold(25, 100 * ms), ramp(25, 85, 1.0), name="warm")
        bp.wait_for(rising("ESTOP"), timeout=2.0)
        stimulus("env.temperature_c", step(25))        # restarts the target: the ramp stops
    finally:
        stimulus_stop("env.temperature_c")

# on a DAC output: route it in setup()
@on_pod
def sweep(bp):
    with setup():
        bp.dac_output("cal1", 0)
    try:
        stimulus("cal1", ramp(0, 1.5, 10 * ms), hold(1.5, 2 * ms))
        sleep(5 * ms)
    finally:
        stimulus_stop("cal1")
```

Segments: `hold(value, duration)`, `step(value)`, `ramp(start, end, duration)`, `sine(offset, amplitude, period,
phase_deg, duration)`, `saw(low, high, period, duration)`, `pulse(low, high, period, duty, duration)`,
`noise(mean, sigma, duration, seed=1)`, `data(times, values, interpolate="linear")` and `seg_repeat(count,
*segments)`. At most 4 stimuli, 64 segments and 256 data points. `stimulus_done(target)` is a condition,
`stimulus_stop(target)` a statement (also in `finally`). A DAC output must be routed first (`bp.dac_output`
in `setup()`), only one DAC stimulus runs at a time, and nothing else may move the DAC while it can play
(`BP0114`). A refused stimulus is `BP0117` (`seq_stimulus_unavailable`) with a `reason`: `target`, `segments`,
`too_many`, `stim_loaded`, `resolution` or `engine_busy`.

On sensors a tick steps the stimuli (10 to 100 Hz, planned at up to 25 % of the executor). The result has
`r.sensor_tick` (`tick_hz`, `ticks`, `slipped`, `max_slip_us`, `max_us`, `planned_us`, `errors`) and
`r.stimuli`, one entry per `stimulus()`: `target`, `name`, `line`, `start_us`, `duration_us`, `ticks`,
`late_ticks`, `stopped` (`end`, `step`, `restart`, `run_end`, `dac_stop`), `last` and, for a DAC output,
`dac` (`rate_hz`, `samples`).

## Timeline mode

Needs pod firmware with the `sequence_timeline` feature. On any other pod, entering the block raises
`UnsupportedFeatureError` before anything is sent; `@on_pod` functions work there as before.

`tl.recording()` says whether the current thread is inside the block (calls from other threads are sent as usual).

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
    print(tl.result.verdict, tl.result.clock.drift_ppm)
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
* For dense USB network streams, try `with bp.timeline(lead=300 * ms, report="faults") as tl:`.
  A lead of at least 250 ms in this mode requests up to 256 slots on supported pods with enough
  free memory. At one command per millisecond, a full queue covers about 256 ms. Smaller queues
  and partially filled queues cover less. Longer lead also increases the wait at startup and after
  each sync point. Use `@on_pod` for timing that must be independent of host pauses.
* A command that reaches the pod after its time runs at once and is a `timing` fault with `late_arrival` (and
  `late_us` in `fault.raw`). With the default policy it is a warning at the line of the command;
  `faults={"timing": "fail"}`, or `tol=` on the `sleep` before it, makes it fail the test.
* Faults (a refused command, a step error, a late arrival, a bus fault) are raised at the next sync point (a read,
  `tl.sync()` or the end of the block), with the file and line of the command. A fault the policy fails also stops
  the timeline on the pod at once: the pod drops what is queued and runs `finally`.
* The pod's clock is modelled from clock reads: the smallest round trips, a decaying fit of offset and drift, and
  outlier rejection. Commands are stamped against the latest the pod's clock can be, so a stamp is never in the
  pod's past because the model was optimistic. `tl.result.clock` has the model's numbers (`min_rtt`,
  `drift_ppm`, `sigma`, `margin` ..., in seconds).
* A heartbeat thread sends batched commands when they are due and polls the pod when nothing was sent for a quarter
  of `link_timeout` (2 s by default, 10 s over the cloud). If this computer goes quiet for longer (a crash, a lost
  link), the pod stops the timeline: `safe_state`, then `finally`, then a `connection` fault.
* How dense a timeline can be depends on the connection. Over USB and the LAN, commands 2 ms apart run on time for
  as long as the test sends them. Over the cloud a push carries at most 8 commands and the pod answers one cloud
  command at a time, so a timeline runs about 40 commands a second (one push a round trip of about 0.2 s): use USB
  or the LAN for denser timelines.

Commands for when the timeline ends, or trips, are declared at the start of the block:

```python
with benchpod.timeline() as tl:
    with tl.safe_state():                   # on a lost link, the timeout or an abort, before finally
        benchpod.gpio("EN").low()
    with tl.cleanup():                     # always, at the end
        benchpod.target_power("5v", on=False)
    benchpod.gpio("EN").high()
    ...
```

### Monitors and tasks on a timeline

Needs pod firmware 4.1.0 or later; on any other pod,
entering the block raises `UnsupportedFeatureError` before anything is sent.

`alongside=` takes an `@on_pod` function that the pod runs next to the timeline. It holds only what runs beside the timed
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
    with benchpod.timeline(alongside=charger_guard) as tl:
        benchpod.gpio("CHG_EN").high()
        benchpod.sleep(500 * ms)
        assert benchpod.adc_read("ext").voltage < 4.2
        benchpod.gpio("CHG_EN").low()
    print(tl.result.monitors, tl.result.tasks)
```

* A monitor watches from the timeline's start to its end, with the rules in [Safety](#safety): at most 4, 40 % of the
  pod's time together, timed commands first (a sample due during a command's window runs right after it).
  `with monitor(...):` (a block) is refused in a guard.
* A task starts when the timeline opens and runs next to its commands. At most 3 tasks; when the timeline ends, the end
  waits for a task still running (the default, as in a sequence; a watchdog task that loops for seconds delays the end
  by that long). `cancel_at_end=True` cancels it instead. A command on a pin or bus a task uses is
  refused (`BP0114`, a `step_error` at the command's line); a command that collides with a task's step at run time is
  a `timing` fault.
* A monitor with `on_fail="safe_state"` (or `"abort"`) stops the timeline on the pod at once: the queued commands are
  dropped, the tasks are cancelled, then `safe_state` and `finally` run. The test gets the `monitor` fault at its next
  sync point, with the monitor's file and line, as the fault policy says. With `on_fail="fault"` the timeline stops
  only when the policy fails `monitor` faults (the default).
* `tl.safe_state()` and `tl.cleanup()` still work with a guard that has none of its own.
* The guard's own `faults=`, `timeout` and run options are not used: the timeline's options apply.
* `tl.result.monitors`, `tl.result.safe_state` and `tl.result.tasks` (`SequenceTask`, see [Tasks](#tasks)) come
  from the pod, with lines in the guard's file; the tasks' steps are in `tl.result.steps`.

What can be on a timeline: the commands a sequence has (the built-in table in [What goes in a sequence](sequences.md#what-goes-in-a-sequence)),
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
r.records_lost     # step records and faults the pod dropped because they were not polled in time (a timing fault says so)
r.lead             # seconds
r.clock            # the clock model: min_rtt, accept_rtt, sigma, drift_ppm, drift_unc_ppm, margin ... (seconds)
r.sites            # {command number: (file, line)}
```

A fault the policy fails raises `SequenceFaultError` (a DUT fault) or `SequenceBenchError` (a bench fault) out of the
block; a call that cannot be on a timeline, or a timeline the pod stopped for another reason, raises `TimelineError`.
