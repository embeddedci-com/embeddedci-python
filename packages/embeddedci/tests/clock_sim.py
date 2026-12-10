"""Simulated pod clocks and links for the clock sync tests: a pod whose crystal is off by some ppm, and
round trips with the delay patterns of the LAN, USB networking and the cloud relay (a base delay each
way, a jitter tail, occasional long stalls in one direction, and the pod's own time to answer)."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Callable, Tuple


@dataclass
class Link:
    name: str
    up_base: float          # one way, host to pod, seconds
    down_base: float        # one way, pod to host
    jitter: float           # mean of the exponential tail added to each direction
    spike_p: float          # chance of a stall in one direction
    spike: Tuple[float, float]
    service: Tuple[float, float]   # the pod's time from receiving the request to reading its clock, and after

    def delays(self, rng: random.Random) -> Tuple[float, float, float, float]:
        """(up, before_read, after_read, down) for one round trip."""
        up = self.up_base + rng.expovariate(1 / self.jitter)
        down = self.down_base + rng.expovariate(1 / self.jitter)
        if rng.random() < self.spike_p:
            if rng.random() < 0.5:
                up += rng.uniform(*self.spike)
            else:
                down += rng.uniform(*self.spike)
        before = rng.uniform(*self.service)
        after = rng.uniform(*self.service)
        return up, before, after, down


#: The pod on the bench LAN (Ethernet or the Wi-Fi bridge): sub-ms, with Wi-Fi and worker-loop stalls.
LAN = Link("lan", 0.25e-3, 0.30e-3, 0.15e-3, 0.03, (2e-3, 40e-3), (20e-6, 400e-6))
#: USB networking: a little slower, with USB frame and host scheduling jitter.
USB = Link("usb", 0.6e-3, 0.7e-3, 0.3e-3, 0.02, (2e-3, 15e-3), (20e-6, 400e-6))
#: The cloud relay: about 150 ms round trips, uneven directions, a long tail and stalls.
CLOUD = Link("cloud", 65e-3, 85e-3, 12e-3, 0.04, (50e-3, 600e-3), (20e-6, 3e-3))


class SimPod:
    """A pod clock: ``pod_us(host)`` with an offset (s) and a drift (ppm), read over ``link``."""

    def __init__(self, link: Link, *, offset: float = 1234.5678, drift_ppm: float = 37.0, seed: int = 1,
                 drift_rate_ppm_per_s: float = 0.0) -> None:
        self.link = link
        self.offset = offset
        self.drift_ppm = drift_ppm
        self.drift_rate = drift_rate_ppm_per_s
        self.rng = random.Random(seed)

    def pod_us(self, host: float) -> float:
        ppm = self.drift_ppm + 0.5 * self.drift_rate * host
        return (self.offset + host * (1 + ppm * 1e-6)) * 1e6

    def read(self, sent: float) -> Tuple[float, float]:
        """A clock read sent at host time ``sent``: (receive time, the pod's ``now_us``, whole us)."""
        up, before, after, down = self.link.delays(self.rng)
        at = sent + up + before
        return at + after + down, float(int(self.pod_us(at)))


def run(model_add: Callable[[float, float, float], bool], pod: SimPod, *, seconds: float, every: float,
        start: float = 0.0, burst: int = 8) -> float:
    """Feed ``model_add`` a burst of back-to-back reads, then one read every ``every`` seconds until
    ``start + seconds``. Returns the host time of the last reply."""
    t = start
    for _ in range(burst):
        recv, now = pod.read(t)
        model_add(t, recv, now)
        t = recv
    while t < start + seconds:
        t += every
        recv, now = pod.read(t)
        model_add(t, recv, now)
        t = recv
    return t
