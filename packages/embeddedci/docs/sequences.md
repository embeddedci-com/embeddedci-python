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
    with setup():                           # untimed: open things before the clock starts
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

`setup()` is for slow configuration, `try` is the timed body, and `finally` always runs on the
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
Waiting for an event on the pod and branching on a read come in a later release.

## Calling a function

`fn(benchpod, *args, **kwargs)` compiles the function on the pod (once per connection; it is sent
again if the pod lost it), runs it, applies the fault policy and returns a `SequenceResult`.
Arguments after `benchpod` are numbers, strings, bytes or lists of those. Pin and supply names
(`"WAKE"`, `"uart_rx"`, `"supply"`) are resolved on the pod from the connection's wiring profile,
which the SDK sends with every run; a pin can also be a number (`bp.gpio(5)`) or `"LA5"`.

```python
@on_pod(faults={"bus": "warn"}, timeout=10, async_=None, require=None, trigger_out=None,
        mark_steps=None, allow_overlap=None)
def f(bp): ...
```

* `faults`: the function's level of the fault policy (see below).
* `timeout`: the longest body time in seconds (default 60, at most 600).
* `async_`: `True` starts the run and polls it, `False` waits for one reply, `None` (default)
  picks. A run planned to take more than 2 s (5 s over the cloud) is started and polled, so Ctrl-C
  aborts it on the pod at once (`finally` runs, and the SDK waits briefly for it). The plan comes
  from the offline engine when it is installed; without it the `timeout` decides, and a run with
  neither is one request. A short run is one request. An interrupt during a one-request run sends
  `abort`, but the pod handles it after that run ends. On the cloud a function without a `timeout`
  is polled.
* `require`, `trigger_out`, `mark_steps`, `allow_overlap`: the timing options, see
  [Timing levels](#timing-levels).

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
* `x = expr` with numbers and strings, `check(cond, "message")`, `fail("message")`, one `return`
* `with setup():` and `try` / `finally`
* units: `s ms us ns V mV A mA uA Hz kHz MHz`, plain numbers in seconds, volts, amps and hertz

The names `sleep`, `at`, `check`, `fail`, `setup` and the units live in `embeddedci.benchpod.pod`
and can be imported from `embeddedci.benchpod`. They exist so editors and linters are happy;
calling one outside a sequence raises an error that points to `@on_pod`. (`import *` does not
import them, so it does not shadow your own `s`, `V` or `check`.)

`if`, `for`, `while`, `import`, `class`, `lambda`, `time.sleep` and a name that is not a parameter
are compile errors. A few commands run at the `bounded` timing level (see
[Timing levels](#timing-levels)); every other command runs whole at its deadline. Before anything
moves the pod checks every step against the same gates a single command meets (tier, leases,
analog board, DAC limits). A step the program gets wrong (a bad argument, a name the wiring does
not have, a call that is only for `setup()` in the timed body) raises `SequenceCompileError` at
its line; a step a gate would refuse (the pod is leased, no analog board) is a `step_error` fault
with the gate's own code, and nothing ran.

A compile error points at your file and line, in the traceback and in the pytest report:

```
test_wake.py:12:5: time.sleep runs on the PC; use sleep(1 * ms) here
  fix: use sleep(...) from embeddedci.benchpod
```

## Timing levels

Every step of the timed body runs at one of two levels, and the result says which:

| Level | What happens at the step's deadline | The step starts within |
|---|---|---|
| `bounded` | only an FPGA write the pod built before the run, with interrupts masked | 2 us of its planned time |
| `best_effort` | the step's whole command, as a single command would run | the command's own time (tens of us to ms) |

A step is `bounded` when its command is split into a prepared write (below) and the pod knows the
state of the pin before the run. `setup()` and `finally` steps are always best effort. A pin that an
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
| `require` | `"bounded"` | refuse the run with `SequenceLevelError` (`BP0111`) at the first body step that would run best effort; nothing ran. `"hard"` comes with hardware-timed steps and is refused the same way (`required` is `"hard"`) until then. |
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
pod refuses it in `setup()` and `finally`. In a `with benchpod.sequence()` block call
`benchpod.trigger_out(...)`; outside a sequence it raises `SequenceRecordError` (use
`benchpod.gpio(pin).pulse(width)` for a single pulse).

### What the result says

```python
step = r.steps[0]
step.level, step.resource               # "bounded", "fpga"
step.effect                             # seconds from t0 until the change reached the pin
step.masked, step.late_ns               # how long interrupts were off; how late the write started
step.conflict_with, step.trigger        # an allow_overlap pair; a trigger_out step
step.chained                            # moved after the previous step (no sleep or at before it)
t = r.timing                            # bounded_steps, max_late, max_late_step, max_masked, max_post
p = r.trigger_out                       # the trigger_out option's pulse: la, issued, effect, late_ns, with_step
```

`print(r.timeline())` has a `level` column. A bounded step that starts more than 2 us after its
planned time adds a fault of category `timing`. Its default action is `warn`: the step ran, and
`status` and the verdict do not change. Set `faults={"timing": "fail"}` to fail the test on it.

## Checking without a pod

```python
info = pin_pulse.check()                    # compile only: raises SequenceCompileError at the bad line
info.params, info.steps, info.prog_bytes    # a SequenceInfo
tl = pin_pulse.timeline(width=2 * ms)       # planned steps and times
print(tl)
```

`check()` and `timeline()` run the pod's compiler as WebAssembly in your process (the SDK carries
the file, `sequences/sensor_def.wasm`; `sensor_def.wasm.json` beside it records the firmware commit
it was built from). They need the optional engine: `pip install 'embeddedci[offline]'`. Without it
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

## The result

```python
r = pin_pulse(benchpod)
r.value, r.status           # what the function returned; done, failed or aborted
r.verdict                   # passed, failed, error or inconclusive
r.steps                     # SequenceStep: planned, issued, end, late (seconds), line, cmd, section, data,
                            # level, resource, effect, masked, late_ns, conflict_with, trigger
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
`timeout`, `async_` and the timing options `require`, `trigger_out`, `mark_steps`, `allow_overlap`)
and returns a `SequenceRecorder`; its `recording()` says whether the current thread is inside the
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
| `connection` | the link dropped mid-run (`finally` ran on the pod) | bench | fail |
| `start_timeout` | a start trigger never came | bench | fail |
| `timing` | a bounded step started more than 2 us after its planned time | bench | warn |
| `unsplit` | a step ran its whole command at its deadline | bench | ignore |
| `expect` | a `check` or `fail` in the sequence | DUT | fail |
| `bus` | I2C NACK, CAN error frames, UART framing error | DUT | fail |
| `power` | eFuse trip, overcurrent, rail out of range | DUT | fail |
| `wait_timeout` | a wait ended without its event | DUT | fail |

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

`capture` faults come in a later release; setting that now is an error rather than a silent no-op.
A `timing` fault is a warning by default (the step ran); `bench="fail"` or `timing="fail"` makes it
fail the test.

## Limits in this release

* At most 16 KB of source and 512 steps; the body may run up to 60 s (`timeout` up to 600 s).
* Only the commands in [Timing levels](#timing-levels) run bounded. Every other command runs whole
  at its step's deadline, so its effect lands a few microseconds to a few hundred microseconds
  after its planned time, depending on the command. Read `late` and `level` in the result.
* While a sequence runs, the pod answers other commands with `busy`; `status` still answers.
* Straight-line bodies only: no `if`, loops or waits yet.
