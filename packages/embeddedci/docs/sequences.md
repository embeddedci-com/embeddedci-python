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
Waiting for an edge on a pin is [`bp.wait_for`](sequences-how-to.md#waiting-for-an-edge). Branching on a read needs a pod with firmware 4.1.0 or later, see [Control flow](sequences-how-to.md#control-flow).

## Calling a function

`fn(benchpod, *args, **kwargs)` compiles the function on the pod, runs it, applies the fault policy and returns a `SequenceResult`.
Arguments after `benchpod` are numbers, strings, bytes or lists of those. Pin and supply names
(`"WAKE"`, `"uart_rx"`, `"supply"`) are resolved on the pod from the connection's wiring profile,
of which the SDK sends the roles (`uart_rx`, `supply`, ...) and the signals the sequence, its arguments and its options name (the pod refuses more than 511 bytes); a pin can also be a number (`bp.gpio(5)`) or `"LA5"`.

```python
@on_pod(faults={"bus": "warn"}, timeout=10, max_misses=None, require=None, trigger_out=None,
        mark_steps=None, allow_overlap=None, capture=None)
def f(bp): ...
```

* `faults`: the function's level of the fault policy (see below).
* `timeout`: the longest body time in seconds (default 60, at most 600).
* `max_misses`: up to this many `timing` faults (a bounded step that started late) are warnings and the next one fails the test; the same as `faults={"timing": timing(max_misses=N)}`.
* A run planned to take more than 2 s (5 s over the cloud) is started and polled, so Ctrl-C aborts it on the pod at once (`finally` runs). The SDK decides; there is no option for it.
* `require`, `trigger_out`, `mark_steps`, `allow_overlap`: the timing options, see
  [Timing levels](sequences-reference.md#timing-levels).
* `capture`: record the pins during the run and measure the steps, see [Measured runs](sequences-how-to.md#measured-runs).
* `safe_state_on`, `link_timeout`: see [Safety](sequences-how-to.md#safety).

The pod keeps one program for all clients. A pod with `prog_hash` (the `compile` reply names the program) is compiled
once per program on a connection, and every run names the program it expects: when another client loaded something else
meanwhile, the pod answers `BP0106` (`seq_no_program`) and the SDK compiles again and retries. A pod without `prog_hash`
is compiled before every run.

`fn.source` is the text sent to the pod. For text you build at run time, or read from a file, use
`on_pod_source(text, filename="seq.py")`; it returns the same kind of function. The decorator
needs the function's source file, so it works in test modules and scripts; where the source is not
available it raises `SequenceSourceError`, which says to use `on_pod_source`.

## What goes in a sequence

A sequence is a strict subset of Python: one function (and the functions it calls) whose body has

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
* calls of other functions of the file: `pulse(bp, "A")`, `v = settle(bp)` (pod firmware 4.1.0 or later): see
  [Calling functions](sequences-how-to.md#calling-functions)
* `print(...)` / `log(...)`: a line in the result with its time (pod firmware 4.1.0 or later): see
  [Printing](sequences-how-to.md#printing)
* control flow (pod firmware 4.1.0 or later): `if` / `elif` / `else`, `for i in range(...)`, `while` inside
  `with deadline(T):`, `break`, `continue`, variables and bit operators: see [Control flow](sequences-how-to.md#control-flow)
* safety (pod firmware 4.1.0 or later): `with safe_state():`, `monitor(...)` and `max_duration=` on output
  calls: see [Safety](sequences-how-to.md#safety)
* units: `s ms us ns V mV A mA uA Hz kHz MHz`, plain numbers in seconds, volts, amps and hertz

The names `sleep`, `at`, `check`, `fail`, `setup`, `deadline`, `safe_state`, `monitor` and the units live in `embeddedci.benchpod.pod`
and can be imported from `embeddedci.benchpod`. They exist so editors and linters are happy;
calling one outside a sequence raises an error that points to `@on_pod`. (`import *` does not
import them, so it does not shadow your own `s`, `V` or `check`.)

`import`, `class`, `lambda`, `time.sleep`, two statements on one line (`a(); b()`: "expected the end of the line, found `;`"), a `while` outside `with deadline(...)` and a name that is not a
parameter or assigned are compile errors. A few commands run at the `bounded` timing level (see
[Timing levels](sequences-reference.md#timing-levels)); every other command runs whole at its deadline. Before anything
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

## Where next

* [How-to guides](sequences-how-to.md): waiting for an edge, control flow, calling functions, printing, UART and CAN, safety, tasks, checking without a pod, the fault policy, measured runs, timeline mode.
* [Reference](sequences-reference.md): timing levels, run options, the result, limits.
* [How it works](sequences-how-it-works.md): hard timing.

Checking a sequence without a pod (`fn.compile()`, `fn.plan()`, `fn.simulate()`) needs the optional engine:
`pip install 'embeddedci[sequences]'`.
