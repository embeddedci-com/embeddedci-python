# Timed sequences: how it works

Why a step lands where it does. You do not need this to write a sequence; the [tutorial](sequences.md) and [how-to guides](sequences-how-to.md) cover that.

## Hard timing

With pod firmware 4.1.0 or later a bounded step whose write goes to the FPGA (`gpio`,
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
run hard. On a pod that cannot do hard timing every step stays bounded. `require="hard"` refuses a run with a step
that would not run hard, and names the step; `fn.plan()` and `fn.compile()` show the levels offline.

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
against the plan), `effect` (the plan plus `late_ns`), `fpga_ticks` (the effect on the FPGA counter, in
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
`faults={"timing": "warn"}`, or `timing(max_misses=N)` to let `N` through (see [Fault policy](sequences-how-to.md#fault-policy)).
