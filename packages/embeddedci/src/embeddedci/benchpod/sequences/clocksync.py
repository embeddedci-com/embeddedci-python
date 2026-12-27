"""A model of the pod's clock as seen from this computer, for timeline mode.

Timeline mode (:meth:`BenchPod.timeline`) stamps each command with a time on the pod's clock, so the
SDK must know what time it is on the pod. It reads the pod's clock now and then (each reply that
carries ``now_us`` is a sample) and keeps a model, in the way Klipper's ``clocksync.py`` does:

* **Minimum round trip filter.** A sample is a host send time, a host receive time and the pod's
  clock read somewhere in between. Only samples whose round trip is close to the smallest one seen
  recently go into the fit: a slow round trip says little about when the pod read its clock. The
  smallest round trip ages (it may grow again when the route changes), so the filter follows the
  network instead of holding on to one lucky sample.
* **Decaying linear regression** of pod time against host time (the midpoint of each sample): the
  offset and the drift (the pod's crystal against the host's, in ppm). New samples weigh more than
  old ones, so a slow change of the drift is followed.
* **Outlier rejection.** A good sample far off the prediction is dropped; several in a row mean the
  pod's clock jumped (a restart), and the model starts again from them.
* **A conservative bound.** :meth:`ClockSync.bounds` gives the earliest and latest the pod's clock
  can be at a host time: half the accepted round trip (where in the round trip the pod read its
  clock is unknown), three standard deviations of the fit, and the drift's uncertainty times the
  distance from the fit's center. Commands are stamped against the upper bound, so a stamp never
  lands in the pod's past because the model was optimistic.

Host times are seconds (``time.monotonic()``), pod times microseconds (the pod's ``now_us``). The
model never reads a clock itself: the caller passes every time in, which keeps it testable against
simulated pods.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

__all__ = ["ClockSync", "ClockSample"]

#: Maximum steady-state weight per accepted sample. Also limit aging by
#: elapsed time so high-rate pushes cannot discard minutes of clock history.
DECAY = 1.0 / 60.0
FIT_SECONDS = 90.0
#: How much the smallest round trip may grow per second of its age, at least, in seconds, and as a
#: fraction of itself: a route that got slower is accepted again after a while.
RTT_AGE_MIN_S = 50e-6
RTT_AGE_FRAC = 0.01
#: A sample enters the fit when its round trip is at most the (aged) smallest one plus this much:
#: the larger of the fraction and the floor.
RTT_SLACK_FRAC = 0.25
RTT_SLACK_MIN_S = 100e-6
#: The fit's slope is used once its samples span this many seconds (one standard deviation of
#: their times); before that the drift is taken as 0 and covered by :data:`DRIFT_PRIOR_PPM`.
SLOPE_SPAN_S = 1.0
#: The drift a crystal pair can have before the fit knows better (both sides +/-50 ppm), ppm.
DRIFT_PRIOR_PPM = 100.0
#: The least drift uncertainty the bound keeps once the slope is fitted, ppm.
DRIFT_FLOOR_PPM = 2.0
#: A fitted slope further than this from 1 is clamped (no crystal is that far off), ppm.
DRIFT_CLAMP_PPM = 500.0
#: Outliers: a good sample is dropped when it is off the prediction by more than this many standard
#: deviations and by more than :data:`OUTLIER_MIN_S` on top of its own uncertainty ...
OUTLIER_SIGMAS = 5.0
OUTLIER_MIN_S = 500e-6
#: ... and this many dropped in a row restart the model (the pod's clock jumped).
OUTLIER_RESET = 3
#: Samples in the fit before :attr:`ClockSync.ready` is true.
READY_SAMPLES = 3


@dataclass(frozen=True)
class ClockSample:
    """One clock read: sent and received on the host (seconds), and the pod's clock (us)."""

    sent: float
    recv: float
    pod_us: float

    @property
    def rtt(self) -> float:
        return self.recv - self.sent

    @property
    def mid(self) -> float:
        return 0.5 * (self.sent + self.recv)


@dataclasses.dataclass
class ClockModel:
    """What the clock model held at the end of a timeline (``result.clock``). Times are seconds. ``samples`` clock
    reads were taken, ``fitted`` of them went into the fit; ``min_rtt`` and ``accept_rtt`` are the smallest and the
    accepted round trip, ``sigma`` the fit's spread, ``drift_ppm`` the pod's crystal against this computer's (and
    ``drift_unc_ppm`` how sure that is), ``margin`` the safety margin of the stamps at the end."""

    samples: int = 0
    fitted: int = 0
    rejected_rtt: int = 0
    rejected_outliers: int = 0
    resets: int = 0
    min_rtt: Optional[float] = None
    accept_rtt: Optional[float] = None
    sigma: Optional[float] = None
    drift_ppm: Optional[float] = None
    drift_unc_ppm: Optional[float] = None
    margin: Optional[float] = None

    @classmethod
    def from_stats(cls, st: Mapping[str, float]) -> "ClockModel":
        def sec(key: str, scale: float) -> Optional[float]:
            return float(st[key]) * scale if key in st else None

        return cls(samples=int(st.get("samples", 0)), fitted=int(st.get("fitted", 0)),
                   rejected_rtt=int(st.get("rejected_rtt", 0)), rejected_outliers=int(st.get("rejected_outliers", 0)),
                   resets=int(st.get("resets", 0)), min_rtt=sec("min_rtt_ms", 1e-3),
                   accept_rtt=sec("accept_rtt_ms", 1e-3), sigma=sec("sigma_us", 1e-6),
                   drift_ppm=sec("drift_ppm", 1.0), drift_unc_ppm=sec("drift_unc_ppm", 1.0),
                   margin=sec("margin_us", 1e-6))


class ClockSync:
    """The pod's clock as a function of host time. Feed it samples with :meth:`add`; ask it with
    :meth:`predict`, :meth:`bounds`, :meth:`pod_hi`, :meth:`pod_lo` and :meth:`host_when_passed`."""

    def __init__(self, *, decay: float = DECAY) -> None:
        if not 0 < decay <= 1:
            raise ValueError(f"decay is in (0, 1], got {decay!r}")
        self.decay = decay
        self._reset()
        #: Counts over the model's life (``reset`` keeps them).
        self.samples = 0
        self.rejected_rtt = 0
        self.rejected_outliers = 0
        self.resets = 0

    def _reset(self) -> None:
        self._n = 0
        self._fit_at = 0.0
        self._time_avg = 0.0
        self._pod_avg = 0.0            # seconds
        self._time_var = 0.0
        self._cov = 0.0
        self._pred_var = 0.0
        self._min_rtt: Optional[float] = None
        self._min_rtt_time = 0.0
        self._accept_rtt = 0.0          # the largest round trip that entered the fit lately
        self._outliers_in_row = 0
        self._last: Optional[ClockSample] = None

    # -- feeding ----------------------------------------------------------------------------

    def _aged_min_rtt(self, at: float) -> float:
        assert self._min_rtt is not None
        rate = max(RTT_AGE_MIN_S, RTT_AGE_FRAC * self._min_rtt)
        return self._min_rtt + rate * max(0.0, at - self._min_rtt_time)

    def rtt_limit(self, at: float) -> float:
        """The largest round trip a sample at host time ``at`` may have to enter the fit (seconds)."""
        if self._min_rtt is None:
            return math.inf
        aged = self._aged_min_rtt(at)
        return aged + max(RTT_SLACK_FRAC * aged, RTT_SLACK_MIN_S)

    def add(self, sent: float, recv: float, pod_us: float) -> bool:
        """Add a clock read: the request left at host time ``sent``, the reply came at ``recv``, and the
        pod's clock said ``pod_us``. Returns True when it entered the fit (False: its round trip was too
        slow, or it was an outlier)."""
        if recv < sent:
            raise ValueError(f"a reply cannot come before its request (sent {sent}, received {recv})")
        s = ClockSample(float(sent), float(recv), float(pod_us))
        self.samples += 1
        self._last = s
        if self._min_rtt is None or s.rtt < self._aged_min_rtt(s.sent):
            self._min_rtt, self._min_rtt_time = s.rtt, s.sent
        if s.rtt > self.rtt_limit(s.sent):
            self.rejected_rtt += 1
            return False
        if self._n >= READY_SAMPLES:
            err = s.pod_us / 1e6 - self._predict_s(s.mid)
            sigma = math.sqrt(self._pred_var)
            allowed = max(OUTLIER_SIGMAS * sigma, OUTLIER_MIN_S) + s.rtt / 2 + self._drift_unc() * abs(s.mid - self._time_avg)
            if abs(err) > allowed:
                self._outliers_in_row += 1
                if self._outliers_in_row < OUTLIER_RESET:
                    self.rejected_outliers += 1
                    return False
                self.resets += 1                # the pod's clock jumped: start again from this sample
                counts = (self.samples, self.rejected_rtt, self.rejected_outliers, self.resets)
                self._reset()
                self.samples, self.rejected_rtt, self.rejected_outliers, self.resets = counts
                self._min_rtt, self._min_rtt_time = s.rtt, s.sent
                self._last = s
            else:
                self._outliers_in_row = 0
        self._fit(s)
        return True

    def _fit(self, s: ClockSample) -> None:
        self._n += 1
        # Track link jitter promptly, but estimate frequency over a long
        # enough span to separate crystal drift from USB frame jitter.
        link_weight = max(self.decay, 1.0 / self._n)
        elapsed = max(0.0, s.mid - self._fit_at)
        self._fit_at = s.mid
        d = max(1.0 / self._n, min(self.decay, elapsed / FIT_SECONDS))
        p = s.pod_us / 1e6
        if self._n > 1:
            res = p - self._predict_s(s.mid)
            self._pred_var = (1 - link_weight) * (self._pred_var + link_weight * res * res)
        dt = s.mid - self._time_avg if self._n > 1 else 0.0
        dp = p - self._pod_avg if self._n > 1 else 0.0
        if self._n == 1:
            self._time_avg, self._pod_avg = s.mid, p
        else:
            self._time_avg += d * dt
            self._pod_avg += d * dp
            self._time_var = (1 - d) * (self._time_var + d * dt * dt)
            self._cov = (1 - d) * (self._cov + d * dt * dp)
        # The round trip the fit accepts now, decayed like the rest: half of it is the bound's base.
        self._accept_rtt = s.rtt if self._n == 1 else max(s.rtt, (1 - link_weight) * self._accept_rtt + link_weight * s.rtt)

    # -- the model --------------------------------------------------------------------------

    @property
    def ready(self) -> bool:
        """True once the fit holds enough samples to stamp commands with."""
        return self._n >= READY_SAMPLES

    @property
    def fitted(self) -> int:
        """Samples in the current fit (since the last reset)."""
        return self._n

    def _slope_fitted(self) -> bool:
        return self._n >= READY_SAMPLES and math.sqrt(self._time_var) >= SLOPE_SPAN_S

    @property
    def freq(self) -> float:
        """Pod seconds per host second (1 + drift)."""
        if not self._slope_fitted() or self._time_var <= 0:
            return 1.0
        f = self._cov / self._time_var
        lim = DRIFT_CLAMP_PPM * 1e-6
        return min(max(f, 1.0 - lim), 1.0 + lim)

    @property
    def drift_ppm(self) -> float:
        """The pod's clock against the host's: positive when the pod's runs fast, ppm (0 until fitted)."""
        return (self.freq - 1.0) * 1e6

    def _drift_unc(self) -> float:
        """The drift's uncertainty, as a fraction (not ppm)."""
        if not self._slope_fitted():
            return DRIFT_PRIOR_PPM * 1e-6
        n_eff = min(self._n, 1.0 / self.decay)
        se = math.sqrt(self._pred_var / max(n_eff * self._time_var, 1e-12))
        return max(3.0 * se, DRIFT_FLOOR_PPM * 1e-6)

    def _predict_s(self, host: float) -> float:
        return self._pod_avg + self.freq * (host - self._time_avg)

    def predict(self, host: float) -> float:
        """The pod's clock at host time ``host``, us (the best guess)."""
        if self._n == 0:
            raise RuntimeError("the clock model has no samples yet")
        return self._predict_s(host) * 1e6

    def margin(self, host: float) -> float:
        """How far the pod's clock can be from :meth:`predict` at host time ``host``, us."""
        if self._n == 0:
            raise RuntimeError("the clock model has no samples yet")
        m = (self._accept_rtt / 2 + 3.0 * math.sqrt(self._pred_var)
             + self._drift_unc() * abs(host - self._time_avg))
        return m * 1e6

    def bounds(self, host: float) -> Tuple[float, float]:
        """The earliest and latest the pod's clock can be at host time ``host``, us."""
        p, m = self.predict(host), self.margin(host)
        return p - m, p + m

    def pod_hi(self, host: float) -> float:
        """The latest the pod's clock can be at host time ``host``, us: stamp commands against this."""
        return self.bounds(host)[1]

    def pod_lo(self, host: float) -> float:
        """The earliest the pod's clock can be at host time ``host``, us."""
        return self.bounds(host)[0]

    def host_when_passed(self, pod_us: float) -> float:
        """The host time by which the pod's clock has surely passed ``pod_us`` (its lower bound reaches it)."""
        if self._n == 0:
            raise RuntimeError("the clock model has no samples yet")
        f = self.freq
        # Solve pod_lo(h) = pod_us; the margin grows with |h - time_avg|, so iterate (it converges in a few steps).
        h = self._time_avg + (pod_us / 1e6 - self._pod_avg) / f
        for _ in range(8):
            nh = h + (pod_us - self.pod_lo(h)) / 1e6 / f
            if abs(nh - h) < 1e-7:
                return nh
            h = nh
        return h

    @property
    def min_rtt(self) -> Optional[float]:
        """The smallest round trip seen lately, seconds (None before the first sample)."""
        return self._min_rtt

    def stats(self, host: Optional[float] = None) -> Dict[str, float]:
        """What the model holds now, for reports: ``min_rtt_ms``, ``accept_rtt_ms``, ``sigma_us``,
        ``drift_ppm``, ``drift_unc_ppm``, ``fitted``, ``samples``, the rejection counts and, with a host
        time, ``margin_us`` there."""
        out: Dict[str, float] = {
            "samples": float(self.samples), "fitted": float(self._n),
            "rejected_rtt": float(self.rejected_rtt), "rejected_outliers": float(self.rejected_outliers),
            "resets": float(self.resets),
        }
        if self._n:
            out.update(min_rtt_ms=(self._min_rtt or 0.0) * 1e3, accept_rtt_ms=self._accept_rtt * 1e3,
                       sigma_us=math.sqrt(self._pred_var) * 1e6, drift_ppm=self.drift_ppm,
                       drift_unc_ppm=self._drift_unc() * 1e6)
            if host is not None:
                out["margin_us"] = self.margin(host)
        return out
