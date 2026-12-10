"""Pin claims shared by timeline mode: turns the SDK's pin requests into sequence calls."""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Mapping, Tuple

from ..errors import BenchPodError

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TimelineError(BenchPodError, ValueError):
    """A call that cannot be part of a timeline, or a timeline the pod stopped."""


def _call_site() -> Tuple[str, int]:
    """The first frame outside this package: the user's line."""
    f = sys._getframe(1)
    while f is not None:
        fn = os.path.abspath(f.f_code.co_filename)
        if not fn.startswith(_PKG_DIR + os.sep):
            return f.f_code.co_filename, f.f_lineno
        f = f.f_back  # type: ignore[assignment]
    return "<sequence>", 1


class PinClaims:
    """Turns the SDK's pin requests into sequence calls (timeline mode): the
    SDK claims a pin (a mode) and sets levels later, a sequence call carries both. ``_claims`` holds the
    modes seen so far; ``_pod`` is the pod."""

    _pod: Any
    _claims: Dict[int, str]

    def _pin_mode(self, la: int) -> str:
        """The mode of a pin claimed before the block: the pod's own answer."""
        if la in self._claims:
            return self._claims[la]
        try:
            reply = self._pod.command({"cmd": "la_pins", "la": [la]})
        except Exception:
            reply = None
        pins = reply.get("pins") if isinstance(reply, Mapping) else None
        mode = next((p.get("gpio") for p in pins or [] if isinstance(p, Mapping) and p.get("la") == la), None)
        if mode not in ("output", "open_drain"):
            raise TimelineError(
                f"cannot tell whether LA{la} is a push-pull or an open-drain output, so a level on it cannot be put "
                f"on the timeline. Claim the pin inside the block: benchpod.gpio({la}, 'output') or "
                f"benchpod.gpio({la}, 'open_drain').")
        return str(mode)

    def _gpio_requests(self, req: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """The SDK splits a pin into a claim (``mode``, level 0 for an output, released for an
        open-drain) and later level sets (``level`` only). A sequence call is one request with both:
        ``bp.gpio(3).high()``. A group (``la`` a list) becomes one request per pin."""
        las = req.get("la")
        if las is None:
            return [dict(req)]
        out: List[Dict[str, Any]] = []
        for la in las if isinstance(las, (list, tuple)) else [las]:
            one: Dict[str, Any] = {k: v for k, v in req.items() if v is not None}
            one["la"] = la
            mode, level = one.get("mode"), one.get("level")
            if mode is None and level is not None and set(one) <= {"cmd", "la", "level"} and isinstance(la, int):
                mode = self._pin_mode(la)
            if mode in ("output", "open_drain"):
                one["mode"] = mode
                one["level"] = level if level is not None else (0 if mode == "output" else 1)
            if isinstance(la, int):
                if mode == "off":
                    self._claims.pop(la, None)
                elif mode is not None:
                    self._claims[la] = str(mode)
            out.append(one)
        return out


