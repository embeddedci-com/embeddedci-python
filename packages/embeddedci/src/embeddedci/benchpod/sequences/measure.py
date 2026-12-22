"""Measured runs: the capture option, the capture a run took, and the matching of captured edges
and frames to the steps that caused them.

A run with ``capture=`` records the LA (and optionally the ADC) on the pod's own clock while the
body runs. The pod says where t0 falls in the samples; this module reads the samples back,
sets ``measured``, ``measured_width``, ``measured_end``, ``measured_ok`` and ``error`` on each step
it can see, and gives the traces (with ``t0``) to user code and to the checks.

Time conventions: every time is seconds since t0. An edge between sample ``i - 1`` and sample ``i``
is placed at sample ``i - 0.5``, so the edge time is not biased by half a sample.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ..results import Capture, LaCapture
from ..power import PowerProfile
from ..decode import UartFrame, decode_uart

__all__ = ["CaptureSpec", "SequenceCapture", "parse_capture", "measure_steps"]

#: ADC sources a capture can watch.
ADC_SOURCES = ("ext", "cal1", "cal2", "current_in")
#: Capture errors that leave no samples on the pod (nothing to read).
NOTHING_KEPT = frozenset({"overflow", "not_written", "arm", "start", "skipped"})
#: How far from a step's effect an edge is searched, seconds.
BOUNDED_WINDOW = 25e-6
#: How far the capture's clock may differ from the sequence clock when the pod sent no ``ppm`` (the pod
#: measures it only when the run took sync edges: hard steps, a wait or ``start_on``), in parts per million.
#: Crystals of this class are good to tens of ppm; the bound is generous.
UNKNOWN_PPM = 100.0
BEST_EFFORT_BEFORE = 50e-6
BEST_EFFORT_AFTER = 2e-3
#: A level change smaller than this (volts) is not a step the ADC can time.
MIN_ADC_STEP_V = 0.02


def clock_uncertainty(cap: Any, t: Optional[float]) -> float:
    """How far (seconds) a time ``t`` since t0 can be off in the capture because the clock ratio is unknown:
    0 when the pod reported ``ppm``, else :data:`UNKNOWN_PPM` of ``t``."""
    if cap is None or cap.ppm is not None:
        return 0.0
    return UNKNOWN_PPM * 1e-6 * abs(float(t or 0.0))


# -- the option ---------------------------------------------------------------------------------

@dataclass
class CaptureSpec:
    """What the run captures. ``la`` is the list of LA channels the run is about (numbers, ``"LA5"``
    or wiring names; None with ``capture=True``: the SDK picks the channels the program drives);
    ``adc`` is None, True, a source name or ``{"source": "ext", "rate_hz": 400000}``. The pod always
    records all 14 channels."""

    la: Optional[List[Union[int, str]]] = None
    adc: Any = None
    pre: Optional[float] = None
    post: Optional[float] = None
    rate_hz: Optional[float] = None
    uart: Union[bool, Mapping[str, Any]] = False
    power: Optional[str] = None

    def __post_init__(self) -> None:
        if self.power not in (None, "5v", "external"):
            raise ValueError("capture power needs a metered supply ('5v' or 'external')")
        if not isinstance(self.uart, bool) and (not isinstance(self.uart, Mapping) or
                                               set(self.uart) - {"rx", "baud", "parity", "stop_bits"}):
            raise ValueError("capture uart expects True or a mapping of rx, baud, parity and stop_bits")

    def uart_settings(self, names: Mapping[str, str], wiring: Any) -> Optional[Dict[str, Any]]:
        if self.uart is False:
            return None
        opts = {} if self.uart is True else self.uart
        rx = _la_of(opts.get("rx", "uart_rx"), names)
        if rx is None:
            raise ValueError("capture uart needs uart_rx in the wiring or an rx pin (LA1..LA14)")
        baud = opts.get("baud", int(names.get("uart_baud", "115200")))
        parity = opts.get("parity", getattr(wiring, "uart_parity", "none"))
        stop = opts.get("stop_bits", getattr(wiring, "uart_stop_bits", 1))
        if not isinstance(baud, int) or isinstance(baud, bool) or baud <= 0:
            raise ValueError("capture uart needs a positive integer baud")
        # Match the firmware's nearest integer divider of the 24 MHz FPGA clock.
        # A requested rate just above 2x baud can round below the decoder's floor.
        rate = self.uart_rate(baud)
        if rate <= 0 or 2 * baud * max(2, int(24_000_000 / rate + 0.5)) > 24_000_000:
            raise ValueError("capture uart needs at least two samples per bit after LA clock rounding")
        if parity not in ("none", "even", "odd") or isinstance(stop, bool) or stop not in (1, 2):
            raise ValueError("capture uart expects none/even/odd parity and 1 or 2 stop bits")
        return {"rx": rx, "baud": baud, "parity": parity, "stop_bits": stop}

    def uart_rate(self, baud: int) -> int:
        """Pin the rate for UART. The generic auto planner can slow down to fit a long window."""
        return int(self.rate_hz) if self.rate_hz is not None else min(12_000_000, max(367, 8 * baud))

    def to_option(self, la_default: Sequence[int]) -> Dict[str, Any]:
        """The pod's ``capture`` object."""
        out: Dict[str, Any] = {}
        la = self.la if self.la is not None else list(la_default)
        if la:
            out["la"] = [f"LA{x}" if isinstance(x, int) and not isinstance(x, bool) else x for x in la]
        if self.adc not in (None, False):
            out["adc"] = self.adc
        if not out:                                   # the pod wants la or adc
            out["la"] = [f"LA{n}" for n in range(1, 15)]
        if self.rate_hz is not None:
            out["rate_hz"] = int(self.rate_hz)
        if self.pre is not None:
            out["pre_us"] = int(round(self.pre * 1e6))
        if self.post is not None:
            out["post_us"] = int(round(self.post * 1e6))
        if self.power:
            out["power"] = self.power
        return out


def parse_capture(value: Any) -> Optional[CaptureSpec]:
    """``capture=True``, a dict or a :class:`CaptureSpec` into a spec (None for None or False)."""
    if value is None or value is False:
        return None
    if isinstance(value, CaptureSpec):
        return value
    if value is True:
        return CaptureSpec()
    if not isinstance(value, Mapping):
        raise ValueError(f"capture is True or a dict like {{'la': [...], 'adc': 'ext', 'pre': 100 * us, "
                         f"'post': 1 * ms}}, got {value!r}")
    known = {"power", "uart", "la", "adc", "pre", "post", "rate", "rate_hz", "pre_us", "post_us"}
    bad = sorted(set(value) - known)
    if bad:
        raise ValueError(f"unknown capture option {bad[0]!r}: use la, adc, pre, post, rate, uart, power")
    pre = value.get("pre", None if "pre_us" not in value else value["pre_us"] / 1e6)
    post = value.get("post", None if "post_us" not in value else value["post_us"] / 1e6)
    rate = value.get("rate", value.get("rate_hz"))
    for name, v in (("pre", pre), ("post", post)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
            raise ValueError(f"capture {name} is a time in seconds (100 * us), got {v!r}")
    la = value.get("la")
    if la is not None:
        if isinstance(la, (int, str)):
            la = [la]
        la = list(la)
    adc = value.get("adc")
    if isinstance(adc, str) and adc != "ext" and adc not in ADC_SOURCES:
        raise ValueError(f"capture adc source {adc!r}: use one of {', '.join(ADC_SOURCES)}")
    if la is None and adc in (None, False):
        la = None                                     # the same as capture=True
    return CaptureSpec(la=la, adc=adc, pre=pre, post=post, rate_hz=rate,
                       uart=value.get("uart", False), power=value.get("power"))


# -- the capture ---------------------------------------------------------------------------------

def _f(v: Any) -> Optional[float]:
    return None if v is None or isinstance(v, bool) else float(v)


def _opt_int(v: Any) -> Optional[int]:
    return None if v is None or isinstance(v, bool) else int(v)


def _window(v: Any) -> Optional[List[float]]:
    if isinstance(v, (list, tuple)) and len(v) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
        return [float(v[0]), float(v[1])]
    return None


@dataclass
class SequenceCapture:
    """What a run's capture holds: the pod's report (``la_rate_hz``, ``la_t0_sample``, ``error``, ...)
    and the traces. ``la`` and ``adc`` are the existing :class:`~embeddedci.benchpod.LaCapture` and
    :class:`~embeddedci.benchpod.Capture` with ``t0`` set, so ``decode``, ``edge_times`` and the
    analyses work on them; their times count from the first sample. The methods here count from t0."""

    la_rate_hz: Optional[float] = None
    la_samples: int = 0
    la_t0_sample: Optional[float] = None
    adc_rate_hz: Optional[float] = None
    adc_samples: int = 0
    adc_t0_sample: Optional[float] = None
    adc_source: str = ""
    adc_range: str = ""
    pre_us: Optional[float] = None
    post_us: Optional[float] = None
    start_us: Optional[float] = None
    stop_us: Optional[float] = None
    t0_uncertainty_ns: Optional[float] = None
    truncated: bool = False
    #: None, or ``{"reason": ..., "message": ...}`` (the pod's capture error).
    error: Optional[Dict[str, Any]] = None
    #: A capture step (``bp.capture(...)``): the number of the step, the window it kept as ``(from, to)`` seconds
    #: from t0, and the trigger's report (``{"kind", "la", "timeout_us", "triggered", "exact", "t_us", "sample"}``).
    #: None for the run option's capture.
    step: Optional[int] = None
    window_us: Optional[List[float]] = None
    trigger: Optional[Dict[str, Any]] = None
    #: The channels the run asked about.
    la_channels: List[int] = field(default_factory=list)
    la: Optional[LaCapture] = None
    adc: Optional[Capture] = None
    #: Why the SDK could not read the samples back (empty when it did, or did not try).
    read_error: str = ""
    #: The FPGA clock's rate against the sequence clock, parts per million (``timing.fpga.ppm`` of the run;
    #: None without hard steps). The samples run on the FPGA's clock and the steps' times on the sequence
    #: clock; every time this class gives is on the sequence clock, so the two compare (the pod's rule: a
    #: step at ``e`` seconds is at sample ``t0_sample + e * rate * (1 + ppm / 1e6)``).
    ppm: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    uart: Optional[Dict[str, Any]] = None
    power: Optional[PowerProfile] = None

    def uart_frames(self) -> List[UartFrame]:
        """RX bytes, including framing errors. Frame times are microseconds from sequence t0."""
        if self.uart is None or not self.has_la or self.la is None:
            raise ValueError("UART needs a recorded RX trace (capture uart=True)")
        rate = float(self.la_rate_hz or 0)
        frames = decode_uart(self.la.words, sample_rate_hz=rate, **self.uart)
        for frame in frames:
            frame.start_us = self.la_time(frame.start_us * rate / 1e6 - 0.5) * 1e6
            frame.end_us = self.la_time(frame.end_us * rate / 1e6 - 0.5) * 1e6
        return frames

    def uart_log(self) -> List[Tuple[float, bytes]]:
        """(seconds from t0 at first byte, line) pairs, including newlines and the final partial line."""
        lines = []
        data = bytearray()
        start = 0.0
        for frame in self.uart_frames():
            if not frame.ok:
                raise ValueError(f"UART decode error at {frame.start_us} us: {frame.error}. Inspect uart_frames()")
            if not data:
                start = frame.start_us / 1e6
            data.append(frame.value)
            if frame.value == 10:
                lines.append((start, bytes(data)))
                data.clear()
        if data:
            lines.append((start, bytes(data)))
        return lines

    def power_trace(self) -> Tuple[List[float], List[float], List[float]]:
        """Seconds from sequence t0, amps and volts. The profile itself keeps its native time origin."""
        if self.power is None:
            raise ValueError("no supply profile recorded")
        offset = self.power.raw["start_us"] / 1e6
        points = self.power.samples
        return [offset + p[0] for p in points], [p[1] for p in points], [p[2] for p in points]

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "SequenceCapture":
        err = d.get("error")
        chans = [int(x) for x in d.get("la") or [] if isinstance(x, int) and not isinstance(x, bool)]
        return cls(la_rate_hz=_f(d.get("la_rate_hz")), la_samples=int(d.get("la_samples") or 0),
                   la_t0_sample=_f(d.get("la_t0_sample")), adc_rate_hz=_f(d.get("adc_rate_hz")),
                   adc_samples=int(d.get("adc_samples") or 0), adc_t0_sample=_f(d.get("adc_t0_sample")),
                   adc_source=str(d.get("adc_source") or ""), adc_range=str(d.get("adc_range") or ""),
                   pre_us=_f(d.get("pre_us")), post_us=_f(d.get("post_us")), start_us=_f(d.get("start_us")),
                   stop_us=_f(d.get("stop_us")), t0_uncertainty_ns=_f(d.get("t0_uncertainty_ns")),
                   truncated=bool(d.get("truncated", False)), ppm=_f(d.get("ppm")),
                   error=dict(err) if isinstance(err, dict) else None, la_channels=chans, raw=dict(d),
                   step=_opt_int(d.get("step")), window_us=_window(d.get("window_us")),
                   trigger=dict(d["trigger"]) if isinstance(d.get("trigger"), dict) else None)

    # -- state ---------------------------------------------------------------------------------

    @property
    def error_reason(self) -> str:
        return str((self.error or {}).get("reason") or "")

    @property
    def kept(self) -> bool:
        """False when the pod kept no samples (the capture failed outright)."""
        return self.error_reason not in NOTHING_KEPT

    @property
    def has_la(self) -> bool:
        return self.la is not None and len(self.la.words) > 0 and self.la_t0_sample is not None

    @property
    def has_adc(self) -> bool:
        return self.adc is not None and len(self.adc.volts) > 0 and self.adc_t0_sample is not None

    @property
    def tolerance(self) -> float:
        """How well t0 is placed, seconds (the pod's ``t0_uncertainty_ns``)."""
        return (self.t0_uncertainty_ns or 0.0) / 1e9

    # -- times relative to t0 ------------------------------------------------------------------

    @property
    def clock_scale(self) -> float:
        """How much faster the capture's clock runs than the sequence clock: ``1 + ppm / 1e6`` (1 without
        a ``ppm``)."""
        return 1.0 + float(self.ppm or 0.0) / 1e6

    def la_time(self, index: float) -> float:
        """Seconds since t0 of LA sample ``index``, on the sequence clock (the samples' own clock corrected by ``ppm``)."""
        return (index - float(self.la_t0_sample or 0.0)) / float(self.la_rate_hz or 1.0) / self.clock_scale

    def adc_time(self, index: float) -> float:
        return (index - float(self.adc_t0_sample or 0.0)) / float(self.adc_rate_hz or 1.0) / self.clock_scale

    def la_index(self, seconds: float) -> float:
        """The LA sample (with a fraction) at ``seconds`` since t0 on the sequence clock: the inverse of :meth:`la_time`."""
        return float(self.la_t0_sample or 0.0) + seconds * float(self.la_rate_hz or 1.0) * self.clock_scale

    def la_span(self) -> Optional[Tuple[float, float]]:
        """First and last LA sample times since t0."""
        if not self.has_la:
            return None
        assert self.la is not None
        return self.la_time(0), self.la_time(len(self.la.words) - 1)

    def adc_span(self) -> Optional[Tuple[float, float]]:
        if not self.has_adc:
            return None
        assert self.adc is not None
        return self.adc_time(0), self.adc_time(len(self.adc.volts) - 1)

    def la_edges(self, ch: int, edge: str = "both") -> List[Tuple[float, int]]:
        """``(time, new level)`` of every change on LA ``ch``, seconds since t0."""
        if not self.has_la:
            return []
        assert self.la is not None
        bit = int(ch) - 1
        if not 0 <= bit < 14:
            raise ValueError(f"LA channel must be 1..14, got {ch!r}")
        out: List[Tuple[float, int]] = []
        prev: Optional[int] = None
        for i, w in enumerate(self.la.words):
            lv = (w >> bit) & 1
            if prev is not None and lv != prev and (edge == "both" or (edge == "rising") == (lv == 1)):
                out.append((self.la_time(i - 0.5), lv))
            prev = lv
        return out

    def la_trace(self, ch: int) -> Tuple[List[float], List[int]]:
        """Times (since t0) and levels of LA ``ch``."""
        assert self.la is not None
        bits = self.la.channel(ch)
        return [self.la_time(i) for i in range(len(bits))], bits

    def adc_trace(self) -> Tuple[List[float], List[float]]:
        """Times (since t0) and volts of the ADC trace."""
        assert self.adc is not None
        return [self.adc_time(i) for i in range(len(self.adc.volts))], list(self.adc.volts)

    # -- filling -------------------------------------------------------------------------------

    def set_traces(self, la: Optional[LaCapture], adc: Optional[Capture]) -> None:
        if la is not None and self.la_rate_hz and la.words:
            la.t0 = float(self.la_t0_sample or 0.0) / self.la_rate_hz
            la.sample_rate_hz = float(self.la_rate_hz)
            self.la = la
        if adc is not None and self.adc_rate_hz and adc.volts:
            adc.t0 = float(self.adc_t0_sample or 0.0) / self.adc_rate_hz
            adc.sample_rate_hz = float(self.adc_rate_hz)
            adc.source = self.adc_source or adc.source
            adc.range = self.adc_range or adc.range
            self.adc = adc

    # -- saving --------------------------------------------------------------------------------

    def to_saved(self) -> Dict[str, Any]:
        doc: Dict[str, Any] = {k: v for k, v in self.raw.items()}
        doc["read_error"] = self.read_error
        if self.uart is not None:
            doc["uart"] = dict(self.uart)
        if self.power is not None:
            doc["power_data"] = {"stats": self.power.raw,
                                 "t_us": [round(t * 1e6) for t, _, _ in self.power.samples],
                                 "current_ua": [round(i * 1e6) for _, i, _ in self.power.samples],
                                 "bus_mv": [round(v * 1000) for _, _, v in self.power.samples]}
        if self.ppm is not None:
            doc["ppm"] = self.ppm
        if self.la is not None:
            edges: List[List[int]] = []
            prev = None
            for i, w in enumerate(self.la.words):
                if w != prev:
                    edges.append([i, w])
                    prev = w
            doc["la_data"] = {"edges": edges, "upto": len(self.la.words)}
        if self.adc is not None:
            import array
            import sys

            arr = array.array("H", [c & 0xFFFF for c in self.adc.counts])
            if sys.byteorder == "big":
                arr.byteswap()
            doc["adc_data"] = {"counts_b64": base64.b64encode(arr.tobytes()).decode("ascii"),
                               "volts": [round(v, 6) for v in self.adc.volts]}
        return doc

    @classmethod
    def from_saved(cls, doc: Mapping[str, Any]) -> "SequenceCapture":
        cap = cls.from_json(doc)
        cap.read_error = str(doc.get("read_error") or "")
        cap.uart = doc.get("uart")
        if "power_data" in doc:
            cap.power = PowerProfile.from_chunks([doc["power_data"]])
        la = doc.get("la_data")
        adc = doc.get("adc_data")
        la_cap = adc_cap = None
        if isinstance(la, dict):
            from ..capture import _expand_la_edges

            words = _expand_la_edges([[int(a), int(b)] for a, b in la.get("edges") or []], int(la.get("upto") or 0))
            la_cap = LaCapture(words=words, sample_rate_hz=float(cap.la_rate_hz or 0.0))
        if isinstance(adc, dict):
            import array
            import sys

            arr = array.array("H")
            arr.frombytes(base64.b64decode(adc.get("counts_b64") or ""))
            if sys.byteorder == "big":
                arr.byteswap()
            adc_cap = Capture(counts=arr.tolist(), volts=[float(v) for v in adc.get("volts") or []],
                              sample_rate_hz=float(cap.adc_rate_hz or 0.0))
        cap.set_traces(la_cap, adc_cap)
        return cap


# -- matching steps ------------------------------------------------------------------------------

def pair_steps(steps: Sequence[Any], plan: Sequence[Mapping[str, Any]]) -> Dict[int, Mapping[str, Any]]:
    """The planned entry of each body step, by position in ``steps`` (a result's step list): the body steps
    and the planned body steps are in program order, so they pair one to one; when their counts differ
    (a refused or unfinished run) the file line pairs them. A run with control flow lists a step once per
    occurrence (and not at all when its branch was not taken), so its occurrences pair by the step's index
    in the program (``i``, the plan's too)."""
    body = [(k, s) for k, s in enumerate(steps) if s.section == "body"]
    pbody = [p for p in plan if p.get("section") in (None, "body")]
    if any(getattr(s, "iter", ()) or getattr(s, "anchor", 0.0) or getattr(s, "is_deadline", False)
           or getattr(s, "after_decision", False) or getattr(s, "wait_kind", "") == "poll" for _, s in body):
        by_i = {int(p["i"]): p for p in pbody if p.get("i") is not None}
        return {k: by_i[s.i] for k, s in body if s.i in by_i}
    if len(body) == len(pbody):
        return {k: p for (k, _), p in zip(body, pbody)}
    by_line: Dict[int, List[Mapping[str, Any]]] = {}
    for p in pbody:
        by_line.setdefault(int(p.get("line") or 0), []).append(p)
    out: Dict[int, Mapping[str, Any]] = {}
    for k, s in body:
        got = by_line.get(s.line)
        if got:
            out[k] = got.pop(0)
    return out


def _bytes_of(v: Any) -> Optional[bytes]:
    if isinstance(v, (list, tuple)) and all(isinstance(x, int) for x in v):
        return bytes(x & 0xFF for x in v)
    if isinstance(v, str):
        try:
            return base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
        except ValueError:
            return None
    if isinstance(v, Mapping) and isinstance(v.get("b64"), str):
        return _bytes_of(v["b64"])
    return None


def _la_of(v: Any, names: Mapping[str, str]) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if 1 <= v <= 14 else None
    if isinstance(v, str):
        t = names.get(v, v)
        t = t[2:] if t[:2].upper() == "LA" else t
        return int(t) if t.isdigit() and 1 <= int(t) <= 14 else None
    return None


class _Ctx:
    """What the matchers share: the capture, the plan, the pins, and the edges already taken."""

    def __init__(self, cap: SequenceCapture, plan: Sequence[Mapping[str, Any]], names: Mapping[str, str],
                 wiring: Any) -> None:
        self.cap = cap
        self.plan = list(plan)
        self.names = dict(names)
        self.wiring = wiring
        self.used: set = set()
        self.cur_i = 0
        self.steps: List[Any] = []

    def bus_pins(self, kind: str, upto_step: int) -> Dict[str, Optional[int]]:
        """The pins of a bus: from the ``*.start`` step before ``upto_step`` in the program, else the wiring."""
        keys = {"spi": {"sck": "spi_sclk", "mosi": "spi_mosi", "miso": "spi_miso", "cs": "spi_cs"},
                "i2c": {"sda": "i2c_sda", "scl": "i2c_scl"}}[kind]
        pins: Dict[str, Optional[int]] = {k: _la_of(self.names.get(w), self.names) for k, w in keys.items()}
        for p in self.plan:
            if int(p.get("i", 0)) >= upto_step:
                break
            req = p.get("request") or {}
            if req.get("cmd") == f"{kind}_start":
                for k in keys:
                    got = _la_of(req.get(k), self.names)
                    if got is not None:
                        pins[k] = got
                if "mode" in req:
                    pins["mode"] = req["mode"]  # type: ignore[assignment]
        return pins


def _nearest(edges: Sequence[Tuple[float, int]], level: Optional[int], lo: float, hi: float, e: float,
             used: set, key: Any) -> Optional[Tuple[float, int]]:
    best = None
    for t, lv in edges:
        if level is not None and lv != level:
            continue
        if not lo <= t <= hi or (key, round(t, 9)) in used:
            continue
        if best is None or abs(t - e) < abs(best[0] - e):
            best = (t, lv)
    return best


def measure_steps(result: Any, wiring: Any = None) -> int:
    """Fill the measured fields of ``result.steps`` from ``result.capture`` and ``result.plan``.
    Returns how many steps were measured. Steps nothing matched keep ``None``."""
    cap: Optional[SequenceCapture] = result.capture
    if cap is None or not (cap.has_la or cap.has_adc) or not result.plan:
        return 0
    ctx = _Ctx(cap, result.plan, result.wiring_names, wiring)
    ctx.steps = result.steps
    paired = pair_steps(result.steps, result.plan)
    n = 0
    for k, s in enumerate(result.steps):
        p = paired.get(k)
        if p is None:
            continue
        s.call = str(p.get("builtin") or "")
        if s.planned is None:
            continue
        ctx.cur_i = int(p.get("i") or 0)
        req = p.get("request") or {}
        e = s.effect if s.effect is not None else (s.started if s.started is not None else s.planned)
        before, after = (max(BOUNDED_WINDOW, 8 / (cap.la_rate_hz or 1e6), 2 * cap.tolerance),) * 2 if (s.bounded or s.hard) \
            else (BEST_EFFORT_BEFORE, BEST_EFFORT_AFTER)
        drift = clock_uncertainty(cap, e)          # without the pod's ppm the capture's times drift from the plan
        lo, hi = e - before - drift, e + after + drift
        s.measured = s.measured_width = s.measured_end = s.measured_offset = None
        s.measured_ok = None
        try:
            ok = _match(ctx, s, req, e, lo, hi)
        except Exception:                          # a decoder tripping on odd samples: not measured
            ok = False
        if ok and s.measured is not None:
            s.measured_offset = s.measured - s.planned
            n += 1
        s.capture_missed = _visible(cap, req) and s.measured is None
    return n


def _visible(cap: SequenceCapture, req: Mapping[str, Any]) -> bool:
    """Whether the capture should show the step's request (the cases :func:`_match` looks for in the LA)."""
    verb = str(req.get("cmd") or "")
    if not cap.has_la:
        return False
    if verb == "gpio":
        return bool((req.get("trigger") and (req.get("pulse_us") is not None or "level" in req))
                    or (req.get("mode") in ("output", "open_drain") and "level" in req))
    return verb in ("la_step", "spi_xfer", "uart_write") or (verb == "i2c_xfer" and "write" in req)


def _match(ctx: _Ctx, s: Any, req: Mapping[str, Any], e: float, lo: float, hi: float) -> bool:
    cap, verb = ctx.cap, str(req.get("cmd") or "")
    if verb == "gpio" and cap.has_la:
        la = _la_of(req.get("la"), ctx.names)
        if la is None:
            return False
        edges = cap.la_edges(la)
        if req.get("trigger"):
            if req.get("pulse_us") is not None:
                lvl = 0 if str(req.get("polarity", "high")) == "low" else 1
                return _pulse(ctx, s, la, edges, lvl, lo, hi, e)
            if "level" in req:
                return _edge(ctx, s, la, edges, int(req["level"]), lo, hi, e)
            return False
        if req.get("mode") in ("output", "open_drain") and "level" in req:
            return _edge(ctx, s, la, edges, int(req["level"]), lo, hi, e)
        return False
    if verb == "la_step" and cap.has_la:
        la = _la_of(req.get("la"), ctx.names)
        if la is None:
            return False
        return _pulse(ctx, s, la, cap.la_edges(la), None, lo, hi, e)
    if verb in ("dac_out", "target_power") and cap.has_adc:
        return _adc_step(ctx, s, e, verb)
    if verb == "i2c_xfer" and cap.has_la and "write" in req:
        return _i2c(ctx, s, req, e, lo, hi)
    if verb == "spi_xfer" and cap.has_la:
        return _spi(ctx, s, req, e, lo, hi)
    if verb == "uart_write" and cap.has_la:
        return _uart(ctx, s, req, e, lo, hi)
    return False


def _edge(ctx: _Ctx, s: Any, la: int, edges: Sequence[Tuple[float, int]], level: int, lo: float, hi: float,
          e: float) -> bool:
    got = _nearest(edges, level, lo, hi, e, ctx.used, la)
    if got is None:
        return False
    ctx.used.add((la, round(got[0], 9)))
    s.measured = got[0]
    return True


def _pulse(ctx: _Ctx, s: Any, la: int, edges: Sequence[Tuple[float, int]], level: Optional[int], lo: float,
           hi: float, e: float) -> bool:
    got = _nearest(edges, level, lo, hi, e, ctx.used, la)
    if got is None:
        return False
    ctx.used.add((la, round(got[0], 9)))
    s.measured = got[0]
    nxt = next((t for t, lv in edges if t > got[0] and lv != got[1]), None)
    if nxt is not None:
        ctx.used.add((la, round(nxt, 9)))
        s.measured_width = nxt - got[0]
        s.measured_end = nxt
    return True


def _adc_step(ctx: _Ctx, s: Any, e: float, verb: str) -> bool:
    """The time the ADC trace crosses 50 % between the level before and the level after the step."""
    cap = ctx.cap
    t, v = cap.adc_trace()
    if len(v) < 8:
        return False
    nxt = min((q.planned for q in ctx.steps if q.section == "body" and q.planned is not None
               and q.planned > (s.planned or 0.0) + 1e-9), default=None)
    end = nxt if nxt is not None else t[-1]
    pre = [x for tt, x in zip(t, v) if e - 300e-6 <= tt < e - 10e-6] or [x for tt, x in zip(t, v) if tt < e][-8:]
    post = [x for tt, x in zip(t, v) if end - max(0.2 * (end - e), 20e-6) <= tt <= end]
    if not pre or not post:
        return False
    a, b = sorted(pre)[len(pre) // 2], sorted(post)[len(post) // 2]
    if abs(b - a) < MIN_ADC_STEP_V:
        return False
    mid = (a + b) / 2
    rising = b > a
    prev_t = prev_v = None
    for tt, x in zip(t, v):
        if tt < e - 300e-6:
            prev_t, prev_v = tt, x
            continue
        if tt > end:
            break
        if prev_v is not None and ((prev_v < mid <= x) if rising else (prev_v > mid >= x)):
            frac = (mid - prev_v) / (x - prev_v)
            s.measured = prev_t + frac * (tt - prev_t)
            return True
        prev_t, prev_v = tt, x
    return False


def _words_between(cap: SequenceCapture, t_lo: float, t_hi: float) -> Tuple[List[int], int]:
    assert cap.la is not None
    n = len(cap.la.words)
    rate = float(cap.la_rate_hz or 1.0)
    scale = cap.clock_scale
    i0 = max(0, int(cap.la_t0_sample or 0) + int(t_lo * rate * scale) - 2)
    i1 = min(n, int(cap.la_t0_sample or 0) + int(t_hi * rate * scale) + 3)
    return cap.la.words[i0:i1], i0


def _i2c(ctx: _Ctx, s: Any, req: Mapping[str, Any], e: float, lo: float, hi: float) -> bool:
    from .. import i2c as _i2c_mod

    cap = ctx.cap
    pins = ctx.bus_pins("i2c", ctx.cur_i)
    sda, scl = pins.get("sda"), pins.get("scl")
    if sda is None or scl is None or cap.la is None:
        return False
    words = cap.la.words
    sb, cb = sda - 1, scl - 1
    start = None
    prev = None
    for i, w in enumerate(words):
        cur = ((w >> cb) & 1, (w >> sb) & 1)
        if prev is not None and prev == (1, 1) and cur == (1, 0):          # START: SDA falls, SCL high
            t = cap.la_time(i - 0.5)
            if lo <= t <= hi and (sda, round(t, 9)) not in ctx.used:
                if start is None or abs(t - e) < abs(start[1] - e):
                    start = (i, t)
        prev = cur
    if start is None:
        return False
    i0, t_start = start
    ctx.used.add((sda, round(t_start, 9)))
    stop = None
    prev = None
    for i in range(i0, len(words)):
        cur = ((words[i] >> cb) & 1, (words[i] >> sb) & 1)
        if prev is not None and prev == (1, 0) and cur == (1, 1) and i > i0 + 2:     # STOP
            stop = i
            break
        prev = cur
    s.measured = t_start
    end_i = stop if stop is not None else len(words) - 1
    s.measured_end = cap.la_time(end_i - 0.5)
    txns = _i2c_mod.decode_from_la(words[max(0, i0 - 1):end_i + 2], sda, scl)
    data = _bytes_of(req.get("write"))
    msg = txns[0].messages[0] if txns and txns[0].messages else None
    if msg is not None and data is not None:
        s.measured_ok = bool(msg.address == req.get("addr") and not msg.read
                             and bytes(msg.values) == data)
    return True


def _spi(ctx: _Ctx, s: Any, req: Mapping[str, Any], e: float, lo: float, hi: float) -> bool:
    from ..decode import decode_spi

    cap = ctx.cap
    pins = ctx.bus_pins("spi", ctx.cur_i)
    sck, mosi, miso, cs = pins.get("sck"), pins.get("mosi"), pins.get("miso"), pins.get("cs")
    if sck is None or cap.la is None:
        return False
    mode = int(pins.get("mode") or 0)  # type: ignore[arg-type]
    rate = float(cap.la_rate_hz or 1.0)
    if cs is not None:
        fall = _nearest(cap.la_edges(cs, "falling"), 0, lo, hi, e, ctx.used, cs)
        if fall is None:
            return False
        t_start = fall[0]
        ctx.used.add((cs, round(t_start, 9)))
        rise = next((t for t, lv in cap.la_edges(cs, "rising") if t > t_start), None)
    else:
        first = _nearest(cap.la_edges(sck), None, lo, hi, e, ctx.used, sck)
        if first is None:
            return False
        t_start, rise = first[0], None
    t_stop = rise if rise is not None else t_start + 0.01
    words, i0 = _words_between(cap, t_start - 20 / rate, t_stop + 20 / rate)
    frames = decode_spi(words, sclk=sck, mosi=mosi or 0, miso=miso or 0, cs=cs or 0, mode=mode,
                        sample_rate_hz=rate)
    s.measured = t_start
    s.measured_end = rise if rise is not None else (
        cap.la_time(i0 + frames[-1].end_us * rate / 1e6) if frames else None)
    tx = _bytes_of(req.get("tx"))
    if tx is not None:
        s.measured_ok = bytes(f.mosi & 0xFF for f in frames) == tx
    return True


def _uart(ctx: _Ctx, s: Any, req: Mapping[str, Any], e: float, lo: float, hi: float) -> bool:
    cap = ctx.cap
    pin = _la_of(ctx.names.get("uart_tx"), ctx.names)
    baud = float(getattr(ctx.wiring, "uart_baud", 0) or req.get("baud") or 0)
    if pin is None or baud <= 0 or cap.la is None:
        return False
    first = _nearest(cap.la_edges(pin, "falling"), 0, lo, hi, e, ctx.used, pin)
    if first is None:
        return False
    ctx.used.add((pin, round(first[0], 9)))
    data = _bytes_of(req.get("data"))
    nbits = 10 * max(1, len(data or b"\0"))
    rate = float(cap.la_rate_hz or 1.0)
    words, i0 = _words_between(cap, first[0] - 20 / rate, first[0] + (nbits + 2) / baud)
    frames = decode_uart(words, rx=pin, baud=baud, sample_rate_hz=rate)
    s.measured = first[0]
    if frames:
        s.measured_end = cap.la_time(i0 + frames[-1].end_us * rate / 1e6)
    if data is not None:
        s.measured_ok = bytes(f.value & 0xFF for f in frames) == data
    return True
