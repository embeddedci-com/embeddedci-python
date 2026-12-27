"""Offline single-channel SDR-M2 receive measurements."""
import math
import struct


def sc16_power(samples: bytes, *, full_scale=32768, reference_dbm=None):
    """Return complex RMS power relative to a full-scale tone.

    Supply the calibrated input power of a 0 dBFS tone for this exact
    receiver, gain, frequency, bandwidth and cable path to obtain dBm.
    This includes DC and all in-band noise. Samples are little-endian IQ.
    """
    if not samples or len(samples) % 4:
        raise ValueError("expected complete SC16 IQ pairs")
    if not 0 < full_scale <= 32768:
        raise ValueError("invalid full scale")
    if reference_dbm is not None and not math.isfinite(reference_dbm):
        raise ValueError("invalid calibration")
    total = 0
    count = len(samples) // 4
    clipped = 0
    for i, q in struct.iter_unpack("<hh", samples):
        total += i * i + q * q
        if min(i, q) <= -full_scale or max(i, q) >= full_scale - 1:
            clipped += 1
    dbfs = 10 * math.log10(total / (count * full_scale**2)) if total else None
    dbm = None
    if reference_dbm is not None and dbfs is not None and not clipped:
        dbm = reference_dbm + dbfs
    return {"samples": count, "rail_hits": clipped, "dbfs": dbfs, "dbm": dbm}
