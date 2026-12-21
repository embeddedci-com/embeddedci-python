"""Wiring profiles — which DUT signal is on which of the pod's 14 LA channels.

The pod has no role-named pins: any DUT signal can be on any of LA1..LA14. A wiring profile writes that
mapping down once — the UART, I2C, SWD and SPI roles, the target-power supply, the LA I/O voltage and
named signals such as ``TRIGGER`` — so tests use names and defaults instead of channel numbers::

    bp = BenchPod("192.168.1.50", wiring="wiring.json")
    with bp.open_uart() as uart:              # rx, tx and baud from the profile
        ...
    bp.signal("TRIGGER").pulse(0.005)         # the LA channel the profile names TRIGGER

Profiles live on the pod (firmware with the wiring commands): up to 16 named profiles, one of them
the default, the same over LAN, USB and the cloud. Schema version 2: what a profile does not set is
undefined (that pin is not wired, no I/O voltage, no power supply). A version 1 object (or one without
a version) still means what it did: what it leaves out takes the default pins' values
(:meth:`Wiring.preset`). See :class:`Wiring`.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple, Union

from .constants import PULL_TABLE, SUPPLIES, PullHw, coerce_supply, supply_efuse, warn_efuse

_log = logging.getLogger(__name__)

PULL_CHANNELS = tuple(PULL_TABLE)

WIRING_VERSION = 2
#: The schema versions :meth:`Wiring.from_dict` reads: 1 (missing keys = the default pins) and 2.
WIRING_VERSIONS = (1, 2)
#: The default pins: what the pod assumed before profiles left nothing undefined, and what a
#: version 1 profile fills in. Not the wiring of any particular bench.
DEFAULT_PINS: Mapping[str, Any] = {
    "la_mv": 3300, "supply": "5v", "uart_rx": 5, "uart_tx": 4, "i2c_sda": 1, "i2c_scl": 2,
    "i2c_addr": "0x76", "swd_swclk": 11, "swd_swdio": 12,
}
#: Presets: complete profiles to start a new one from (:meth:`Wiring.preset`). Copied, never linked.
PRESETS: Mapping[str, Mapping[str, Any]] = {"embeddedci-default": DEFAULT_PINS}

#: Profile keys that name the LA channel of a DUT signal role.
ROLE_KEYS: Tuple[str, ...] = ("uart_rx", "uart_tx", "i2c_sda", "i2c_scl", "swd_swclk", "swd_swdio",
                              "jtag_tck", "jtag_tms", "jtag_tdi", "jtag_tdo", "jtag_trst",
                              "spi_sclk", "spi_mosi", "spi_miso", "spi_cs")
#: Role pairs that may share one LA channel: on an ARM part the JTAG TCK and TMS pins are the SWCLK
#: and SWDIO pins, so the probe wires them once.
JTAG_SHARED_ROLES: Tuple[Tuple[str, str], ...] = (("swd_swclk", "jtag_tck"), ("swd_swdio", "jtag_tms"))
#: The four pins JTAG needs (``jtag_trst`` is optional).
JTAG_REQUIRED_ROLES: Tuple[str, ...] = ("jtag_tck", "jtag_tms", "jtag_tdi", "jtag_tdo")
#: Valid :attr:`Wiring.debug_port` values (None: automatic).
DEBUG_PORTS: Tuple[str, ...] = ("swd", "jtag")
#: Valid :attr:`Signal.direction` values.
SIGNAL_DIRECTIONS: Tuple[str, ...] = ("input", "output", "open_drain", "bidir")
#: Valid :attr:`Wiring.dut_dirs` values: which way the DUT's signal goes.
DUT_DIRS: Tuple[str, ...] = ("dut_input", "dut_output", "bidir")
#: The default DUT direction of each role. ``uart_rx`` is the pod's receive line, so the DUT drives
#: it (a DUT output); ``uart_tx`` is the pod's transmit line (a DUT input).
ROLE_DUT_DIRS: Mapping[str, str] = {
    "uart_rx": "dut_output", "uart_tx": "dut_input", "i2c_sda": "bidir", "i2c_scl": "bidir",
    "swd_swclk": "dut_input", "swd_swdio": "bidir",
    # TMS is "bidir" because on an ARM part it is the SWDIO pin (see JTAG_SHARED_ROLES)
    "jtag_tck": "dut_input", "jtag_tms": "bidir", "jtag_tdi": "dut_input", "jtag_tdo": "dut_output",
    "jtag_trst": "dut_input",
    "spi_sclk": "dut_input", "spi_mosi": "dut_input", "spi_miso": "dut_output", "spi_cs": "dut_input",
}
#: The default DUT direction of a signal from its :attr:`Signal.direction` (seen from the pod): a
#: signal the pod watches (``input``) is a DUT output, one it drives (``output``) a DUT input.
SIGNAL_DUT_DIRS: Mapping[str, str] = {"input": "dut_output", "output": "dut_input",
                                      "open_drain": "bidir", "bidir": "bidir"}

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
_SIGNAL_KEYS = ("name", "la", "direction", "active_low", "description")
#: Keys other parts of the product keep in the profile; the SDK passes them through untouched.
#: ``expansion`` is the GPIO expander's object (BenchPod.expansion reads it).
_PASSTHROUGH_PREFIXES = ("loop_input_", "loop_output_", "expansion")


def _channels(las: Tuple[int, ...]) -> str:
    """``(1, 2, 3, 7, 8)`` -> ``"1..3, 7..8"``."""
    runs: List[List[int]] = []
    for la in sorted(las):
        if runs and la == runs[-1][-1] + 1:
            runs[-1].append(la)
        else:
            runs.append([la])
    return ", ".join(f"{r[0]}..{r[-1]}" if len(r) > 1 else str(r[0]) for r in runs)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _i2c_address(value: Any) -> Optional[int]:
    if _is_int(value):
        return value
    if isinstance(value, str):
        try:
            return int(value, 16) if value.lower().startswith("0x") else int(value)
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class Signal:
    """A named DUT signal on one LA channel — e.g. a trigger the pod drives or a "result ready" line
    it watches. ``direction`` describes the DUT pin as seen from the pod: ``output`` and
    ``open_drain`` are driven by the pod, ``input`` is watched, ``bidir`` is both."""

    name: str
    la: int
    direction: str = "input"
    active_low: bool = False
    description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "la": self.la, "direction": self.direction,
                "active_low": self.active_low, "description": self.description}


_MONITOR_KEYS = ("chip", "addr", "shunt_ohm", "name", "channel", "sda", "scl", "averaging",
                 "conversion_time", "max_current")
_MONITOR_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.@-]{0,31}$")
MONITORS_MAX = 8


@dataclass(frozen=True)
class MonitorSpec:
    """One external INA current monitor of a wiring profile (the ``monitors`` list): the SDK
    attaches it on connect, as ``BenchPod.expansion(chip, addr=..., shunt_ohm=..., ...)`` would, and
    ``measure_power(monitor=name)`` reads it. ``sda``/``scl`` default to the profile's
    ``i2c_sda``/``i2c_scl``; all monitors of a profile share the same two pins."""

    chip: str
    addr: int
    #: The shunt in ohms; ``None`` only for the INA260 (internal 2 mohm).
    shunt_ohm: Optional[float] = None
    #: Default ``"<chip>@0x<addr>"`` (INA3221: ``".<channel>"`` appended).
    name: Optional[str] = None
    channel: Optional[int] = None
    sda: Optional[int] = None
    scl: Optional[int] = None
    averaging: Optional[int] = None
    #: Seconds per shunt and bus conversion (the nearest the chip has).
    conversion_time: Optional[float] = None
    #: Amps: the INA219, INA228 and INA238 pick the narrowest input range that covers it.
    max_current: Optional[float] = None

    @property
    def effective_name(self) -> str:
        if self.name:
            return self.name
        chan = f".{self.channel or 1}" if self.chip == "ina3221" else ""
        return f"{self.chip}@0x{self.addr:02x}{chan}"

    def errors(self, prefix: str = "monitors[0]") -> List[str]:
        from .expansion import expansion_chip  # late: expansion imports nothing from here

        errs: List[str] = []
        try:
            chip = expansion_chip(self.chip)
            if chip.kind != "current":
                raise ValueError(f"{self.chip} is a GPIO expander")
        except ValueError:
            names = "ina226, ina228, ina238, ina219, ina260, ina3221"
            return [f"{prefix}.chip must be one of {names}, got {self.chip!r}"]
        if not _is_int(self.addr) or self.addr not in chip.addrs:
            errs.append(f"{prefix}.addr must be an integer from {chip.addrs[0]} to {chip.addrs[-1]} "
                        f"(0x{chip.addrs[0]:02x}-0x{chip.addrs[-1]:02x}) for the {chip.name}, got {self.addr!r}")
        if chip.internal_ohm:
            if self.shunt_ohm not in (None, chip.internal_ohm):
                errs.append(f"{prefix}.shunt_ohm: the {chip.name} has its own {chip.internal_ohm * 1000:g} "
                            "mohm shunt; leave it out")
        elif self.shunt_ohm is None or isinstance(self.shunt_ohm, bool) or not isinstance(
                self.shunt_ohm, (int, float)) or not 0 < self.shunt_ohm <= 1e6:
            errs.append(f"{prefix}.shunt_ohm is required: the shunt resistor in ohms (greater than 0), "
                        f"got {self.shunt_ohm!r}")
        if self.name is not None and (not isinstance(self.name, str) or not _MONITOR_NAME.match(self.name)):
            errs.append(f"{prefix}.name must start with a letter, use letters, digits and _ . @ -, be at "
                        f"most 32 characters, got {self.name!r}")
        if self.channel is not None and (not _is_int(self.channel) or not 1 <= self.channel <= chip.channels
                                         or (chip.channels == 1 and self.channel != 1)):
            errs.append(f"{prefix}.channel is 1..{chip.channels} for the {chip.name}, got {self.channel!r}")
        for key in ("sda", "scl"):
            v = getattr(self, key)
            if v is not None and (not _is_int(v) or not 1 <= v <= 14):
                errs.append(f"{prefix}.{key} must be an LA channel 1..14, got {v!r}")
        if self.sda is not None and self.sda == self.scl:
            errs.append(f"{prefix}.sda and scl must be different LA channels")
        if self.averaging is not None:
            ok = (1, 2, 4, 8, 16, 32, 64, 128) if chip.name == "ina219" else (1, 4, 16, 64, 128, 256, 512, 1024)
            if not _is_int(self.averaging) or self.averaging not in ok:
                errs.append(f"{prefix}.averaging is one of {', '.join(str(a) for a in ok)}, got {self.averaging!r}")
        if self.conversion_time is not None and (isinstance(self.conversion_time, bool) or not isinstance(
                self.conversion_time, (int, float)) or not 0 < self.conversion_time <= 0.01):
            errs.append(f"{prefix}.conversion_time is seconds, greater than 0 and at most 0.01, "
                        f"got {self.conversion_time!r}")
        if self.max_current is not None and (isinstance(self.max_current, bool) or not isinstance(
                self.max_current, (int, float)) or self.max_current <= 0):
            errs.append(f"{prefix}.max_current is amps, greater than 0, got {self.max_current!r}")
        elif self.max_current is not None and chip.shunt_max and isinstance(self.shunt_ohm, (int, float)) \
                and self.shunt_ohm > 0 and self.max_current * self.shunt_ohm > chip.shunt_max:
            errs.append(f"{prefix}.max_current {self.max_current:g} A across {self.shunt_ohm:g} ohm is "
                        f"{self.max_current * self.shunt_ohm * 1000:.1f} mV: the {chip.name} takes at most "
                        f"{chip.shunt_max * 1000:.2f} mV")
        return errs

    def to_dict(self) -> Dict[str, Any]:
        """The profile entry: only the keys that are set."""
        out: Dict[str, Any] = {"chip": self.chip, "addr": self.addr}
        for key in _MONITOR_KEYS[2:]:
            v = getattr(self, key)
            if v is not None:
                out[key] = v
        return out

    @classmethod
    def from_dict(cls, data: Any, prefix: str = "monitors[0]") -> "MonitorSpec":
        if not isinstance(data, Mapping):
            raise ValueError(f"{prefix} must be an object like "
                             '{"chip": "ina226", "addr": 64, "shunt_ohm": 10.0}')
        unknown = sorted(set(data) - set(_MONITOR_KEYS))
        if unknown:
            raise ValueError(f"{prefix}: unknown key(s) {', '.join(unknown)} (keys: {', '.join(_MONITOR_KEYS)})")
        missing = [k for k in ("chip", "addr") if k not in data]
        if missing:
            raise ValueError(f"{prefix} needs {' and '.join(missing)}")
        return cls(**{k: data[k] for k in _MONITOR_KEYS if k in data})


def _parse_monitors(value: Any) -> Tuple["MonitorSpec", ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError("monitors must be a list of objects like "
                         '{"chip": "ina226", "addr": 64, "shunt_ohm": 10.0}')
    return tuple(v if isinstance(v, MonitorSpec) else MonitorSpec.from_dict(v, f"monitors[{i}]")
                 for i, v in enumerate(value))


@dataclass(frozen=True)
class Wiring:
    """A bench's wiring profile (schema version 2). Construct it, :meth:`load` a file, or let
    :attr:`BenchPod.wiring <embeddedci.benchpod.BenchPod.wiring>` load one from the pod.

    What is not set is undefined: ``Wiring()`` wires nothing, has no I/O voltage (``la_mv`` None) and
    no power supply (``supply`` None); a call that needs one of them says so. Only plain call settings
    keep a value (``uart_baud`` 115200, ``swd_nreset`` False, ``swd_target`` auto-detect). Start from
    the default pins with ``Wiring.preset("embeddedci-default")``. Construction validates the whole profile and
    raises :class:`ValueError` listing every problem — including two roles or signals on one LA
    channel. :meth:`warnings` lists wiring that works but is risky (an I2C bus without a pod pull-up).
    """

    la_mv: Optional[int] = None
    #: The profile's target-power supply: ``"5v"`` (the pod's 5 V), ``"external"`` (your own supply)
    #: or, on BenchPod v4, ``"3v3"`` / ``"1v8"`` (the switched 3.3 V and 1.8 V outputs). Every power
    #: call that names no supply uses it. Stored under the key ``supply`` (and, for ``"5v"`` and
    #: ``"external"``, the old key ``efuse`` 1 / 2 next to it). The old names ``"internal"``, 1 and 2
    #: are accepted and become ``"5v"`` / ``"external"``. :attr:`efuse` is the deprecated view.
    supply: Optional[str] = None
    uart_rx: Optional[int] = None
    uart_tx: Optional[int] = None
    uart_baud: int = 115200
    #: The UART frame after the 8 data bits: parity ("none", "even", "odd"), then 1 or 2 stop bits.
    uart_parity: str = "none"
    uart_stop_bits: int = 1
    i2c_sda: Optional[int] = None
    i2c_scl: Optional[int] = None
    i2c_addr: Optional[str] = None
    swd_swclk: Optional[int] = None
    swd_swdio: Optional[int] = None
    swd_nreset: bool = False
    swd_target: str = ""
    #: JTAG (firmware feature ``jtag``): the four LA channels and the optional nTRST. ``jtag_tck`` may
    #: share a channel with ``swd_swclk`` and ``jtag_tms`` with ``swd_swdio``.
    jtag_tck: Optional[int] = None
    jtag_tms: Optional[int] = None
    jtag_tdi: Optional[int] = None
    jtag_tdo: Optional[int] = None
    jtag_trst: Optional[int] = None
    #: Which debug port ``flash`` uses when the call passes no pins of either kind: ``"swd"``,
    #: ``"jtag"`` or None (automatic: JTAG only when SWD is not wired or the target is JTAG only).
    debug_port: Optional[str] = None
    spi_sclk: Optional[int] = None
    spi_mosi: Optional[int] = None
    spi_miso: Optional[int] = None
    spi_cs: Optional[int] = None
    signals: Tuple[Signal, ...] = ()
    #: External INA current monitors the SDK attaches on connect (:class:`MonitorSpec`); read with
    #: ``measure_power(monitor=...)``. ``BenchPod.save_wiring()`` stores the monitors that are attached.
    monitors: Tuple[MonitorSpec, ...] = ()
    #: Profile keys owned by other features (the control loop's ``loop_input_*``), kept as they are.
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: Where this profile came from: ``"pod"``, ``"file"``, ``"server"``, ``"dict"``, ``"preset"`` or
    #: ``"undefined"``.
    source: str = field(default="undefined", compare=False)
    #: The pod profile this was loaded from (``"k66"``), "" when it did not come from the pod.
    profile_name: str = field(default="", compare=False)
    #: That profile's revision on the pod when it was loaded (0: not from the pod).
    profile_rev: int = field(default=0, compare=False)
    version: int = WIRING_VERSION
    #: The DUT direction of a role or signal where its default is wrong: role key or signal name
    #: -> ``dut_input``, ``dut_output`` or ``bidir`` (see :meth:`pin_dut_dirs`).
    dut_dirs: Mapping[str, str] = field(default_factory=dict)
    #: The pull resistors :meth:`BenchPod.power_on` switches on (the others off) before the rail
    #: goes on: a map of LA channel -> ``"up"`` or ``"down"`` (``{1: "up", 2: "up"}``), or a list
    #: of channels (``[1, 2]``), which pull their own direction (up on LA1-LA6, down on LA7/LA8 on
    #: today's boards). ``None``: the profile leaves the pull resistors as they are.
    #: :meth:`pull_directions` gives either form as the map.
    pulls: Optional[Union[Tuple[int, ...], Mapping[int, str]]] = None
    #: Reserved for compatibility. J1 pin 21 is VREF OUT only. Do not connect a DUT supply.
    vref: Optional[str] = None
    # Powered on activation and reboot. Main target power stays explicit.
    _pull_table = PULL_TABLE
    j1_3v3: bool = False
    j1_1v8: bool = False
    can_enabled: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "signals", tuple(self.signals))
        object.__setattr__(self, "monitors", _parse_monitors(self.monitors))
        if isinstance(self.vref, str) and self.vref.strip().lower() == "pod":
            object.__setattr__(self, "vref", None)
        elif isinstance(self.vref, str):
            object.__setattr__(self, "vref", self.vref.strip().lower())
        if self.supply is not None:
            try:
                object.__setattr__(self, "supply", coerce_supply(self.supply))
            except ValueError:
                pass   # _errors() reports it with the other problems
        if isinstance(self.pulls, (list, tuple)):
            pulls = tuple(self.pulls)
            if all(_is_int(x) for x in pulls):
                pulls = tuple(sorted(set(pulls)))
            object.__setattr__(self, "pulls", pulls)
        elif isinstance(self.pulls, Mapping):
            # JSON keys are strings ("1"); keep anything else as it is for validate() to name
            m = {(int(k) if isinstance(k, str) and k.strip().isdigit() else k):
                 (v.strip().lower() if isinstance(v, str) else v) for k, v in self.pulls.items()}
            object.__setattr__(self, "pulls", dict(sorted(m.items(), key=lambda kv: str(kv[0]).zfill(3))))
        if isinstance(self.dut_dirs, Mapping):
            object.__setattr__(self, "dut_dirs", dict(self.dut_dirs))
        object.__setattr__(self, "extra", dict(self.extra))
        errors = self._errors()
        if errors:
            raise ValueError("invalid wiring: " + "; ".join(errors))

    @property
    def efuse(self) -> Optional[int]:
        """Deprecated: :attr:`supply`. ``1`` for ``"5v"``, ``2`` for ``"external"``, ``None`` when
        no supply is set or it is ``"3v3"`` / ``"1v8"`` (which have no eFuse)."""
        warn_efuse("Wiring.efuse")
        return supply_efuse(self.supply) if self.supply is not None else None

    # -- construction ---------------------------------------------------------

    @classmethod
    def undefined(cls) -> "Wiring":
        """A profile with nothing wired, no I/O voltage and no power supply."""
        return cls(source="undefined")

    @classmethod
    def preset(cls, name: str = "embeddedci-default") -> "Wiring":
        """A complete profile to start from: ``"embeddedci-default"`` is the default pins, what the
        pod assumed before version 2 (UART RX on LA5 and TX on LA4, I2C SDA on LA1 and SCL on LA2,
        SWD on LA11/LA12, 3.3 V, the 5v supply). It is not the wiring of any particular bench: check
        it against yours, then save a copy under your board's name:
        ``bp.save_wiring(Wiring.preset().with_changes(uart_rx=3), name="nucleo")``."""
        try:
            values = PRESETS[name]
        except KeyError:
            raise ValueError(f"no wiring preset {name!r} (presets: {', '.join(sorted(PRESETS))})") from None
        return cls(**values, source="preset")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, source: str = "dict",
                  strict: bool = True) -> "Wiring":
        """Build a profile from its JSON object. Version 2: absent keys are undefined. Version 1, or no
        ``version`` key: absent keys take the default pins' values (:data:`DEFAULT_PINS`), as
        before version 2; the result is a version 2 profile with them written out. ``null`` pins are
        not wired. ``strict=False`` keeps unknown keys in :attr:`extra` instead of rejecting them (for
        a profile written by a newer server)."""
        if not isinstance(data, Mapping):
            raise ValueError("invalid wiring: a wiring profile must be a JSON object")
        version = data.get("version", 1)
        if not _is_int(version) or version not in WIRING_VERSIONS:
            raise ValueError(f"invalid wiring: version must be 1 or 2, got {version!r}")
        if version == 1:
            base = dict(DEFAULT_PINS)
            if "efuse" in data or "supply" in data:
                base.pop("supply", None)   # the file names its own supply
            data = {**base, **data, "version": WIRING_VERSION}
        data = dict(data)
        raw_vref = data.get("vref")
        if not strict and isinstance(raw_vref, str) and raw_vref.strip().lower() not in ("", "pod"):
            # Firmware 4.0.12 to 4.0.x accepted vref "dut" in a stored profile. It is no longer a valid
            # setting (J1 pin 21 is VREF OUT only), but a profile the pod already holds must still load:
            # drop it, and say so (saving the profile again stores it without the key).
            _log.warning("wiring profile from the pod has vref %r, which is no longer supported (J1 pin 21 "
                         "is VREF OUT only): ignoring it", raw_vref)
            del data["vref"]
        if "efuse" in data:   # the old key: 1 / 2 (or "internal" / "external"); null means not set
            raw = data.pop("efuse")
            if raw is not None:
                try:
                    legacy = coerce_supply(raw)
                    if legacy not in ("5v", "external"):
                        raise ValueError(raw)
                except ValueError:
                    raise ValueError(f"invalid wiring: efuse must be 1 (5v) or 2 (external), got {raw!r} "
                                     "(use supply for the others)") from None
                if data.get("supply") is None:
                    data["supply"] = legacy
                elif coerce_supply(data["supply"]) != legacy:
                    raise ValueError(f"invalid wiring: supply {data['supply']!r} and efuse {raw!r} name "
                                     "different supplies: give supply only")
        scalar = {f.name for f in fields(cls)} - {"signals", "monitors", "extra", "source", "dut_dirs", "profile_name", "profile_rev"}
        kwargs: Dict[str, Any] = {}
        extra: Dict[str, Any] = {}
        unknown: List[str] = []
        for key, value in data.items():
            if key in scalar:
                kwargs[key] = value
            elif key == "signals":
                kwargs["signals"] = tuple(_parse_signals(value, unknown))
            elif key == "monitors":
                kwargs["monitors"] = _parse_monitors(value)
            elif key == "dut_dirs":
                kwargs["dut_dirs"] = value
            elif key.startswith(_PASSTHROUGH_PREFIXES) or not strict:
                extra[key] = value
            else:
                unknown.append(key)
        if unknown:
            raise ValueError("invalid wiring: unknown key(s) " + ", ".join(sorted(unknown)))
        return cls(**kwargs, extra=extra, source=source)

    @classmethod
    def coerce(cls, value: Union["Wiring", Mapping[str, Any], str, Path]) -> "Wiring":
        """A profile from a :class:`Wiring`, a dict, or a path to a ``.json``/``.toml`` file."""
        if isinstance(value, Wiring):
            return value
        if isinstance(value, Mapping):
            return cls.from_dict(value)
        if isinstance(value, (str, Path)) or hasattr(value, "__fspath__"):
            return cls.load(value)  # type: ignore[arg-type]
        raise ValueError("wiring must be a Wiring, a dict or a path to a .json/.toml file, "
                         f"got {type(value).__name__}")

    @classmethod
    def load(cls, path: Union[str, Path]) -> "Wiring":
        """Read a profile from a ``.json`` or ``.toml`` file (TOML signals are ``[[signals]]`` tables)."""
        p = Path(path)
        text = p.read_text(encoding="utf-8")
        if p.suffix.lower() == ".toml":
            try:
                import tomllib  # type: ignore[import-not-found]
            except ImportError:  # Python 3.10
                try:
                    import tomli as tomllib  # type: ignore[import-not-found,no-redef]
                except ImportError:
                    raise ValueError(f"reading {p.name} needs Python 3.11+ or `pip install tomli`; "
                                     "or use a .json wiring file") from None
            data = tomllib.loads(text)
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{p.name} is not valid JSON: {exc}") from None
        return cls.from_dict(data, source="file")

    def with_changes(self, **changes: Any) -> "Wiring":
        """A copy with some fields changed (validated again). ``efuse=`` is the deprecated name of
        ``supply=``."""
        if "efuse" in changes:
            if changes.get("supply") is not None:
                raise ValueError("pass supply= or efuse=, not both (efuse is the old name of supply)")
            warn_efuse()
            old = changes.pop("efuse")
            changes["supply"] = None if old is None else coerce_supply(old)
        return replace(self, **changes)

    def to_dict(self) -> Dict[str, Any]:
        """The profile's JSON object, version 2: every key, ``null`` for what is not set."""
        out: Dict[str, Any] = {"version": self.version}
        for f in fields(self):
            if f.name in ("signals", "monitors", "extra", "source", "version", "dut_dirs", "pulls", "profile_name", "profile_rev"):
                continue
            if f.name in ("j1_3v3", "j1_1v8", "can_enabled") and getattr(self, f.name) is False:
                continue
            if f.name == "vref" and self.vref is None:
                continue   # absent = the pod supplies pin 21: older servers and pods never see the key
            out[f.name] = getattr(self, f.name)
        n = supply_efuse(self.supply) if self.supply is not None else None
        if n is not None:
            out["efuse"] = n   # the old key, for tools that read only that
        out["signals"] = [s.to_dict() for s in self.signals]
        if self.monitors:
            out["monitors"] = [m.to_dict() for m in self.monitors]
        out["dut_dirs"] = dict(self.dut_dirs)
        if isinstance(self.pulls, Mapping):
            # the list whenever every pull is its channel's own direction: every reader takes it
            dirs = self.pull_directions()
            if dirs and all(self._pull_table.get(la) and self._pull_table[la].default == d for la, d in dirs.items()):
                out["pulls"] = sorted(dirs)
            else:
                out["pulls"] = {str(la): d for la, d in self.pulls.items()}
        elif self.pulls is not None:
            out["pulls"] = list(self.pulls)
        out.update(self.extra)
        return out

    # -- lookups ----------------------------------------------------------------

    @property
    def la_voltage(self) -> Optional[float]:
        """The LA I/O-bank voltage in volts (``la_mv / 1000``), None when the profile sets none."""
        return None if self.la_mv is None else self.la_mv / 1000.0

    @property
    def i2c_address(self) -> Optional[int]:
        """``i2c_addr`` as a 7-bit integer, None when the profile sets none."""
        return None if self.i2c_addr is None else int(_i2c_address(self.i2c_addr))  # type: ignore[arg-type]

    def assignments(self) -> Iterator[Tuple[str, int]]:
        """``(role or signal name, LA channel)`` for everything wired."""
        for key in ROLE_KEYS:
            la = getattr(self, key)
            if _is_int(la):
                yield key, la
        for s in self.signals:
            if _is_int(s.la):
                yield s.name, s.la

    def pins(self) -> Dict[int, str]:
        """LA channel → the role or signal on it (unwired channels are absent)."""
        return {la: name for name, la in self.assignments()}

    def dut_dir(self, name: str) -> str:
        """The DUT direction of a role (``"uart_rx"``) or signal: its :attr:`dut_dirs` entry, else
        the default (:data:`ROLE_DUT_DIRS`, or :data:`SIGNAL_DUT_DIRS` from the signal's
        direction)."""
        key = str(name).strip()
        for k, d in self.dut_dirs.items():
            if k.lower() == key.lower():
                return d
        if key.lower() in ROLE_KEYS:
            return ROLE_DUT_DIRS[key.lower()]
        return SIGNAL_DUT_DIRS.get(self.signal(key).direction, "dut_output")

    def pin_dut_dirs(self) -> Dict[int, str]:
        """LA channel -> the DUT direction of what is wired to it (:meth:`dut_dir`), for every
        wired role and signal: ``{5: "dut_output", 4: "dut_input", 1: "bidir", ...}``. This is what
        the pod gets with ``la_dir``; unwired channels are absent."""
        return {la: self.dut_dir(name) for name, la in self.assignments()}

    def la(self, name: str) -> int:
        """The LA channel of a role (``"uart_rx"``) or a signal (``"TRIGGER"``, case-insensitive)."""
        key = str(name).strip()
        if key.lower() in ROLE_KEYS:
            la = getattr(self, key.lower())
            if la is None:
                raise ValueError(f"the wiring profile has no {key.lower()} (it is not wired)")
            return la
        return self.signal(key).la

    def signal(self, name: str) -> Signal:
        """The named :class:`Signal` (case-insensitive)."""
        for s in self.signals:
            if s.name.lower() == str(name).strip().lower():
                return s
        known = ", ".join(s.name for s in self.signals) or "none"
        raise ValueError(f"{name!r} is not a signal or role in the wiring profile (signals: {known})")

    def warnings(self) -> List[str]:
        """Wiring that is allowed but risky."""
        out: List[str] = []
        for key in ("i2c_sda", "i2c_scl"):
            la = getattr(self, key)
            if _is_int(la) and la not in self._pull_table:
                out.append(f"{key} is on LA{la}, which has no pod pull-up; the bus needs external pull-ups")
            elif _is_int(la) and self._pull_may_be(la, "down"):
                out.append(f"{key} is on LA{la}, which has a {self._pull_table[la].ohms} pull-down; keep it "
                           "disabled on an open-drain bus")
        if _is_int(self.uart_rx) and self._pull_may_be(self.uart_rx, "down"):
            out.append(f"uart_rx is on LA{self.uart_rx}, which has a pull-down; the UART idles high, "
                       "so keep the pull disabled")
        return out

    def pull_directions(self) -> Dict[int, str]:
        """The pulls :meth:`BenchPod.power_on` switches on: LA channel -> ``"up"`` / ``"down"``. A
        list of channels gives each channel's own direction; ``pulls`` None gives ``{}``."""
        if isinstance(self.pulls, Mapping):
            return {int(la): str(d) for la, d in self.pulls.items()}
        out: Dict[int, str] = {}
        for la in self.pulls or ():
            hw = self._pull_table.get(la) if _is_int(la) else None
            if hw:
                out[int(la)] = hw.default
        return out

    def _pull_may_be(self, la: int, direction: str) -> bool:
        """Does LA ``la`` pull ``direction`` with this profile, or may it (``pulls`` None)?"""
        if self.pulls is None:
            hw = self._pull_table.get(la)
            return bool(hw and direction in hw.dirs)
        return self.pull_directions().get(la) == direction

    def describe(self) -> str:
        """A readable pin table: channel, what is wired to it, its bias resistor and its DUT
        direction."""
        pins = self.pins()
        dirs = self.pin_dut_dirs()
        io = f"{self.la_voltage:g} V" if self.la_voltage is not None else "not set"
        lines = [f"LA I/O {io}, target power supply {self.supply or 'not set'}"]
        for la in range(1, 15):
            hw = self._pull_table.get(la)
            bias = f"{hw.ohms} pull-{'/'.join(hw.dirs)}" if hw else "no pull"
            line = f"LA{la:<3} {pins.get(la, '-'):<12} {bias:<16} {dirs.get(la, '')}"
            lines.append(line.rstrip())
        return "\n".join(lines + [f"warning: {w}" for w in self.warnings()])

    # -- validation -------------------------------------------------------------

    def _monitor_errors(self) -> List[str]:
        errs: List[str] = []
        if len(self.monitors) > MONITORS_MAX:
            errs.append(f"monitors has {len(self.monitors)} entries, at most {MONITORS_MAX}")
        seen_addr: Dict[Tuple[int, int], int] = {}
        seen_name: Dict[str, int] = {}
        pins: Dict[Tuple[Any, Any], int] = {}
        for i, m in enumerate(self.monitors):
            bad = m.errors(f"monitors[{i}]")
            errs += bad
            if bad:
                continue
            key = (m.addr, m.channel or 1)
            if key in seen_addr:
                errs.append(f"monitors[{i}] has the same address (and channel) as monitors[{seen_addr[key]}]")
            seen_addr.setdefault(key, i)
            low = m.effective_name.lower()
            if low in seen_name:
                errs.append(f"monitors[{i}] has the same name as monitors[{seen_name[low]}]: {m.effective_name!r}")
            seen_name.setdefault(low, i)
            sda = m.sda if m.sda is not None else self.i2c_sda
            scl = m.scl if m.scl is not None else self.i2c_scl
            pins.setdefault((sda, scl), i)
        if len(pins) > 1:
            errs.append("monitors must all use the same two I2C pins (the pod has one I2C master); "
                        "check sda and scl of each entry against i2c_sda and i2c_scl")
        return errs

    def _errors(self) -> List[str]:
        errs: List[str] = []
        errs += self._monitor_errors()
        if self.version != WIRING_VERSION:
            errs.append(f"version must be {WIRING_VERSION}, got {self.version!r}")
        if self.la_mv is not None and (not _is_int(self.la_mv) or self.la_mv not in (1800, 3300, 5000)):
            errs.append(f"la_mv must be 1800, 3300 or 5000 (5 V: digital board v4; or None: not set), "
                        f"got {self.la_mv!r}")
        if self.vref is not None:
            errs.append("vref must be omitted. J1 pin 21 is VREF OUT only. Do not connect a DUT supply.")
        if self.supply is not None and self.supply not in SUPPLIES:
            errs.append("supply (the target-power supply) must be "
                        + ", ".join(repr(x) for x in SUPPLIES) + f" (or None: not set), got {self.supply!r}")
        if not _is_int(self.uart_baud) or not 300 <= self.uart_baud <= 4_000_000:
            errs.append(f"uart_baud must be 300..4000000, got {self.uart_baud!r}")
        if self.uart_parity not in ("none", "even", "odd"):
            errs.append(f"uart_parity must be 'none', 'even' or 'odd', got {self.uart_parity!r}")
        if not _is_int(self.uart_stop_bits) or self.uart_stop_bits not in (1, 2):
            errs.append(f"uart_stop_bits must be 1 or 2, got {self.uart_stop_bits!r}")
        for key in ROLE_KEYS:
            la = getattr(self, key)
            if la is not None and not (_is_int(la) and 1 <= la <= 14):
                errs.append(f"{key} must be an LA channel 1..14 or None, got {la!r}")
        addr = _i2c_address(self.i2c_addr)
        if self.i2c_addr is not None and (addr is None or not 0x03 <= addr <= 0x77):
            errs.append(f"i2c_addr must be a 7-bit address 0x03..0x77, got {self.i2c_addr!r}")
        if self.debug_port is not None and self.debug_port not in DEBUG_PORTS:
            errs.append(f"debug_port must be 'swd' or 'jtag' (or None: automatic), got {self.debug_port!r}")
        for key in ("j1_3v3", "j1_1v8", "can_enabled"):
            if not isinstance(getattr(self, key), bool):
                errs.append(f"{key} must be true or false")
        if not isinstance(self.swd_nreset, bool):
            errs.append(f"swd_nreset must be true or false, got {self.swd_nreset!r}")
        if not isinstance(self.swd_target, str) or len(self.swd_target) > 128:
            errs.append("swd_target must be a string of at most 128 characters")
        if len(self.signals) > 14:
            errs.append(f"at most 14 signals, got {len(self.signals)}")
        seen: Dict[str, int] = {}
        for i, s in enumerate(self.signals):
            if not isinstance(s, Signal):
                errs.append(f"signals[{i}] must be a Signal")
                continue
            if not isinstance(s.name, str) or not _NAME.match(s.name):
                errs.append(f"signals[{i}].name {s.name!r} must start with a letter and use letters, "
                            "digits and _ (at most 32)")
            elif s.name.lower() in ROLE_KEYS:
                errs.append(f"signals[{i}].name {s.name!r} is a role name; pick another name")
            elif s.name.lower() in seen:
                errs.append(f"signals[{i}].name {s.name!r} is already used by signals[{seen[s.name.lower()]}]")
            else:
                seen[s.name.lower()] = i
            if not (_is_int(s.la) and 1 <= s.la <= 14):
                errs.append(f"signals[{i}].la must be an LA channel 1..14, got {s.la!r}")
            if s.direction not in SIGNAL_DIRECTIONS:
                errs.append(f"signals[{i}].direction must be one of {', '.join(SIGNAL_DIRECTIONS)}, "
                            f"got {s.direction!r}")
            if not isinstance(s.active_low, bool):
                errs.append(f"signals[{i}].active_low must be true or false")
            if not isinstance(s.description, str) or len(s.description) > 120:
                errs.append(f"signals[{i}].description must be a string of at most 120 characters")
        if isinstance(self.pulls, Mapping):
            for la, d in self.pulls.items():
                hw = self._pull_table.get(la) if _is_int(la) else None
                if not hw:
                    errs.append(f"pulls.{la}: must be an LA channel with a pull resistor "
                                f"({_channels(tuple(self._pull_table))}), got {la!r}")
                elif d not in ("up", "down"):
                    errs.append(f"pulls.{la}: must be \"up\" or \"down\", got {d!r}")
                elif d not in hw.dirs:
                    errs.append(f"pulls.{la}: LA{la} supports pull-{hw.default} only on this board")
        elif self.pulls is not None:
            if not isinstance(self.pulls, (list, tuple)):
                errs.append("pulls must be a map of LA channel -> \"up\" or \"down\" "
                            "(e.g. {\"1\": \"up\"}) or a list of channels (e.g. [1, 2])")
            else:
                for i, la in enumerate(self.pulls):
                    if not (_is_int(la) and la in tuple(self._pull_table)):
                        errs.append(f"pulls[{i}] must be an LA channel with a pull resistor "
                                    f"({_channels(tuple(self._pull_table))}), got {la!r}")
        if not isinstance(self.dut_dirs, Mapping):
            errs.append("dut_dirs must be an object of role or signal name -> direction")
        else:
            names = {s.name.lower() for s in self.signals if isinstance(s, Signal)
                     and isinstance(s.name, str)}
            for k, d in self.dut_dirs.items():
                if not isinstance(k, str) or (k.lower() not in ROLE_KEYS and k.lower() not in names):
                    errs.append(f"dut_dirs.{k}: {k!r} is not a wiring role or a signal name")
                elif d not in DUT_DIRS:
                    errs.append(f"dut_dirs.{k} must be one of {', '.join(DUT_DIRS)}, got {d!r}")
        users: Dict[int, List[str]] = {}
        for name, la in self.assignments():
            if not 1 <= la <= 14:
                continue
            others = users.setdefault(la, [])
            clash = [o for o in others
                     if (o, name) not in JTAG_SHARED_ROLES and (name, o) not in JTAG_SHARED_ROLES]
            if clash:
                errs.append(f"LA{la} is used by both {clash[0]} and {name} (move one to a free channel, "
                            "or set a role that isn't wired to None)")
            others.append(name)
        return errs


def _wiring_init_with_efuse(original: Any) -> Any:
    def __init__(self: "Wiring", *args: Any, efuse: Any = None, **kwargs: Any) -> None:
        if efuse is not None:
            if kwargs.get("supply") is not None:
                raise ValueError("pass supply= or efuse=, not both (efuse is the old name of supply)")
            warn_efuse()
            kwargs["supply"] = efuse
        original(self, *args, **kwargs)
    __init__.__doc__ = original.__doc__
    return __init__


Wiring.__init__ = _wiring_init_with_efuse(Wiring.__init__)  # type: ignore[method-assign]


def _parse_signals(value: Any, unknown: List[str]) -> List[Signal]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("invalid wiring: signals must be a list")
    out: List[Signal] = []
    for i, entry in enumerate(value):
        if isinstance(entry, Signal):
            out.append(entry)
            continue
        if not isinstance(entry, Mapping) or "name" not in entry or "la" not in entry:
            raise ValueError(f"invalid wiring: signals[{i}] needs a name and an la")
        unknown.extend(f"signals[{i}].{k}" for k in sorted(set(entry) - set(_SIGNAL_KEYS)))
        out.append(Signal(name=entry["name"], la=entry["la"],
                          direction=entry.get("direction", "input"),
                          active_low=entry.get("active_low", False),
                          description=entry.get("description", "")))
    return out


class _J1Wiring(Wiring):
    """The switchable pull network on a pod reporting j1_profiles."""
    _pull_table = {la: PullHw(("up", "down"), "up", "10k") for la in range(1, 15)}

    def _errors(self) -> List[str]:
        errs = super()._errors()
        # The firmware refuses a J1 profile with pull resistors but no I/O voltage (the pulls are
        # switched against la_mv). A profile read back from the pod is not judged: it is stored.
        if self.source != "pod" and self.la_mv is None and self.pulls:
            errs.append("pulls need la_mv: a profile for a pod with switchable J1 pulls must set the I/O "
                        "voltage (la_mv 1800, 3300 or 5000) when it lists pulls")
        return errs
