"""The names you use inside an ``@on_pod`` function: ``sleep``, ``at``, ``check``, ``fail``,
``setup`` and the units (``s``, ``ms``, ``us``, ``V``, ``mV`` ...).

They exist so editors and linters are happy. An ``@on_pod`` function is not run by Python: its
source is compiled on the pod, so none of these ever executes there. Calling one outside a
compiled function raises an error that points you to ``@on_pod``::

    from embeddedci.benchpod import on_pod
    from embeddedci.benchpod.pod import sleep, ms

    @on_pod
    def pulse(bp):
        bp.gpio("WAKE").high()
        sleep(1 * ms)
        bp.gpio("WAKE").low()

Units are plain numbers in base units (seconds, volts, amps, hertz), so ``3 * ms`` is ``0.003``.
"""

from __future__ import annotations

from typing import Any, NoReturn, Optional

__all__ = ["sleep", "at", "check", "fail", "setup",
           "s", "ms", "us", "ns", "V", "mV", "A", "mA", "uA", "Hz", "kHz", "MHz", "UNITS"]

#: Seconds.
s = 1.0
#: Milliseconds, in seconds.
ms = 1e-3
#: Microseconds, in seconds.
us = 1e-6
#: Nanoseconds, in seconds.
ns = 1e-9
#: Volts.
V = 1.0
#: Millivolts, in volts.
mV = 1e-3
#: Amps.
A = 1.0
#: Milliamps, in amps.
mA = 1e-3
#: Microamps, in amps.
uA = 1e-6
#: Hertz.
Hz = 1.0
#: Kilohertz, in hertz.
kHz = 1e3
#: Megahertz, in hertz.
MHz = 1e6

#: Every unit name the sequence language knows, with its value in base units.
UNITS = {"s": s, "ms": ms, "us": us, "ns": ns, "V": V, "mV": mV, "A": A, "mA": mA, "uA": uA,
         "Hz": Hz, "kHz": kHz, "MHz": MHz}


def _only_on_the_pod(name: str) -> NoReturn:
    raise RuntimeError(
        f"{name}() only works inside an @on_pod function, which runs on the pod. "
        f"On the PC use time.sleep() and plain asserts; to run this code on the pod, put it in a "
        f"function decorated with @on_pod (from embeddedci.benchpod import on_pod).")


def sleep(seconds: float, tol: Optional[float] = None) -> None:
    """Wait ``seconds`` on the pod's own clock: ``sleep(1 * ms)``. Each step's deadline is
    computed from the start of the sequence, so waits never add up drift. ``tol`` (``sleep(1 * ms,
    tol=50 * us)``) is the tolerance of the next step's time: a run with ``capture=`` checks it."""
    _only_on_the_pod("sleep")


def at(seconds: float) -> None:
    """Wait until ``seconds`` after the start of the sequence: ``at(5 * ms)``. Times must not go
    backwards."""
    _only_on_the_pod("at")


def check(condition: Any, message: str = "") -> None:
    """Record an expectation: a false ``condition`` is an ``expect`` fault with ``message``.
    In this release the condition can use parameters and the result of a read."""
    _only_on_the_pod("check")


def fail(message: str = "") -> None:
    """Record an ``expect`` fault with ``message`` at this point."""
    _only_on_the_pod("fail")


def setup() -> Any:
    """``with setup():`` marks the untimed part of a sequence (open a UART, configure CAN)."""
    _only_on_the_pod("setup")
