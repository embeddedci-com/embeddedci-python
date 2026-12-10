"""The names you use inside an ``@on_pod`` function: ``sleep``, ``at``, ``check``, ``fail``,
``prepare`` and the units (``s``, ``ms``, ``us``, ``V``, ``mV`` ...).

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

import contextlib
from typing import Any, NamedTuple, NoReturn, Optional

__all__ = ["sleep", "at", "check", "fail", "prepare", "deadline", "safe_state", "monitor", "task", "rising", "falling", "edge", "EdgeSpec",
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


class EdgeSpec(NamedTuple):
    """An edge on a pin: ``rising("ACK")`` is ``EdgeSpec("ACK", "rising")``. ``pin`` is a wiring name,
    an LA channel number or ``"LA5"``; ``edge`` is ``"rising"``, ``"falling"`` or ``"edge"`` (either)."""

    pin: Any
    edge: str = "rising"


class _Edge(str):
    """``rising``, ``falling`` and ``edge``. Called with a pin they make an :class:`EdgeSpec`: in an
    ``@on_pod`` body ``bp.wait_for(rising("ACK"), timeout=10 * ms)`` waits for that edge (the body is
    compiled on the pod, Python never runs the call), and ``@on_pod(start_on=rising("TRIG"))`` starts
    the run on one. They are also the plain strings ``"rising"``, ``"falling"`` and ``"edge"``, which
    is how checks such as ``result.responds_within("READY", rising, within=1 * ms)`` take an edge."""

    __slots__ = ()

    def __call__(self, pin: Any) -> EdgeSpec:
        if isinstance(pin, bool) or not isinstance(pin, (int, str)) or pin == "":
            raise ValueError(f"{self}() takes a pin: a wiring name, an LA channel number or 'LA5', got {pin!r}")
        return EdgeSpec(pin, str(self))


#: ``rising(pin)``: the pin goes low to high.
rising = _Edge("rising")
#: ``falling(pin)``: the pin goes high to low.
falling = _Edge("falling")
#: ``edge(pin)``: either edge, whichever comes first.
edge = _Edge("edge")


def _only_on_the_pod(name: str) -> NoReturn:
    raise RuntimeError(
        f"{name}() only works inside an @on_pod function, which runs on the pod. "
        f"On the PC use time.sleep() and plain asserts; to run this code on the pod, put it in a "
        f"function decorated with @on_pod (from embeddedci.benchpod import on_pod).")


def sleep(seconds: float, tol: Optional[float] = None) -> None:
    """Wait ``seconds`` on the pod's own clock: ``sleep(1 * ms)``. Each step's deadline is
    computed from the start of the sequence, so waits never add up drift. ``tol`` (``sleep(1 * ms,
    tol=50 * us)``) is the tolerance of the next step's time: a run with ``capture=`` checks it.

    Inside ``with benchpod.timeline()`` it moves the timeline (see :meth:`BenchPod.timeline`)."""
    from .sequences.timeline import current

    tl = current()
    if tl is not None:
        tl.sleep(seconds, tol=tol)
        return
    _only_on_the_pod("sleep")


def at(seconds: float) -> None:
    """Wait until ``seconds`` after the start of the sequence: ``at(5 * ms)``. Times must not go
    backwards. Inside ``with benchpod.timeline()`` it puts the next command at that time of the timeline."""
    from .sequences.timeline import current

    tl = current()
    if tl is not None:
        tl.at(seconds)
        return
    _only_on_the_pod("at")


def check(condition: Any, message: str = "") -> None:
    """Record an expectation: a false ``condition`` is an ``expect`` fault with ``message``.
    In this release the condition can use parameters and the result of a read."""
    _only_on_the_pod("check")


def fail(message: str = "") -> None:
    """Record an ``expect`` fault with ``message`` at this point."""
    _only_on_the_pod("fail")


def prepare() -> Any:
    """``with prepare():`` marks the untimed part of a sequence (open a UART, configure CAN). Outside a
    sequence it does nothing, so a test module can import and call it freely."""
    return contextlib.nullcontext()


def setup() -> Any:
    """Removed: ``setup()`` is now :func:`prepare`. Kept so an old import fails with that hint."""
    raise RuntimeError("setup() is now prepare(): write `with prepare():` (from embeddedci.benchpod import prepare)")


def deadline(timeout: float, fault: bool = False) -> Any:
    """``with deadline(50 * ms):`` bounds a ``while`` loop (a ``while`` runs only inside one, so every
    sequence ends in a known time). When the time runs out the run goes on after the block; with
    ``fault=True`` it is a ``deadline`` fault instead (the body stops, ``finally`` runs). ``timeout``
    counts from the block's place on the timeline and is known before the run (a number, a parameter)."""
    _only_on_the_pod("deadline")


def safe_state() -> Any:
    """``with safe_state():`` declares what the pod does when a run trips: a monitor with
    ``on_fail="safe_state"``, a lost link, an abort, the run's timeout, a ``max_duration`` that ran out
    or more than ``max_misses`` timing misses. It goes after ``with prepare():`` and before the body, and
    does not run in place: at most 16 calls (``gpio`` high, low, set, open_drain, input and release,
    ``trigger_out``, ``dac_output`` with a level, ``dac_stop``, ``power_off``, ``current_out``,
    ``set_reset``, ``can.write``, the ``sensor`` fault and stop calls) and ``sleep()``s (100 ms in all),
    no reads, checks or flow. ``finally`` runs after it. Needs pod firmware with ``sequence_safety``."""
    _only_on_the_pod("safe_state")


def monitor(condition: Any, every: Optional[float] = None, on_fail: str = "fault", confirm: int = 1,
            name: Optional[str] = None) -> Any:
    """``monitor(bp.gpio("ESTOP").read() == 1, every=100 * us, on_fail="safe_state")`` checks ``condition``
    on the pod's own schedule while the body runs (``condition`` is what must hold: at most two reads,
    each ``bp.gpio(pin).read()`` or ``bp.adc_read(source)``, with constants, comparisons and ``and``,
    ``or``, ``not``; ``lambda: condition`` is accepted too). As the body's first statement it watches
    the whole body; ``with monitor(...):`` at the top level of the body watches only that block.
    ``every`` is 50 us to 10 s for a GPIO read (default 100 us), 500 us to 10 s for an ADC read (default
    1 ms). After ``confirm`` violations in a row (1 to 16) it acts on ``on_fail``: ``"fault"`` (a
    ``monitor`` fault, the body goes on), ``"abort"`` (the body stops, ``finally`` runs) or
    ``"safe_state"`` (the body stops, ``safe_state`` then ``finally`` run). At most 4 monitors. Needs pod
    firmware with ``sequence_safety``."""
    _only_on_the_pod("monitor")


def task(name: Optional[str] = None, cancel_at_end: bool = False) -> Any:
    """``with task(name="heartbeat"):`` runs a block of the body on its own cursor, next to the
    body, with its own times: the body goes on after the block at once, and ``at()`` inside counts from the
    task's start. It goes at the top level of the body (not in a loop, a branch or another block; at most 3 a
    sequence); ``name`` (1 to 23 characters) names it in the result and in errors. A task ends at its last
    step, and the body waits for it before it ends; ``cancel_at_end=True`` stops the task when the body ends
    instead. A fault
    in the body or in a task (a failed check, a wait timeout, a step error) stops every cursor. Two cursors
    may not use the same resource while both run (``BP0114``): one writer per LA pin, one cursor a bus, a
    rail, the DAC path. ``monitor()`` inside a task and ``mark_steps`` with tasks are not supported yet. Needs
    pod firmware with ``sequence_tasks``."""
    _only_on_the_pod("task")
