"""Typed device-state results: what the pod reports back from a command.

Every value is converted to the public API's units — **volts**, **amps**, **seconds** — so a
test never has to know that the firmware speaks millivolts and microamps. Each object keeps the
untouched firmware reply in ``raw`` (excluded from equality and ``repr``) for fields newer
firmware adds before the SDK names them.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .constants import SUPPLIES, SWITCHED_SUPPLIES, Efuse, coerce_supply, efuse_supply


def _d(reply: Any) -> Dict[str, Any]:
    return dict(reply) if isinstance(reply, Mapping) else {}


def _opt_int(d: Mapping[str, Any], key: str) -> Optional[int]:
    v = d.get(key)
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def _opt_ohms(d: Mapping[str, Any]) -> Optional[float]:
    """``sense_mohm`` (the 4-20 mA input's sense resistance, milliohms) in ohms, or ``None``."""
    mohm = _opt_int(d, "sense_mohm")
    return None if mohm is None or mohm <= 0 else mohm / 1000.0


def _raw() -> Any:
    return field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class VrefOut:
    """J1 pin 21 is VREF OUT only. Do not connect a DUT supply."""

    #: Bank (1.8 or 3.3 V) or switched 5 V.
    source: str
    #: Expected voltage.
    setting: float
    #: What the pod measures, in volts (``None`` without a reading).
    measured: Optional[float]
    #: ``"ok"``; ``"high"``: more than 0.2 V above its setting, a DUT signal above the I/O voltage
    #: lifts it through the pulls (select 5 V or remove the signal); ``"low"``: overloaded, or
    #: 5 V that did not come up; ``"short"``: shorted or held down (the pulls are off);
    #: unknown when no reading is available.
    state: str
    #: VREF OUT is high enough for the pull resistors to work.
    up: bool

    @property
    def ok(self) -> bool:
        return self.state == "ok"

    @property
    def from_dut(self) -> bool:
        """The DUT's own rail supplies pin 21 (``source == "dut"``)."""
        return self.source == "dut"

    @classmethod
    def from_reply(cls, d: Any) -> Optional["VrefOut"]:
        if not isinstance(d, dict):
            return None
        mv = _opt_int(d, "mv")
        return cls(source=str(d.get("source") or "bank"), setting=(_opt_int(d, "set_mv") or 0) / 1000.0,
                   measured=mv / 1000.0 if mv is not None and mv >= 0 else None,
                   state=str(d.get("state") or "unknown"), up=d.get("up") is True)


#: The old name of :class:`VrefOut` (when it was called after the J1 pin).
Pin21 = VrefOut


@dataclass(frozen=True)
class LaVoltage:
    """The LA I/O-bank voltage (``BenchPod.set_la_voltage`` / ``get_la_voltage``)."""

    #: Selected I/O voltage in volts (1.8 or 3.3; 5.0 in 5 V I/O on digital v4, where the bank
    #: stays at 3.3 V), or ``None`` when none has been chosen yet —
    #: the pod refuses every LA-bank operation until one is.
    voltage: Optional[float]
    #: The measured bank voltage in volts, or ``None`` when the board cannot measure it. In 5 V
    #: mode the bank is at 3.3 V while :attr:`voltage` is 5.0.
    readback: Optional[float] = None
    #: The I/O reference (VREF OUT) on BenchPod v4 (``None`` on other boards).
    vref_out: Optional["VrefOut"] = None
    raw: Dict[str, Any] = _raw()

    @property
    def is_set(self) -> bool:
        return self.voltage is not None

    @property
    def pin21(self) -> Optional["VrefOut"]:
        """Deprecated: use :attr:`vref_out`."""
        warnings.warn("LaVoltage.pin21 is deprecated: use LaVoltage.vref_out", DeprecationWarning,
                      stacklevel=2)
        return self.vref_out

    @classmethod
    def from_reply(cls, reply: Any) -> "LaVoltage":
        d = _d(reply)
        mv = _opt_int(d, "mv") or 0
        rb = _opt_int(d, "readback_mv")
        # Boards without a readback divider report 0 (or a negative sentinel): that is "unknown",
        # not a bank sitting at 0 V.
        return cls(voltage=mv / 1000.0 if mv else None,
                   readback=rb / 1000.0 if rb is not None and rb > 0 else None,
                   vref_out=VrefOut.from_reply(d.get("vref_out")), raw=d)


@dataclass(frozen=True)
class SupplyState:
    """One target-power supply (:attr:`TargetStatus.supplies`). ``"3v3"`` and ``"1v8"`` are only
    switched on or off: ``fault`` is False and ``valid`` True for them."""

    enabled: bool
    #: The eFuse tripped (over-current / short on the supply). Always False for ``"3v3"``/``"1v8"``.
    fault: bool = False
    #: The eFuse AUXOFF signal indicates valid input and completed inrush. It can be low
    #: with the supply disabled. Check ``enabled`` and ``fault`` separately and use
    #: ``BenchPod.power_status()`` to read bus voltage.
    valid: bool = True


#: The old name of :class:`SupplyState`.
EfuseState = SupplyState


def _supply_names(has_switched: bool) -> Tuple[str, ...]:
    return SUPPLIES if has_switched else SUPPLIES[:2]


@dataclass(frozen=True)
class TargetStatus:
    """The target-power supplies (``BenchPod.target_status``)."""

    #: By name: ``"5v"`` and ``"external"`` always; ``"3v3"`` and ``"1v8"`` on BenchPod v4 (feature
    #: ``supply_3v3_1v8``), which follow the active profile at boot on supporting firmware.
    supplies: Dict[str, SupplyState]
    #: False on boards that cannot read the eFuse state back.
    supported: bool = True
    raw: Dict[str, Any] = _raw()

    @property
    def internal(self) -> SupplyState:
        """Deprecated: ``supplies["5v"]``."""
        warnings.warn("TargetStatus.internal is deprecated: use supplies['5v']", DeprecationWarning,
                      stacklevel=2)
        return self.supplies["5v"]

    @property
    def external(self) -> SupplyState:
        """Deprecated: ``supplies["external"]``."""
        warnings.warn("TargetStatus.external is deprecated: use supplies['external']",
                      DeprecationWarning, stacklevel=2)
        return self.supplies["external"]

    def supply(self, supply: "str | Efuse | int") -> SupplyState:
        """The state of one supply: ``"5v"``, ``"external"``, ``"3v3"`` or ``"1v8"`` (the old eFuse
        numbers 1 and 2 work too). :class:`ValueError` for one this pod does not have."""
        name = coerce_supply(supply)
        if name not in self.supplies:
            raise ValueError(f"this BenchPod has no {name!r} supply (it has "
                             + ", ".join(repr(k) for k in self.supplies) + ")")
        return self.supplies[name]

    def efuse(self, efuse: "Efuse | int") -> SupplyState:
        """Deprecated: :meth:`supply`. The state of eFuse ``1`` (``"5v"``) or ``2`` (``"external"``)."""
        warnings.warn("TargetStatus.efuse() is deprecated: use supply()", DeprecationWarning,
                      stacklevel=2)
        return self.supplies[efuse_supply(efuse)]

    @classmethod
    def from_reply(cls, reply: Any) -> "TargetStatus":
        d = _d(reply)
        new = d.get("supplies")
        out: Dict[str, SupplyState] = {}
        if isinstance(new, Mapping):
            for name in SUPPLIES:
                if name not in new:
                    continue
                e = _d(new.get(name))
                out[name] = SupplyState(enabled=bool(e.get("enabled", 0)), fault=bool(e.get("fault", 0)),
                                        valid=bool(e.get("valid", name in SWITCHED_SUPPLIES)))
        for name, key in (("5v", "efuse1"), ("external", "efuse2")):   # firmware before ``supplies``
            if name not in out:
                e = _d(d.get(key))
                out[name] = SupplyState(enabled=bool(e.get("enabled", 0)), fault=bool(e.get("fault", 0)),
                                        valid=bool(e.get("valid", 0)))
        order = {n: out[n] for n in SUPPLIES if n in out}
        return cls(supplies=order, supported=bool(d.get("status_supported", True)), raw=d)


@dataclass(frozen=True)
class SupplyPower:
    """One INA power-monitor reading: a supply of the pod, the pod itself or an external monitor."""

    #: The monitor answered; ``bus_voltage``/``current`` are meaningful.
    ok: bool
    bus_voltage: float
    #: Current in amps.
    current: float


#: The old name of :class:`SupplyPower`.
RailPower = SupplyPower


@dataclass(frozen=True)
class InputAlert:
    """The input undervoltage alert of a digital v4 pod (``PowerStatus.input_alert``).

    The pod's own monitor watches the USB-C input behind the input eFuse and raises the alert when it
    drops below ``limit_voltage``. An overload of the input shows up the same way: the eFuse limits
    the current and the voltage drops. Use it to tell a sagging USB supply from a plain restart.
    """

    #: The threshold in volts (4.5).
    limit_voltage: float
    #: The input is below the threshold now.
    active: bool
    #: Dips since the pod booted (one per dip, however long).
    events: int
    #: The input was low before this boot and the pod restarted without losing its power entirely
    #: (after a full power loss, ``Status.reset`` is ``"power-on"`` instead).
    before_boot: bool
    #: The lowest input voltage read during the dips, in volts; ``None`` when none was read.
    min_voltage: Optional[float] = None
    #: Seconds since the last dip started; ``None`` without one.
    last_seconds_ago: Optional[int] = None

    @classmethod
    def from_reply(cls, reply: Any) -> "InputAlert":
        d = _d(reply)
        mn = _opt_int(d, "min_mv")
        return cls(limit_voltage=(_opt_int(d, "limit_mv") or 0) / 1000.0, active=d.get("active") is True,
                   events=_opt_int(d, "events") or 0, before_boot=d.get("before_boot") is True,
                   min_voltage=None if mn is None else mn / 1000.0,
                   last_seconds_ago=_opt_int(d, "last_s_ago"))


@dataclass(frozen=True)
class HeatLimit:
    """The heat limit of the first v3 boards on ``"5v"`` and ``"external"`` together
    (``PowerStatus.heat_limit``).

    Those boards run either supply at its full rating, but both near their limits only for short
    peaks: after about 1 s the pod switches ``"external"`` off and keeps it off for 10 s.
    """

    #: ``"ok"`` or ``"off"`` (the pod switched external off; stays until it is switched on again).
    state: str
    #: How often the pod switched external off since it booted.
    trips: int = 0
    #: Seconds until external may be switched on again; 0 = now.
    retry_seconds: int = 0

    @classmethod
    def from_reply(cls, reply: Any) -> "HeatLimit":
        d = _d(reply)
        return cls(state=str(d.get("state", "ok")), trips=_opt_int(d, "trips") or 0,
                   retry_seconds=_opt_int(d, "retry_s") or 0)


@dataclass(frozen=True)
class PowerStatus:
    """The INA power monitors on the target-power supplies (``BenchPod.power_status``)."""

    #: ``"5v"`` and ``"external"``: the two supplies that have a monitor (``"3v3"``/``"1v8"`` have none).
    supplies: Dict[str, SupplyPower]
    #: The pod's own 5 V draw, on boards that measure it (``Capabilities.pod_current``); ``None``
    #: otherwise. The DUT's ``"5v"`` supply bypasses this monitor.
    pod: Optional[SupplyPower] = None
    #: Pod + DUT ``"5v"`` supply in amps: what the USB input delivers. ``None`` unless the pod
    #: reported it (both monitors read).
    total_current: Optional[float] = None
    #: The attached external INA monitors by name (:meth:`BenchPod.expansion`), live: ``ok`` is False
    #: when a chip did not answer. Empty when none is attached.
    monitors: Dict[str, SupplyPower] = field(default_factory=dict)
    #: The input undervoltage alert (digital v4, firmware after 4.0.9); ``None`` on other pods.
    input_alert: Optional[InputAlert] = None
    #: The heat limit on ``"5v"`` and ``"external"`` together (first v3 boards, firmware 4.2.7 and
    #: later); ``None`` on pods without it.
    heat_limit: Optional[HeatLimit] = None
    #: The temperature of the pod's own processor in degrees Celsius, not of the board under test.
    #: ``None`` on firmware before 4.2.10.
    pod_temperature_c: Optional[int] = None
    #: The pod is too hot and switched its supplies and outputs off (``BP0128``). ``None`` on firmware
    #: before 4.2.10.
    heat_off: Optional[bool] = None
    raw: Dict[str, Any] = _raw()

    @property
    def internal(self) -> SupplyPower:
        """Deprecated: ``supplies["5v"]``."""
        warnings.warn("PowerStatus.internal is deprecated: use supplies['5v']", DeprecationWarning,
                      stacklevel=2)
        return self.supplies["5v"]

    @property
    def external(self) -> SupplyPower:
        """Deprecated: ``supplies["external"]``."""
        warnings.warn("PowerStatus.external is deprecated: use supplies['external']",
                      DeprecationWarning, stacklevel=2)
        return self.supplies["external"]

    def supply(self, supply: "str | Efuse | int") -> SupplyPower:
        """The monitor of ``"5v"`` or ``"external"`` (the old eFuse numbers 1 and 2 work too).
        :class:`ValueError` for ``"3v3"`` / ``"1v8"``: they have no current monitor."""
        name = coerce_supply(supply)
        if name not in self.supplies:
            raise ValueError(f"the {name!r} supply has no current monitor (use an external INA "
                             "monitor, see BenchPod.expansion)")
        return self.supplies[name]

    def rail(self, efuse: "Efuse | int") -> SupplyPower:
        """Deprecated: :meth:`supply`. The monitor on eFuse ``1`` (``"5v"``) or ``2`` (``"external"``)."""
        warnings.warn("PowerStatus.rail() is deprecated: use supply()", DeprecationWarning,
                      stacklevel=2)
        return self.supplies[efuse_supply(efuse)]

    @classmethod
    def from_reply(cls, reply: Any) -> "PowerStatus":
        d = _d(reply)

        def one(r: Any) -> SupplyPower:
            r = _d(r)
            return SupplyPower(ok=bool(r.get("ok", False)),
                               bus_voltage=(_opt_int(r, "bus_mv") or 0) / 1000.0,
                               current=(_opt_int(r, "current_ua") or 0) / 1e6)

        new = _d(d.get("supplies"))
        out = {"5v": one(new.get("5v", d.get("internal"))),
               "external": one(new.get("external", d.get("external")))}
        pod = one(d.get("pod")) if isinstance(d.get("pod"), Mapping) else None
        total_ua = _opt_int(_d(d.get("pod")), "total_ua")
        ia = _d(d.get("pod")).get("input_alert")
        hl, hot = d.get("heat_limit"), d.get("heat_off")
        return cls(supplies=out, pod=pod,
                   total_current=None if total_ua is None else total_ua / 1e6,
                   input_alert=InputAlert.from_reply(ia) if isinstance(ia, Mapping) else None,
                   heat_limit=HeatLimit.from_reply(hl) if isinstance(hl, Mapping) else None,
                   pod_temperature_c=_opt_int(d, "temp_c"),
                   heat_off=hot if isinstance(hot, bool) else None, raw=d)


@dataclass(frozen=True)
class ResetState:
    """The dedicated target-reset line (``BenchPod.reset_target`` / ``set_reset``)."""

    #: The pod is holding the target in reset right now.
    asserted: bool
    supported: bool = True
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "ResetState":
        d = _d(reply)
        return cls(asserted=bool(d.get("asserted", False)),
                   supported=bool(d.get("supported", True)), raw=d)


@dataclass(frozen=True)
class UsbCcStatus:
    """The pod's USB-C CC lines (``BenchPod.usb_cc``, rev3 pods)."""

    #: Cable orientation: ``"cc1"``, ``"cc2"`` or ``"none"``.
    orientation: str
    #: What the upstream source advertises: ``"none"``/``"default"``/``"1.5A"``/``"3.0A"``.
    advertised: str
    #: The advertised current in amps.
    advertised_current: float
    cc1_voltage: float
    cc2_voltage: float
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "UsbCcStatus":
        d = _d(reply)
        return cls(orientation=str(d.get("orientation", "none")),
                   advertised=str(d.get("advertised", "none")),
                   advertised_current=(_opt_int(d, "advertised_ma") or 0) / 1000.0,
                   cc1_voltage=(_opt_int(d, "cc1_mv") or 0) / 1000.0,
                   cc2_voltage=(_opt_int(d, "cc2_mv") or 0) / 1000.0, raw=d)


@dataclass(frozen=True)
class PullState:
    """The pull resistor on one LA channel: what it does now and what it can do."""

    la: int
    #: The resistor is engaged (``state`` is ``"up"`` or ``"down"``).
    enabled: bool
    #: The way the resistor pulls when engaged: ``"up"`` or ``"down"``; ``None`` on a channel
    #: without one. On today's boards LA1-LA6 pull up, LA7/LA8 down.
    direction: Optional[str]
    #: The resistor's value, e.g. ``"4.7k"`` (``""`` without one). Reported, never chosen: on
    #: boards with several values the firmware picks one from the pin's function.
    ohms: str
    #: A pull can be engaged right now (a bank voltage is set; firmware before ``la_pull_1v8``:
    #: only at 3.3 V).
    available: bool = True
    #: Every direction the channel can pull: ``("up",)``, ``("down",)``, ``("up", "down")`` or ``()``.
    supported: Tuple[str, ...] = ()
    #: Digital v4: the resistors engaged, ``"10k"``, ``"2.2k"`` or ``"both"`` (about 1.8k;
    #: ``"none"`` when off). The pod picks them from the pin's function. ``None`` on other boards.
    strength: Optional[str] = None
    #: Digital v4: why a pull the host set is off right now, else ``None``. ``"pin21_down"``
    #: (pin 21 is down: every pull off), ``"dut_off"`` (pull-ups suspended after the pod switched the
    #: DUT off), ``"fault"`` (an expander write failed). ``enabled`` is what is on the wire; the pod
    #: puts the pull back by itself.
    held: Optional[str] = None
    raw: Dict[str, Any] = _raw()

    @property
    def state(self) -> str:
        """What the channel does now: ``"up"``, ``"down"`` or ``"off"``."""
        return (self.direction or "off") if self.enabled else "off"

    @classmethod
    def none(cls, la: int, raw: Optional[Dict[str, Any]] = None) -> "PullState":
        """A channel without a pull resistor."""
        return cls(la=la, enabled=False, direction=None, ohms="", supported=(), raw=dict(raw or {}))

    @classmethod
    def from_reply(cls, reply: Any, la: int) -> "PullState":
        """From the pod's ``la_pull`` reply (``state``, ``dirs``, ``pullups_available``). The
        reply has no resistor value: on boards with one resistor per channel it comes from the
        board table (:data:`~embeddedci.benchpod.constants.PULL_TABLE`), ``la_pins`` reports it
        on every board."""
        from .constants import PULL_TABLE

        d = _d(reply)
        la = int(d.get("la", la))
        hw = PULL_TABLE.get(la)
        dirs = d.get("dirs")
        supported = tuple(str(x) for x in dirs) if isinstance(dirs, list) else ()
        state = d.get("state")
        enabled = state in ("up", "down")
        direction: Optional[str] = (str(state) if enabled
                                    else (supported[0] if len(supported) == 1 else None))
        ohms = d.get("ohms")
        if not isinstance(ohms, str):
            ohms = hw.ohms if hw and supported == hw.dirs else ""
        return cls(la=la, enabled=enabled, direction=direction, ohms=ohms,
                   available=d.get("pullups_available") is not False, supported=supported,
                   strength=str(d["strength"]) if isinstance(d.get("strength"), str) else None,
                   held=str(d["held"]) if isinstance(d.get("held"), str) else None, raw=d)


@dataclass(frozen=True)
class AnalogPathState:
    """The analog switching state after ``BenchPod.analog_path``."""

    #: The canonical path name the pod applied (aliases resolve to it).
    path: str
    #: Raw DAC-mux (U55) and calibration-relay (U58) register values, for diagnostics.
    dac_mux_register: int = 0
    cal_relay_register: int = 0
    #: The ADC input range in use afterwards (``"normal"`` / ``"low"``); ``""`` on firmware
    #: before 3.9.5.
    range: str = ""
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "AnalogPathState":
        d = _d(reply)
        return cls(path=str(d.get("path", "")), dac_mux_register=_opt_int(d, "u55") or 0,
                   cal_relay_register=_opt_int(d, "u58") or 0, range=str(d.get("range", "") or ""), raw=d)


@dataclass(frozen=True)
class AdcRangeState:
    """The ADC input range (``BenchPod.adc_range``).

    ``normal`` is the ÷12 divider (±32.8 V, ~1 mV per count, ~1 MΩ); ``low`` the ÷2 divider of
    analog module v3r4 and later (±5.46 V, ~167 µV per count, 1.82 MΩ: 1x leads, not 10x probes).
    Full scales are in volts (±), from this pod's fits.
    """

    range: str
    #: The board has the low range.
    supported: bool
    fullscale: float
    normal_fullscale: float
    #: ``None`` on a board without the low range.
    low_fullscale: Optional[float] = None
    #: The ``ext`` fit captures are scaled with in this range: ``volts = a + b * count``.
    a: Optional[float] = None
    b: Optional[float] = None
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "AdcRangeState":
        d = _d(reply)
        low = _opt_int(d, "low_fullscale_mv")
        a_uv, b_nv = _opt_int(d, "adc_cal_a_uv"), _opt_int(d, "adc_cal_b_nv")
        return cls(range=str(d.get("range", "normal") or "normal"), supported=d.get("supported") is True,
                   fullscale=(_opt_int(d, "fullscale_mv") or 0) / 1000.0,
                   normal_fullscale=(_opt_int(d, "normal_fullscale_mv") or 0) / 1000.0,
                   low_fullscale=None if low is None else low / 1000.0,
                   a=None if a_uv is None or not b_nv else a_uv / 1e6,
                   b=None if not b_nv else b_nv / 1e9, raw=d)


@dataclass(frozen=True)
class AdcRangeTestPoint:
    """One point of the range self-test: the set point and what each range read, in volts."""

    set_voltage: float
    normal: float
    low: float
    ok: bool


@dataclass(frozen=True)
class AdcRangeTest:
    """The ADC range self-test (``BenchPod.adc_range_test``): the cal1 loopback read in both ranges."""

    passed: bool
    points: List[AdcRangeTestPoint] = field(default_factory=list)
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "AdcRangeTest":
        d = _d(reply)
        pts = d.get("points") if isinstance(d.get("points"), list) else []
        return cls(passed=d.get("pass") is True, points=[
            AdcRangeTestPoint(set_voltage=(_opt_int(p, "set_mv") or 0) / 1000.0,
                              normal=(_opt_int(p, "normal_mv") or 0) / 1000.0,
                              low=(_opt_int(p, "low_mv") or 0) / 1000.0, ok=p.get("ok") is True)
            for p in pts if isinstance(p, dict)], raw=d)


@dataclass(frozen=True)
class DacOutput:
    """A DC DAC output (``BenchPod.dac_output``)."""

    path: str
    #: The voltage the calibrated DAC actually produces (the nearest code to what was asked),
    #: or ``None`` when the call only routed the path.
    voltage: Optional[float]
    #: The DAC code driving it as an 8-bit level (0..255: the high byte of :attr:`code16`), or
    #: ``None`` when only routed.
    code: Optional[int]
    #: The 16-bit DAC code driving it, or ``None`` when only routed.
    code16: Optional[int] = None
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "DacOutput":
        d = _d(reply)
        code16 = _opt_int(d, "code16")
        # The firmware answers with the analog-path name (dac_5v); report the output-path name the
        # caller used (5v) so the result speaks the same vocabulary as dac_output's argument.
        path = str(d.get("path", ""))
        path = path[len("dac_"):] if path.startswith("dac_") else path
        if code16 is None or code16 < 0:   # only routed
            return cls(path=path, voltage=None, code=None, raw=d)
        uv = _opt_int(d, "uv")
        voltage = uv / 1e6 if uv is not None else (_opt_int(d, "mv") or 0) / 1000.0
        return cls(path=path, voltage=voltage, code=code16 >> 8, code16=code16, raw=d)


@dataclass(frozen=True)
class CurrentOutput:
    """The 4-20 mA output, terminal J9 (``BenchPod.current_out`` / ``current_out_range``).

    All currents are in amps: 0.004 to 0.020.
    """

    #: The current the pod now holds: the nearest DAC code to what was asked. ``None`` when the
    #: call only read the range.
    current: Optional[float]
    #: The 16-bit DAC code holding it, or ``None`` when only the range was read.
    code: Optional[int]
    #: What the output can do: the current at DAC code 0 (the live zero, a little above 4 mA)
    #: and at the top code (a little above 20 mA).
    min_current: float = 0.0
    max_current: float = 0.0
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "CurrentOutput":
        d = _d(reply)
        ua = _opt_int(d, "ua")
        return cls(current=None if ua is None else ua / 1e6, code=_opt_int(d, "code"),
                   min_current=(_opt_int(d, "min_ua") or 0) / 1e6,
                   max_current=(_opt_int(d, "max_ua") or 0) / 1e6, raw=d)


@dataclass(frozen=True)
class AdcReading:
    """A calibrated single ADC reading (``BenchPod.adc_read``)."""

    source: str
    #: Calibrated voltage at the source (``ext``: the true front-SMA voltage). To the microvolt
    #: on firmware 3.10.7 and later; whole millivolts before, which hides most of what the low
    #: range resolves.
    voltage: float
    #: The averaged raw count behind it.
    count: int
    #: Peak-to-peak spread (counts) of the averaged burst — how still the input was.
    span: int = 0
    #: This pod's own calibration offset in volts, already taken out of ``voltage``
    #: (:meth:`BenchPod.calibrate`). ``None`` when the pod reports none: every source but
    #: ``current_in``, and older firmware.
    offset: Optional[float] = None
    #: Loop current in amps on ``current_in``, the 4-20 mA input: ``voltage`` across the pod's
    #: sense resistor (249 Ω, or 100 Ω from analog module v4). ``None`` on every other source and
    #: on older firmware.
    current: Optional[float] = None
    #: The ADC input range the reading was taken in (``"normal"`` / ``"low"``) and its full scale
    #: in volts (±). ``""`` / ``None`` on firmware before 3.9.5.
    range: str = ""
    fullscale: Optional[float] = None
    #: A sample sat on an ADC rail: the input is past ``fullscale`` and ``voltage`` is only a
    #: bound. Use the normal range. ``False`` on firmware before 3.9.5.
    overrange: bool = False
    #: On ``current_in``: the resistance ``current`` was computed with, in ohms (firmware 3.10.13+).
    #: 249.0 on analog modules up to v3r4; from v4 the 100 Ω sense resistor in parallel with the
    #: ADC input divider, 99.990 in the normal range and 99.995 in the low range. ``None`` on other
    #: sources and older firmware (which is always 249 Ω).
    sense_ohms: Optional[float] = None
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "AdcReading":
        d = _d(reply)
        offset_mv = _opt_int(d, "offset_mv")
        ua = _opt_int(d, "ua")
        fs = _opt_int(d, "fullscale_mv")
        uv = _opt_int(d, "uv")   # firmware 3.10.7+: mv is rounded to a whole millivolt
        volts = uv / 1e6 if uv is not None else (_opt_int(d, "mv") or 0) / 1000.0
        return cls(source=str(d.get("source", "")), voltage=volts,
                   count=_opt_int(d, "count") or 0, span=_opt_int(d, "span") or 0,
                   offset=None if offset_mv is None else offset_mv / 1000.0,
                   current=None if ua is None else ua / 1e6, range=str(d.get("range", "") or ""),
                   fullscale=None if fs is None else fs / 1000.0, overrange=d.get("overrange") is True,
                   sense_ohms=_opt_ohms(d), raw=d)


@dataclass(frozen=True)
class DacLine:
    """DAC line or endpoint summary for a five-point bipolar curve."""

    #: ``volts = a + b * code16``: volts at code 0 and volts per 16-bit code.
    a: float
    b: float
    #: Against the built-in line: the offset in volts (at 0 V on ``12v``, at code 0 on the
    #: others) and the gain difference in ppm.
    offset: float
    gain_ppm: int
    points: int = 2

    @classmethod
    def from_reply(cls, d: Any) -> Optional["DacLine"]:
        if not isinstance(d, dict):
            return None
        return cls(a=(_opt_int(d, "a_uv") or 0) / 1e6, b=(_opt_int(d, "b_pv") or 0) / 1e12,
                   offset=(_opt_int(d, "offset_uv") or 0) / 1e6, gain_ppm=_opt_int(d, "gain_ppm") or 0,
                   points=_opt_int(d, "points") or 2)


@dataclass(frozen=True)
class AdcCompensation:
    """The ADC input's frequency response recorded on this pod. Reference only: no reading is
    scaled with it, and DC accuracy does not depend on it."""

    #: The high-frequency gain of the ADC input divider against its DC gain. 1.0 is flat.
    hf_dc_gain: float
    #: The fitted capacitance of the divider's top leg, in pF.
    c_top_pf: float

    @classmethod
    def from_reply(cls, d: Any) -> Optional["AdcCompensation"]:
        if not isinstance(d, dict) or _opt_int(d, "hf_dc_e4") is None or _opt_int(d, "c_top_ff") is None:
            return None
        return cls(hf_dc_gain=(_opt_int(d, "hf_dc_e4") or 0) / 1e4, c_top_pf=(_opt_int(d, "c_top_ff") or 0) / 1e3)


@dataclass(frozen=True)
class Calibration:
    """The pod's own calibration (``BenchPod.calibrate`` / ``calibration``).

    Every ADC source is scaled with a fit, ``volts = a + b * count``, that is built into the
    firmware and the same on every pod. A pod that calibrated itself keeps its own values on top
    of that, in flash: the ADC offset, measured on ``current_in`` (the 4-20 mA input, J8), and from
    firmware 3.9.4 the DMM-guided parts, a DAC line per output (``dac``) and an ADC gain per
    source (``adc_gain_ppm``).
    """

    source: str
    #: ``True`` when the pod has its own calibration stored for this source.
    calibrated: bool
    #: What the input read with nothing connected, in volts. It is taken out of every later
    #: reading. 0.0 when not calibrated.
    offset: float
    #: The fit the pod now uses for this source: volts at count 0, and volts per count.
    #: Unwrap the count first (``count + 65536`` when ``count < 32768``).
    a: float = 0.0
    b: float = 0.0
    #: The measurement behind a calibration just run: mean raw count, its peak-to-peak spread
    #: in counts and how many samples were averaged. ``None`` on a read or a clear.
    count: Optional[int] = None
    span: Optional[int] = None
    samples: Optional[int] = None
    #: This pod's DMM line per DAC output (``3v3``, ``5v``, ``12v``); ``None`` = the built-in
    #: line. Empty on firmware before 3.9.3.
    dac: Dict[str, Optional[DacLine]] = field(default_factory=dict)
    #: The ADC gain correction per source (``cal1``, ``cal2``, ``ext``) in ppm; ``None`` = the
    #: built-in gain. Empty on firmware before 3.9.3.
    adc_gain_ppm: Dict[str, Optional[int]] = field(default_factory=dict)
    #: ``True`` when any DMM part is stored.
    dmm: bool = False
    #: The ADC low range's gain correction in ppm (:meth:`BenchPod.calibrate_adc_gain` with
    #: ``range="low"``); ``None`` = the divider's nominal ratio, or a board without the low range.
    adc_low_gain_ppm: Optional[int] = None
    #: The ADC input's recorded frequency response; ``None`` = not measured, or firmware before 3.9.5.
    adc_comp: Optional[AdcCompensation] = None
    #: The raw zero the offset is derived from: the mean count ``current_in`` read with J8 open,
    #: unwrapped. ``None`` when not calibrated or on firmware before 3.9.4.
    zero_count: Optional[float] = None
    #: After :meth:`BenchPod.calibrate_adc_gain`: what the DAC put out at the two set points
    #: (``v1``, ``v2``), what the ADC read before the gain (``r1``, ``r2``) and the mean offset left
    #: after it (``residual``), all in volts. ``None`` otherwise.
    measured: Optional[Dict[str, float]] = None
    #: Where the calibration in use is kept (firmware 3.10.1+): ``"module"`` (also in the analog
    #: module's EEPROM, digital v3r3: it moves with the module), ``"pod"`` (only the pod's flash) or
    #: ``"none"``. ``None`` on older firmware.
    stored: Optional[str] = None
    #: The resistance a ``current_in`` voltage is turned into the loop current with, in ohms, for
    #: the range in use (firmware 3.10.13+): 249.0 on analog modules up to v3r4, from v4 99.990
    #: (normal range) or 99.995 (low range). ``None`` on older firmware, which is always 249 Ω.
    sense_ohms: Optional[float] = None
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "Calibration":
        d = _d(reply)
        dac = d.get("dac") if isinstance(d.get("dac"), dict) else {}
        gains = d.get("adc_gain_ppm") if isinstance(d.get("adc_gain_ppm"), dict) else {}
        meas = d.get("measured") if isinstance(d.get("measured"), dict) else None
        return cls(source=str(d.get("source", "")), calibrated=d.get("calibrated") is True,
                   offset=(_opt_int(d, "offset_uv") or 0) / 1e6,
                   a=(_opt_int(d, "a_uv") or 0) / 1e6, b=(_opt_int(d, "b_nv") or 0) / 1e9,
                   count=_opt_int(d, "count"), span=_opt_int(d, "span"),
                   samples=_opt_int(d, "samples"),
                   dac={str(k): DacLine.from_reply(v) for k, v in dac.items()},
                   adc_gain_ppm={str(k): _opt_int(gains, k) for k in gains},
                   dmm=d.get("dmm") is True, adc_low_gain_ppm=_opt_int(d, "adc_low_gain_ppm"),
                   adc_comp=AdcCompensation.from_reply(d.get("adc_comp")),
                   zero_count=None if _opt_int(d, "zero_count_mc") is None else _opt_int(d, "zero_count_mc") / 1000.0,
                   measured=None if meas is None else {
                       k[:-3]: (_opt_int(meas, k) or 0) / 1e6 for k in meas if k.endswith("_uv")},
                   stored=d.get("stored") if isinstance(d.get("stored"), str) else None,
                   sense_ohms=_opt_ohms(d), raw=d)


@dataclass(frozen=True)
class ModuleInfo:
    """The analog module of a two-board BenchPod (digital v3r3) and its EEPROM (``BenchPod.module``).

    The module's EEPROM holds its identity (type, hardware revision, serial number) and, from
    firmware 3.10.1, its calibration, so the calibration moves with the module.
    """

    #: A module is plugged in now.
    present: bool
    #: The module was found at boot and is the pod's analog front end.
    analog: bool
    #: The module's 5 V rail and the USB-A bridge port rail are on.
    power: bool
    bridge_power: bool
    #: The EEPROM header: ``"ok"``, ``"blank"`` (never written), ``"bad magic"``, ``"bad crc"``,
    #: ``"bad length"`` or ``"none"`` (no EEPROM answered).
    eeprom: str
    #: With ``eeprom == "ok"``: the module type (``"analog"``), hardware revision (``"3.3"``) and serial.
    type: Optional[str] = None
    rev: Optional[str] = None
    serial: Optional[str] = None
    #: The stored calibration blob's length in bytes (0 = none) and whether its CRC matched.
    cal_len: int = 0
    cal_ok: bool = False
    #: The digital board and the module use the same flat-cable DAC pinout. ``False``: the DAC is
    #: off and every command that drives it is refused
    #: (:class:`~embeddedci.benchpod.errors.DacPinoutMismatchError`, ``BP0080``); a digital v4 or
    #: later board needs analog module v4 or later. ``None`` when the pod does not report it.
    dac_pinout_ok: Optional[bool] = None
    #: The module's +5.5 V analog rail, from its regulator's power-good: ``"good"``, ``"low"`` (out
    #: of regulation), ``"off"`` (module power off) or ``"unknown"`` (a module before revision 4.0 has
    #: no power-good). ``None`` when the pod does not report it (firmware 4.0.9 and older).
    ana_5v5: Optional[str] = None
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "ModuleInfo":
        d = _d(reply)
        s = lambda k: d.get(k) if isinstance(d.get(k), str) else None  # noqa: E731
        return cls(present=d.get("present") is True, analog=d.get("analog") is True,
                   power=d.get("power") is True, bridge_power=d.get("bridge_power") is True,
                   eeprom=str(d.get("eeprom", "none")), type=s("type"), rev=s("rev"), serial=s("serial"),
                   cal_len=_opt_int(d, "cal_len") or 0, cal_ok=d.get("cal_ok") is True,
                   dac_pinout_ok=d["dac_pinout_ok"] if isinstance(d.get("dac_pinout_ok"), bool) else None,
                   ana_5v5=s("ana_5v5"), raw=d)


@dataclass(frozen=True)
class FpgaImageInfo:
    """The gateware image the iCE40 now runs (``BenchPod.fpga_image``)."""

    image: int
    #: Gateware version.
    version: int
    #: Gateware feature byte (bit 0 = control loop).
    features: int
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "FpgaImageInfo":
        d = _d(reply)
        return cls(image=_opt_int(d, "image") or 0, version=_opt_int(d, "version") or 0,
                   features=_opt_int(d, "features") or 0, raw=d)


@dataclass(frozen=True)
class LoopState:
    """A running control loop's input configuration (``BenchPod.loop_input``)."""

    source: Optional[str]
    input_code: int
    step: int
    #: The DAC code at the instant of the write (poll ``loop_probe`` for the settled value).
    output_code: int
    raw: Dict[str, Any] = _raw()

    @classmethod
    def from_reply(cls, reply: Any) -> "LoopState":
        d = _d(reply)
        return cls(source=d.get("source"), input_code=_opt_int(d, "input") or 0,
                   step=_opt_int(d, "step") or 0, output_code=_opt_int(d, "code16") or 0, raw=d)


__all__: List[str] = [
    "LaVoltage", "SupplyState", "EfuseState", "TargetStatus", "SupplyPower", "RailPower", "PowerStatus", "ResetState",
    "UsbCcStatus", "PullState", "AnalogPathState", "DacOutput", "AdcReading", "Calibration", "FpgaImageInfo",
    "LoopState",
]


@dataclass(frozen=True)
class LocalLease:
    """The pod's own lease as :meth:`BenchPod.local_lease
    <embeddedci.benchpod.BenchPod.local_lease>` reads it from the status (feature ``lease``).

    ``held`` is False when no lease is held, or when the firmware does not report one. ``mine``:
    this session holds it. The status never shows the lease id."""

    held: bool = False
    holder: str = ""
    purpose: str = ""
    left_s: Optional[int] = None
    mine: bool = False
    #: Whether the pod reported its lease at all (False on firmware without the feature).
    reported: bool = False

    @classmethod
    def from_status(cls, status: Mapping[str, Any]) -> "LocalLease":
        raw = status.get("local_lease") if isinstance(status, Mapping) else None
        if not isinstance(raw, Mapping):
            return cls()
        left = raw.get("left_s")
        return cls(held=raw.get("held") is True, holder=str(raw.get("holder") or ""),
                   purpose=str(raw.get("purpose") or ""),
                   left_s=int(left) if isinstance(left, (int, float)) and not isinstance(left, bool) else None,
                   mine=raw.get("mine") is True, reported=True)
