"""The pod clock model of timeline mode (``sequences/clocksync.py``) against simulated pods and links."""

from __future__ import annotations

import random

import pytest

from clock_sim import CLOUD, LAN, USB, Link, SimPod
from embeddedci.benchpod.sequences.clocksync import ClockSync


def _drive(link: Link, seed: int, *, seconds: float = 120.0, every: float = 0.5, drift_rate: float = 0.0,
           warmup: float = 5.0):
    """Run a model against a simulated pod; check the bound at random host times between samples.
    Returns (model, pod, coverage, widths_us, errors_us)."""
    pod = SimPod(link, seed=seed, drift_ppm=random.Random(seed).uniform(-60, 60), drift_rate_ppm_per_s=drift_rate)
    m = ClockSync()
    rng = random.Random(seed + 100)
    t = 0.0
    for _ in range(8):                       # the burst a timeline starts with
        recv, now = pod.read(t)
        m.add(t, recv, now)
        t = recv
    inside = total = 0
    widths, errs = [], []
    while t < seconds:
        t += every
        recv, now = pod.read(t)
        m.add(t, recv, now)
        t = recv
        for _ in range(5):
            h = t + rng.uniform(0, every)
            lo, hi = m.bounds(h)
            true = pod.pod_us(h)
            if t > warmup:
                total += 1
                inside += lo <= true <= hi
                widths.append(hi - lo)
                errs.append(m.predict(h) - true)
    return m, pod, inside / total, widths, errs


def _p99(xs):
    return sorted(xs)[int(0.99 * len(xs))]


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
@pytest.mark.parametrize("link,every,max_width_us", [(LAN, 0.5, 3000), (USB, 0.5, 5000), (CLOUD, 1.0, 350_000)],
                         ids=["lan", "usb", "cloud"])
def test_the_bound_holds_the_true_pod_time(link, every, max_width_us, seed):
    m, pod, coverage, widths, errs = _drive(link, seed, every=every)
    assert coverage == 1.0
    assert _p99(widths) < max_width_us
    # the point estimate is far better than the bound: the bound is half the round trip on top of the fit
    assert max(abs(e) for e in errs) < max_width_us / 4


@pytest.mark.parametrize("link", [LAN, USB], ids=["lan", "usb"])
def test_the_drift_converges_on_local_links(link):
    for seed in (1, 2, 3):
        m, pod, *_ = _drive(link, seed)
        assert abs(m.drift_ppm - pod.drift_ppm) < 2.0
        assert m.stats()["drift_unc_ppm"] <= 5.0


def test_a_slowly_changing_drift_is_followed():
    """A crystal warming up: the drift moves 0.1 ppm per second, 12 ppm over the run."""
    m, pod, coverage, widths, _ = _drive(LAN, 7, drift_rate=0.1, seconds=120)
    assert coverage == 1.0
    assert _p99(widths) < 3000


def test_slow_round_trips_stay_out_of_the_fit():
    pod = SimPod(LAN, seed=5)
    m = ClockSync()
    t = 0.0
    for _ in range(10):
        recv, now = pod.read(t)
        m.add(t, recv, now)
        t = recv + 0.1
    fitted = m.fitted
    # a 30 ms round trip whose pod time is taken right after sending: it would pull the fit by 15 ms
    assert m.add(t, t + 0.030, pod.pod_us(t)) is False
    assert m.fitted == fitted and m.rejected_rtt >= 1


def test_an_outlier_is_dropped_and_a_jump_restarts_the_model():
    pod = SimPod(LAN, seed=6, drift_ppm=0.0)
    m = ClockSync()
    t = 0.0
    for _ in range(20):
        recv, now = pod.read(t)
        m.add(t, recv, now)
        t = recv + 0.05
    # one read 50 ms off with a good round trip: dropped
    assert m.add(t, t + 0.0007, pod.pod_us(t + 0.00035) + 50_000) is False
    assert m.rejected_outliers == 1
    lo, hi = m.bounds(t)
    assert lo <= pod.pod_us(t) <= hi
    # the pod restarted: its clock is now near 0. Three reads in a row agree: the model starts again.
    restart = t
    for k in range(3):
        t += 0.05
        m.add(t, t + 0.0007, (t - restart) * 1e6 + 350)
    assert m.resets == 1
    t += 0.05
    lo, hi = m.bounds(t)
    assert lo <= (t - restart) * 1e6 <= hi + 1000


def test_the_slope_waits_for_a_span_of_samples():
    pod = SimPod(LAN, seed=8, drift_ppm=80.0)
    m = ClockSync()
    t = 0.0
    for _ in range(8):                        # a burst of back-to-back reads spans a few ms
        recv, now = pod.read(t)
        m.add(t, recv, now)
        t = recv
    assert m.ready and m.drift_ppm == 0.0
    # with the slope unknown, the bound widens with the distance from the samples at the prior's 100 ppm
    assert m.margin(t + 10.0) - m.margin(t) == pytest.approx(10.0 * 100.0, rel=0.01)
    lo, hi = m.bounds(t + 10.0)
    assert lo <= pod.pod_us(t + 10.0) <= hi


def test_host_when_passed_is_conservative():
    m, pod, *_ = _drive(LAN, 9, seconds=20)
    target = pod.pod_us(25.0)
    h = m.host_when_passed(target)
    assert pod.pod_us(h) >= target                 # by then the pod surely got there
    assert h - 25.0 < 0.003                        # and not much later than it really did
    assert m.pod_lo(h) == pytest.approx(target, abs=1.0)


def test_inputs_are_checked():
    m = ClockSync()
    with pytest.raises(RuntimeError):
        m.predict(0.0)
    with pytest.raises(ValueError):
        m.add(1.0, 0.5, 0)
    with pytest.raises(ValueError):
        ClockSync(decay=0)
    assert not m.ready and m.min_rtt is None
    m.add(0.0, 0.001, 5_000_000)
    assert m.predict(0.0005) == pytest.approx(5_000_000)
    s = m.stats(0.0005)
    assert s["samples"] == 1 and s["margin_us"] == pytest.approx(500.0)


def test_usb_clock_bursts_do_not_erase_the_drift_baseline():
    """Ten reads/s with asymmetric USB scheduling noise, plus bursts of timeline replies."""
    m = ClockSync()
    rng = random.Random(719)
    estimates = []
    for i in range(3120):
        for j in range(8 if i % 100 == 0 else 1):
            t = i / 10 + j * 0.002
            sample = t + 0.0008 + rng.uniform(-0.00017, 0.00017)
            m.add(t, t + 0.0016, 8e6 + sample * (1e6 - 37))
        if i >= 936 and i % 156 == 0:
            estimates.append(m.drift_ppm)
            lo, hi = m.bounds(t)
            assert lo <= 8e6 + t * (1e6 - 37) <= hi
    assert max(estimates) - min(estimates) <= 1.0
    assert abs(estimates[-1] + 37) < 0.5
