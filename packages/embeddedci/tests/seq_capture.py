"""Synthetic captures for the measured-run tests: a 1 MS/s LA stream (one sample per microsecond)
with t0 at sample 100, and an ADC stream at 100 kS/s with t0 at sample 10."""

from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

RATE = 1_000_000
T0 = 100.0
ADC_RATE = 100_000
ADC_T0 = 10.0


def words(n: int, changes: Dict[int, Sequence[Tuple[float, int]]]) -> List[int]:
    """``changes[ch]`` is ``[(seconds since t0, level)]``: the channel takes that level from the first sample
    at or after that time. Channels start low."""
    out = [0] * n
    for ch, evs in changes.items():
        bit = 1 << (ch - 1)
        for k, (t, lv) in enumerate(sorted(evs)):
            i0 = int(round(T0 + t * RATE))
            i1 = n if k + 1 == len(evs) else int(round(T0 + sorted(evs)[k + 1][0] * RATE))
            for i in range(max(i0, 0), min(i1, n)):
                out[i] = (out[i] | bit) if lv else (out[i] & ~bit)
    return out


def i2c_events(t_start: float, addr: int, data: bytes, scl: int, sda: int, bit_us: float = 20.0
               ) -> Dict[int, List[Tuple[float, int]]]:
    """START, address+W, data bytes (each acked), STOP, as edges on two channels; SCL and SDA idle high."""
    h = bit_us * 1e-6 / 2
    scl_ev: List[Tuple[float, int]] = [(-1, 1)]
    sda_ev: List[Tuple[float, int]] = [(-1, 1)]
    t = t_start
    sda_ev.append((t, 0))                                  # START: SDA falls while SCL high
    t += h
    scl_ev.append((t, 0))
    bits: List[int] = []
    for b in [(addr << 1) & 0xFF] + list(data):
        bits += [(b >> k) & 1 for k in range(7, -1, -1)] + [0]     # data then the ACK (SDA low)
    for bit in bits:
        sda_ev.append((t + h / 2, bit))
        t += h
        scl_ev.append((t, 1))
        t += h
        scl_ev.append((t, 0))
    sda_ev.append((t + h / 2, 0))
    t += h
    scl_ev.append((t, 1))
    t += h
    sda_ev.append((t, 1))                                  # STOP: SDA rises while SCL high
    return {scl: scl_ev, sda: sda_ev}


def spi_events(t_start: float, tx: bytes, sck: int, mosi: int, cs: int, bit_us: float = 4.0
               ) -> Dict[int, List[Tuple[float, int]]]:
    """Mode 0, MSB first, CS low around the frame (CS idles high)."""
    h = bit_us * 1e-6 / 2
    cs_ev = [(-1, 1), (t_start, 0)]
    sck_ev: List[Tuple[float, int]] = [(-1, 0)]
    mosi_ev: List[Tuple[float, int]] = [(-1, 0)]
    t = t_start + 2 * h
    for byte in tx:
        for k in range(7, -1, -1):
            mosi_ev.append((t - h / 2, (byte >> k) & 1))
            sck_ev.append((t, 1))
            sck_ev.append((t + h, 0))
            t += 2 * h
    cs_ev.append((t + h, 1))
    return {sck: sck_ev, mosi: mosi_ev, cs: cs_ev}


def merge(*parts: Dict[int, List[Tuple[float, int]]]) -> Dict[int, List[Tuple[float, int]]]:
    out: Dict[int, List[Tuple[float, int]]] = {}
    for p in parts:
        for k, v in p.items():
            out.setdefault(k, []).extend(v)
    return out


def report(n: int, *, adc_n: int = 0, error: Any = None, truncated: bool = False,
           ppm: Any = None) -> Dict[str, Any]:
    return {"ppm": ppm, "la": [3], "la_rate_hz": RATE, "la_samples": n, "la_t0_sample": T0,
            "adc_rate_hz": ADC_RATE if adc_n else None, "adc_samples": adc_n,
            "adc_t0_sample": ADC_T0 if adc_n else None, "adc_source": "ext" if adc_n else "",
            "adc_range": "normal", "pre_us": 100, "post_us": 1000, "start_us": -100.0, "stop_us": n - 100.0,
            "t0_uncertainty_ns": 100, "truncated": truncated, "error": error}


def adc_counts(n: int, steps: Sequence[Tuple[float, int]]) -> List[int]:
    """Counts that follow ``steps`` (seconds since t0, count) as levels, 0 before the first."""
    out = []
    for i in range(n):
        t = (i - ADC_T0) / ADC_RATE
        c = 0
        for ts, cnt in sorted(steps):
            if t >= ts:
                c = cnt
        out.append(c)
    return out
