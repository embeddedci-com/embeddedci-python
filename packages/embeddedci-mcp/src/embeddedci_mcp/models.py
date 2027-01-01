"""Tool result and structured-argument models.

Every tool returns one of these, so FastMCP publishes an output schema for it and clients get
structured content. Units follow the SDK: volts, amps, seconds, hertz.
"""

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, model_serializer


class Compact(BaseModel):
    """A result model that leaves out what says nothing: a field that is null, empty, false or an empty string is
    not sent. Required fields are always sent."""

    @model_serializer(mode="wrap")
    def _drop_empty(self, handler: Any) -> Dict[str, Any]:
        out = handler(self)
        keep = {k for k, f in type(self).model_fields.items() if f.is_required()}
        aliases = {f.alias or k: k for k, f in type(self).model_fields.items()}
        for key in list(out):
            name = aliases.get(key, key)
            if name in keep:
                continue
            v = out[key]
            f = type(self).model_fields.get(name)
            if v is None or v == [] or v == {} or v == "" or v is False:
                del out[key]
        return out


# -- structured arguments --------------------------------------------------------

class FaultSpec(BaseModel):
    """A fault spliced into a replayed waveform."""

    type: Literal["flatline", "spike", "stuck"]
    start: int = Field(0, ge=0, description="First replay sample the fault covers.")
    width: int = Field(0, ge=0, description="Samples covered; 0 = to the end.")
    level: Optional[int] = Field(None, ge=0, le=65535,
                                 description="Raw DAC code to hold (default per fault type).")


class SendSpec(BaseModel):
    """One transaction capture_la runs right after it arms (gateware v55+)."""

    bus: Literal["i2c", "spi", "gpio"]
    addr: Optional[int] = Field(None, ge=0, le=127, description="i2c: 7-bit address.")
    write_hex: str = Field("", description="i2c: bytes to write, hex (up to 32).")
    read: int = Field(0, ge=0, le=32, description="i2c: bytes to read after the write.")
    tx_hex: str = Field("", description="spi: one CS frame, hex (1-32 bytes); SPI pins from the wiring.")
    spi_mode: int = Field(0, ge=0, le=3, description="spi: mode 0-3.")
    spi_hz: int = Field(1_000_000, ge=190_000, le=6_000_000, description="spi: SCK rate.")
    la: Optional[Union[int, str]] = Field(None, description="gpio: an LA channel already a GPIO output.")
    level: Optional[Literal[0, 1]] = Field(None, description="gpio: the level to set.")


class InputMapSpec(BaseModel):
    """Engineering-units input map for the control loop (gateware >= v30)."""

    mv_per_unit: float = Field(gt=0, description="Sense chain gain at the front SMA, mV per unit.")
    range_min: float = Field(description="Input value mapped to the first curve point.")
    range_max: float = Field(description="Input value mapped to the last curve point.")
    mv_at_zero: float = Field(0.0, description="Sense chain offset, mV at a value of 0.")
    trip: Optional[float] = Field(None, description="Optional trip level, same unit.")


# -- connection ------------------------------------------------------------------

class CapabilitiesInfo(BaseModel):
    board: str = ""
    board_rev: str = Field("", description="PCB revision: v2, v3, v3r2, v4 (digital board v4; firmware 4.0.x says v3r4) or unknown.")
    firmware_version: str = ""
    adc_bits: int = 0
    scope: bool = False
    analyzer: bool = False
    dac_replay: bool = False
    dac_deep_replay: bool = False
    dac_replay_max_samples: int = 0
    dac_cotrig: bool = False
    dac_control_loop: bool = False
    dac_loop_sources: bool = False
    dac_loop_input_map: bool = False
    la_pins: bool = Field(False, description="LA pin ownership and GPIO (la_pins, gpio_* tools).")
    gpio_read: bool = Field(False, description="Live pin levels read directly (else via a short capture).")
    capture_trigger: bool = Field(False, description="Triggered captures (trigger_la on the capture tools).")
    power_profile: bool = Field(False, description="Power profiles (measure_power, power_profile_start).")
    nrst_pin: bool = Field(False, description="Dedicated target-reset pin (reset_target, flash nreset).")
    usb_cc: bool = Field(False, description='USB-C CC monitoring (command {"cmd": "usb_cc"}).')
    vref_out: bool = Field(False, description=(
        "Digital board v4: J1 pin 21 is switched and measured, 5 V I/O (set_la_voltage 5.0), and every "
        "channel's pull goes up or down with a strength the pod picks."))
    calibrate: bool = Field(False, description="The pod calibrates its own ADC offset on the 4-20 mA input (calibrate, calibration).")
    current_out: bool = Field(False, description=(
        "4-20 mA output on terminal J9 (current_out, and dac_path current_out on generate and replay)."))
    can: bool = Field(False, description="Classic CAN on CAN+/CAN- (can_* tools).")
    pod_current: bool = Field(False, description="The board measures the pod's own 5 V current (power_status pod).")
    analog: Optional[bool] = Field(None, description=(
        "The board has the analog front end (ADC, DAC, 4-20 mA); false on the digital-only board, "
        "null when the firmware does not say."))
    dac_limits: bool = Field(False, description="Output limits on the DAC paths.")
    sensors: bool = Field(False, description=(
        "Sensor emulation from definitions (sensor_start and the other sensor_* tools). Without it "
        "the firmware is too old for sensor emulation."))
    flash_kb: int = Field(0, description="Internal flash of the pod's MCU in KiB (0 = not reported).")
    ota_sig: bool = Field(False, description="Firmware updates are signed and the pod checks them.")
    sig_policy: str = Field("", description="Signature policy: audit (report only) or required.")
    lan_policy: str = Field("", description=(
        "LAN policy: open, locked (config and firmware commands need the cloud or USB) or off."))
    tunnel_max_tier: bool = Field(False, description=(
        "A cloud tunnel is limited to what the server allows its user (non-admins get "
        "PermissionDeniedError for config and firmware commands)."))
    lease_state: bool = Field(False, description=(
        "The pod knows when a cloud job holds it and refuses LAN writes meanwhile (PodLeasedError)."))
    cloud_ca: bool = Field(False, description="The pod accepts a company CA for its cloud link.")
    cloud_proxy: bool = Field(False, description="The pod reaches the cloud through an HTTP proxy.")

    @classmethod
    def from_caps(cls, caps: Any) -> "CapabilitiesInfo":
        # getattr with the field default: an older embeddedci lacks the newer flags.
        return cls(**{name: getattr(caps, name, field.default)
                      for name, field in cls.model_fields.items()})


class SessionInfo(BaseModel):
    uart_open: bool = False
    can_open: bool = False
    i2c_open: bool = False
    power_profile_running: bool = Field(False, description="power_profile_start ran without power_profile_stop.")
    last_adc_capture_samples: Optional[int] = None
    last_la_capture_samples: Optional[int] = None
    idle_disconnect_after: Optional[float] = Field(
        None, description="Seconds of inactivity after which the cloud lease is released.")


class TargetPowerRail(BaseModel):
    """One target-power rail in the status summary."""

    enabled: bool = Field(description="The rail is switched on.")
    fault: Optional[bool] = Field(None, description="The eFuse tripped (3v3 and 1v8 have none).")


class StatusResult(BaseModel):
    connected: bool
    connection: Optional[str] = None
    kind: Optional[str] = Field(None, description=(
        "tcp, serial (USB console), usb_net ('usb' reached the pod's USB network adapter), "
        "discover or embeddedci (cloud)."))
    leased: bool = Field(False, description=(
        "This session holds an exclusive lease: the server's on a cloud device, or the pod's own "
        "lease on the LAN or USB network."))
    la_voltage: Optional[float] = Field(None, description="Selected LA bank voltage; null = not set.")
    capabilities: Optional[CapabilitiesInfo] = None
    session: SessionInfo = Field(default_factory=SessionInfo)
    warnings: List[str] = Field(default_factory=list)
    firmware: Dict[str, Any] = Field(default_factory=dict, description="The pod's raw status report.")
    local_lease: Optional[Dict[str, Any]] = Field(None, description=(
        "The pod's own lease (held, holder, purpose, left_s, mine), on firmware with the lease "
        "feature; null otherwise."))
    target_power: Optional[Dict[str, TargetPowerRail]] = Field(None, description=(
        "Each target-power rail by name (5v, external, and 3v3 and 1v8 on BenchPod v4) with enabled and "
        "fault. Null when the pod could not report it; power_status adds voltage and current."))
    eth_mac: Optional[str] = Field(None, description=(
        "The pod's Ethernet MAC (aa:bb:cc:dd:ee:ff), for a network that hands out addresses only to "
        "registered devices; null when not known (firmware 3.10.7 and older over the LAN)."))
    wifi_mac: Optional[str] = Field(None, description=(
        "The MAC the pod uses on Wi-Fi; null on a pod without Wi-Fi, or until the pod scanned for "
        "Wi-Fi or joined a network. Over the cloud both come from embeddedci.com's record of the pod."))
    wiring_source: Optional[str] = Field(None, description=(
        "Where this connection's wiring profile came from: server (stored on embeddedci.com, as the "
        "web UI's Wiring tab shows it), file (BENCHPOD_WIRING), dict (set_wiring) or defaults."))


class VrefOutResult(BaseModel):
    """The I/O reference (VREF OUT, J1 pin 21) on BenchPod v4: the supply the pull-ups pull to."""

    source: str = Field(description=(
        "bank (1.8 or 3.3 V) or switched 5v."))
    setting: float = Field(description="Expected voltage.")
    measured: Optional[float] = Field(None, description="What the pod measures, volts.")
    state: str = Field(description=(
        "ok; high: more than 0.2 V above its setting, a DUT signal above the I/O voltage lifts it "
        "through the pulls (tell the user to select 5 V or remove the signal); low: overloaded, or 5 V "
        "did not come up; short: shorted or held down, the pulls are off; "
        "unknown: no reading yet."))
    up: bool = Field(description="High enough for the pull resistors to work.")


class LaVoltageResult(BaseModel):
    voltage: Optional[float]
    readback: Optional[float] = None
    vref_out: Optional[VrefOutResult] = Field(None, description="BenchPod v4 only: the I/O reference (VREF OUT, J1 pin 21).")


# -- wiring profile ----------------------------------------------------------------

class WiringSignal(BaseModel):
    """A named DUT signal the profile puts on one LA channel."""

    name: str
    la: int
    direction: str = Field(description="input, output, open_drain or bidir, as seen from the pod.")
    active_low: bool = False
    description: str = ""


class WiringPin(BaseModel):
    la: int
    wired_to: Optional[str] = Field(None, description=(
        "The role (uart_rx, i2c_sda, swd_swclk, …) or signal name on this channel; null = unused."))
    pull: Optional[str] = Field(None, description="Fixed bias resistor, e.g. '4.7k up'; null on LA9-LA14.")
    dut_dir: Optional[str] = Field(None, description=(
        "Which way the DUT's signal on this channel goes (dut_input, dut_output or bidir): the "
        "role's or signal's default, or the profile's dut_dirs. The pod gets it with la_dir and "
        "refuses push-pull drivers on dut_output pins. Null when nothing is wired."))


class WiringResult(BaseModel):
    """The bench's effective wiring profile: which DUT signal is on which LA channel."""

    source: str = Field(description=(
        "Where the profile came from: pod (a profile stored on the pod), file (BENCHPOD_WIRING), dict "
        "(set_wiring, not saved), server (older firmware: the profile on embeddedci.com) or undefined "
        "(nothing is wired)."))
    version: int = 2
    profile_name: str = Field("", description=(
        "The pod profile this connection uses ('' when it came from elsewhere)."))
    profile_rev: int = Field(0, description="That profile's revision on the pod when it was loaded.")
    default_profile: Optional[str] = Field(None, description="The pod's default profile.")
    profiles: List[Dict[str, Any]] = Field(default_factory=list, description=(
        "The profiles stored on the pod: [{name, rev, bytes}]. Empty on firmware that stores none."))
    unsaved_changes: List[str] = Field(default_factory=list, description=(
        "Keys of this connection's profile that differ from the copy stored on the pod: lost on "
        "disconnect unless saved (save_wiring)."))
    hint: Optional[str] = Field(None, description="What to do next about saving, when anything.")
    autosave: bool = Field(False, description="The server saves set_wiring's profile on the pod (--wiring-autosave).")
    la_voltage: Optional[float] = Field(description=(
        "LA I/O-bank voltage the profile asks for, in volts; null when it sets none."))
    vref: Optional[str] = Field(None, description=(
        "J1 pin 21 is VREF OUT only. Do not connect a DUT supply."))
    supply: Optional[str] = Field(description=(
        "Target-power supply the tools default to: 5v, external or, on BenchPod v4, 3v3 / 1v8; "
        "null when the profile sets none (pass supply)."))
    efuse: Optional[int] = Field(None, description=(
        "Deprecated, use supply: the eFuse number behind it (1 for 5v, 2 for external); null for "
        "3v3 / 1v8 or no supply."))
    uart_baud: int
    i2c_address: Optional[int] = Field(description="The profile's I2C address (i2c_addr) as a 7-bit integer; null when unset.")
    swd_nreset: bool
    swd_target: str
    debug_port: Optional[str] = Field(None, description=(
        "The profile's debug_port: 'swd' or 'jtag' (what flash uses when the call passes no pins); "
        "null: automatic."))
    pins: List[WiringPin] = Field(description="LA1-LA14 with what is wired to each and its bias resistor.")
    signals: List[WiringSignal] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list,
                                description="Wiring that works but is risky (e.g. an I2C bus with no pull-up).")
    profile: Dict[str, Any] = Field(default_factory=dict, description="The profile as its JSON object.")
    saved: bool = Field(False, description="This call stored the profile (on the pod, or on embeddedci.com for older firmware).")
    directions: Optional[str] = Field(None, description=(
        "'sent' when the pod has the profile's pin directions (la_dir: sent on connect and by "
        "set_wiring), else 'not sent: <why>' (older firmware, or a DUT output pin driven right now)."))
    monitors: Optional[str] = Field(None, description=(
        "What attaching the profile's external INA current monitors (the profile's monitors list) did: "
        "'attached dut' or 'not attached: <why>'; null when the profile has none."))
    board_header: Optional[str] = Field(None, description=(
        "The pod's I/O header: 'j1' (2x11 pin headers, one-piece boards up to v3-r2) or 'front' "
        "(2x13 connector on the front of digital v3r3 and later); null when the pod cannot tell."))
    header_map: Optional[str] = Field(None, description=(
        "The profile on that header as text: each header pin in its physical place, then what to "
        "connect to each pin on the user's board. Show it to the user when they ask how to wire the "
        "board; both headers when board_header is null."))


# -- LA pin ownership + GPIO -------------------------------------------------------

class LaPinResult(BaseModel):
    la: int
    function: str = Field(description=(
        "What owns the channel: none (free, watched by captures), gpio, uart_rx, uart_tx, swd_clk, "
        "swd_dio, i2c_sda, i2c_scl, step, step_dir, spi_*, sensor_*, or i2cm_sda/i2cm_scl (i2c_open)."))
    gpio: Optional[str] = Field(None, description="GPIO mode when function is gpio: input, output or open_drain.")
    level: Optional[int] = Field(None, description="Commanded level of a GPIO output / open-drain channel.")
    pull: Optional[str] = Field(None, description=(
        "The way its pull resistor pulls when on: up or down; null without one (LA9-LA14 today)."))
    pull_dirs: Optional[List[str]] = Field(None, description=(
        "Every direction set_pull can pull it: [up], [down], [up, down] or []."))
    pull_ohms: Optional[str] = None
    pull_on: bool = False
    in_use: bool = Field(description="A function other than none owns the channel.")
    dir: Optional[str] = Field(None, description=(
        "The DUT signal's direction set with la_dir: dut_input, dut_output or bidir; null when unknown."))
    warnings: Optional[List[str]] = Field(None, description="Pin warnings from the pod, if any.")


class PinLevel(BaseModel):
    la: Union[int, str] = Field(description="LA channel 1-14, or an expander pin 'EXTn'.")
    level: int


class ExtPinResult(BaseModel):
    pin: str = Field(description="The expander pin, 'EXT1'..'EXTn'.")
    name: Optional[str] = Field(None, description="Its name from expansion(names=...) or the wiring profile.")
    chip_pin: str = Field(description="The pin on the chip: 'P07', 'GPB0', '2.QA'.")
    addr: Optional[int] = Field(None, description="The chip's I2C address (MCP23S17: hardware address); null in a chain.")
    mode: str = Field(description="none (unclaimed input), input, output or open_drain.")
    level: Optional[int] = Field(None, description="Commanded level of an output / open-drain pin.")
    live: Optional[int] = Field(None, description="The level read from the chip, when it was read.")


class MonitorResult(BaseModel):
    name: str = Field(description="Use it as monitor='...' in measure_power and power_profile_start ('ext' when it is the only one).")
    chip: str
    addr: int
    channel: int = Field(description="ina3221 channel 1-3; 1 for the other chips.")
    shunt_ohm: float
    averaging: int = Field(description="Conversions averaged per result.")
    cycle_s: float = Field(description="Seconds the chip takes for one new result.")
    current_a: Optional[float] = Field(None, description="Live current through the shunt, amps (signed); null with error set.")
    bus_voltage_v: Optional[float] = Field(None, description="Live voltage at the chip's bus pin (DUT side of the shunt).")
    shunt_voltage_v: Optional[float] = None
    power_w: Optional[float] = None
    overflow: Optional[bool] = Field(None, description="The shunt input is at or past the chip's range: use a smaller shunt.")
    error: Optional[str] = Field(None, description="Why the chip could not be read.")


class ExpansionResult(BaseModel):
    attached: bool
    chip: Optional[str] = None
    bus: Optional[str] = Field(None, description="i2c or spi.")
    la: Optional[Dict[str, int]] = Field(None, description=(
        "The LA channels it uses: sda/scl, or sck/mosi/miso/cs (+ load for a 74hc165)."))
    addrs: Optional[List[int]] = None
    count: Optional[int] = Field(None, description="Chips in a shift-register chain.")
    hz: Optional[int] = None
    pullups: Optional[str] = Field(None, description="pod, external, or null for SPI.")
    pins: Optional[List[ExtPinResult]] = None
    notes: Optional[List[str]] = None
    monitors: Optional[List[MonitorResult]] = Field(None, description="The attached INA current monitors, each with a live reading.")
    chips: Optional[List[str]] = Field(None, description="The chips that can be attached, when none is.")


class LaPinsResult(BaseModel):
    pins: List[LaPinResult]
    levels: Optional[List[PinLevel]] = Field(None, description=(
        "Live pin levels; null when the gateware cannot read them (no gpio_read capability)."))


class GpioPinsResult(BaseModel):
    pins: List[Union[LaPinResult, ExtPinResult]] = Field(description=(
        "The channels this call configured or released (expander pins as their EXT state)."))


class GpioWriteResult(BaseModel):
    la: List[Union[int, str]]
    level: Union[int, List[int]]


class GpioReadResult(BaseModel):
    levels: List[PinLevel]


class GpioWaitResult(BaseModel):
    la: Union[int, str]
    level: int
    reached: bool = Field(description="False means the timeout passed without the channel reaching level.")
    waited: float = Field(description="Seconds spent waiting.")


class GpioPulseResult(BaseModel):
    la: int
    count: int
    width: float = Field(description="Seconds each pulse is high (and low between pulses).")


class GpioReleaseResult(BaseModel):
    released: List[Union[int, str]] = Field(description=(
        "Channels released; empty list = every GPIO channel and every EXT pin."))


# -- power -----------------------------------------------------------------------

class PowerResult(BaseModel):
    profile: Optional[str] = Field(None, description="The wiring profile the board was powered on with.")
    la_voltage: Optional[float] = Field(None, description="The I/O voltage the profile set before power-on.")
    supply: str = Field(description="The supply switched: 5v (eFuse 1), external (eFuse 2), 3v3 (J1 pin 17) or 1v8 (J1 pin 18).")
    efuse: Optional[int] = Field(None, description="Deprecated, use supply: the eFuse number (1 or 2); null for 3v3 / 1v8.")
    on: bool
    delay: Optional[float] = None


class SupplyResult(BaseModel):
    """One target-power supply. 3v3 and 1v8 are only switched: the other fields are null for them."""

    enabled: bool
    fault: Optional[bool] = Field(None, description="The eFuse tripped (over-current or short on the supply).")
    state_valid: Optional[bool] = None
    monitor_ok: Optional[bool] = None
    bus_voltage: Optional[float] = None
    current: Optional[float] = Field(None, description="Amps.")


class InputAlertResult(BaseModel):
    limit_voltage: float = Field(description="Volts: the alert fires when the USB-C input drops below this.")
    active: bool = Field(description="The input is below the limit now.")
    events: int = Field(description="Dips below the limit since the pod booted (an overload of the input shows up as a dip too).")
    before_boot: bool = Field(description="The input was low before this boot: the last restart was likely a brown-out.")
    min_voltage: Optional[float] = Field(None, description="Volts: the lowest input read during the dips.")
    last_seconds_ago: Optional[int] = Field(None, description="Seconds since the last dip started.")


class PodPowerResult(BaseModel):
    monitor_ok: bool
    bus_voltage: float
    current: float = Field(description="Amps the pod itself draws from 5 V (the DUT's 5v supply bypasses it).")
    total_current: Optional[float] = Field(None, description="Amps: pod + DUT 5v supply, what the USB input delivers.")
    input_alert: Optional[InputAlertResult] = Field(
        None, description="Digital v4: the USB-C input undervoltage alert. Absent on other pods.")


class MonitorPowerResult(BaseModel):
    monitor_ok: bool = Field(description="The chip answered; bus_voltage and current are meaningful.")
    bus_voltage: float
    current: float = Field(description="Amps, signed.")


class HeatLimitResult(BaseModel):
    state: str = Field(description="ok or off (the pod switched external off).")
    trips: int = Field(description="How often the pod switched external off since it booted.")
    retry_seconds: int = Field(description="Seconds until external may be switched on again; 0 = now.")


class PowerStatusResult(BaseModel):
    supplies: Dict[str, SupplyResult] = Field(description=(
        "By name: 5v (eFuse 1) and external (eFuse 2) with on/off, tripped state and the current monitor; on "
        "BenchPod v4 also 3v3 and 1v8, which only have enabled."))
    internal: SupplyResult = Field(description="Deprecated, use supplies['5v'].")
    external: SupplyResult = Field(description="Deprecated, use supplies['external'].")
    pod: Optional[PodPowerResult] = Field(None, description="The pod's own draw; null on boards that don't measure it.")
    monitors: Optional[Dict[str, MonitorPowerResult]] = Field(None, description="External INA current monitors attached with expansion, by name (null when none).")
    heat_limit: Optional[HeatLimitResult] = Field(None, description=(
        "First v3 boards only: 5v and external may not both run near their limits for more than about 1 s; "
        "then the pod switches external off for 10 s. Null on other pods."))
    pod_temperature_c: Optional[int] = Field(None, description=(
        "Degrees Celsius of the pod's own processor, not of the board under test. Null on firmware before 4.2.10."))
    heat_off: Optional[bool] = Field(None, description=(
        "The pod is too hot: its supplies and outputs are off and refused (BP0128) until it has cooled down. "
        "Null on firmware before 4.2.10."))


class ResetResult(BaseModel):
    asserted: bool
    supported: bool = True


class PowerProfileResult(BaseModel):
    """A target-power supply (or an external INA monitor) profiled over time. Currents are amps,
    voltages volts, energy joules, charge coulombs, durations seconds."""

    supply: Optional[str] = Field(None, description="The supply used: 5v or external; null for a monitor profile.")
    monitor: Optional[str] = Field(None, description="The external INA monitor used (its name); null for a supply profile.")
    efuse: int = Field(description="Deprecated, use supply and monitor: the eFuse number (1 or 2), 0 for a monitor profile.")
    rate_hz: float = Field(description="Samples per second actually delivered (measured). The pod reads one sensor register per firmware pass, so this lands below what was asked for — roughly 350-450 Hz. Every sample carries its own timestamp, so the trace is exact regardless.")
    adc_rate_hz: float = Field(default=0.0, description="Conversion rate the current sensor was configured for — the ceiling, not what arrived.")
    n: int = Field(description="Raw samples the statistics cover.")
    duration: float
    avg_current: float
    min_current: float
    peak_current: float
    avg_voltage: float
    min_voltage: float
    max_voltage: float
    energy: float = Field(description="Joules, integrated over every sample.")
    charge: float = Field(description="Coulombs.")
    avg_power: float = Field(description="Watts (energy over duration).")
    fault: bool = Field(description="The eFuse tripped (over-current or short) during the profile.")
    truncated: bool = Field(description="Sampling stopped at max_duration rather than on request.")
    trace_step: float = Field(0.0, description="Seconds covered by each trace point.")
    trace_current: List[float] = Field(default_factory=list, description="Amps per trace point.")
    trace_voltage: List[float] = Field(default_factory=list, description="Volts per trace point.")


class PowerProfileStartResult(BaseModel):
    running: bool = True
    supply: Optional[str] = Field(None, description="The supply used: 5v or external; null for a monitor profile.")
    monitor: Optional[str] = Field(None, description="The external INA monitor used (its name); null for a supply profile.")
    efuse: int = Field(description="Deprecated, use supply and monitor: the eFuse number (1 or 2), 0 for a monitor profile.")
    rate_hz: float = Field(description="Sample rate asked for; the achieved rate is in the stop result.")
    max_duration: float = Field(description="Seconds after which the pod stops sampling by itself.")


# -- flash + UART ------------------------------------------------------------------

class FlashedBuild(BaseModel):
    """The uploaded build a flash used (flash with build/repo/ref)."""
    build: str
    name: str
    repo: Optional[str] = None
    ref: Optional[str] = None
    sha: Optional[str] = None


class FlashResult(BaseModel):
    ok: bool
    returncode: int
    target_unreachable: bool
    stalled: bool
    stdout_tail: str
    stderr_tail: str
    artifact: Optional[FlashedBuild] = None
    #: A warning from the pod for a pin-programmer flash (for example the data line has no pull-up
    #: on its LA channel) and its BP code; "" when there is none.
    warning: str = ""
    warning_code: str = ""


class SpiFlashInfoResult(BaseModel):
    jedec_id: str
    present: bool
    size: int
    status: int
    hz: int


class SpiFlashProgramResult(BaseModel):
    jedec_id: str
    addr: int
    length: int
    erased: int
    verified: bool
    seconds: float


class SpiFlashReadResult(BaseModel):
    addr: int
    length: int
    file: str = ""
    hex: str = ""


class I2cSessionResult(BaseModel):
    open: bool
    sda: Optional[int] = None
    scl: Optional[int] = None
    hz: Optional[int] = Field(None, description=(
        "SCL rate the pod runs; a real bus is somewhat slower (the rise time adds to each period)."))
    pullups: Optional[str] = None


class I2cTransferResult(BaseModel):
    addr: int
    ack: bool = Field(description="Every byte was acknowledged.")
    rx_hex: str = Field("", description="The bytes read.")
    nack_at: Optional[int] = Field(None, description=(
        "When ack is false: 0 = the address, 1..N = the Nth written byte, N+1 = the read address."))


class I2cScanResult(BaseModel):
    found: List[int] = Field(description="7-bit addresses that answered.")
    found_hex: List[str]


class SendResultModel(BaseModel):
    bus: str
    ack: Optional[bool] = None
    rx_hex: str = ""
    nack_at: Optional[int] = None
    la: Optional[int] = None
    level: Optional[int] = None
    error: Optional[str] = Field(None, description="Why the transfer failed; the capture still returned.")


class SpiTransferResult(BaseModel):
    rx_hex: str
    hz: int


class UartCaptureResult(BaseModel):
    text: str
    matched: bool
    bytes: int
    truncated: bool = Field(description="text keeps the start and the end when output is long.")


class UartSessionResult(BaseModel):
    open: bool
    rx: Optional[int] = None          # None with port "usb"
    tx: Optional[int] = None
    baud: Optional[int] = None
    parity: Optional[str] = None      # "none" / "even" / "odd" (open sessions)
    stop_bits: Optional[int] = None
    half_duplex: bool = False         # one wire (rx == tx)
    port: Optional[str] = Field(None, description='"usb": the board\'s USB serial port (firmware 4.0.3+). Omitted for LA pins.')
    dtr: Optional[bool] = Field(None, description="The DTR line of the USB serial port (port usb only).")
    rts: Optional[bool] = Field(None, description="The RTS line of the USB serial port (port usb only).")


class UartWriteResult(BaseModel):
    written: int


class UartReadResult(BaseModel):
    text: str = Field(description="Everything received since the previous uart_read.")
    matched: Optional[bool] = Field(None, description="Whether until_regex matched (null without one).")
    closed: bool
    overflowed: bool
    truncated: bool


# -- emulated sensors + pulls ---------------------------------------------------------

class SensorLibraryResult(BaseModel):
    version: str = Field(description="The library version the sensor tools use.")
    source: str = Field(description="bundled (shipped with the SDK), cache or download.")
    warning: str = Field("", description="Why a fallback version is used (offline, say); empty otherwise.")
    entries: List[Dict[str, str]] = Field(description="path, name, kind (i2c/spi/uart/analog/stimulus), label.")


class SensorShowResult(BaseModel):
    version: str
    path: str
    name: str
    kind: str
    label: str
    params: List[Dict[str, Any]] = Field(description="key, unit, min, max, default: what sensor_set takes.")
    yaml: str = Field(description="The definition as stored in the library.")


class TextResult(BaseModel):
    text: str


class SensorValidateResult(BaseModel):
    ok: bool
    checked: str = Field(description="header (no pod connected: header and size only) or pod (compiled on the pod).")
    name: str
    kind: str
    report: Dict[str, Any] = Field(default_factory=dict, description=(
        "The pod's compile report: params, program_bytes, bus settings."))


class SensorStarted(BaseModel):
    instance: str
    kind: str
    name: str
    params: List[Dict[str, Any]] = Field(description="key, unit, min, max, default: what sensor_set takes.")
    info: Dict[str, Any] = Field(description="The pod's compile report.")
    started: Dict[str, Any] = Field(description=(
        "The start reply: slot, image, image_loaded (the emulation FPGA image was loaded), unavailable."))


class I2cCaptureResult(BaseModel):
    transactions: int
    addresses: List[str]
    trace: str
    truncated: bool
    addressed: Optional[bool] = None
    register_value: Optional[List[int]] = None


class I2cRegsResult(BaseModel):
    start: int
    bytes: List[int]


class PullChannel(BaseModel):
    la: int
    #: What the channel does now: up, down or off.
    state: str
    #: The directions it can pull (empty: no pull resistor).
    supported: List[str]
    enabled: bool
    #: The way it pulls when on; None without a resistor.
    direction: Optional[str]
    ohms: str
    available: bool
    #: Digital v4: 10k, 2.2k or both (about 1.8k), none when off; picked from the pin's function.
    strength: Optional[str] = None
    #: Digital v4: why a pull that was set is off right now (pin21_down, dut_off, fault); the pod
    #: puts it back by itself. None when everything set is on.
    held: Optional[str] = None


class PullStatusResult(BaseModel):
    channels: List[PullChannel]


# -- analog + captures ----------------------------------------------------------------

class AnalogPathResult(BaseModel):
    path: str
    range: Optional[str] = Field(None, description=(
        "The ADC input range in use afterwards: normal or low (firmware 3.9.5+; null on older firmware)."))


class AdcRangeTestPointResult(BaseModel):
    set_voltage: float = Field(description="What the 5 V output put into the cal1 loopback, volts.")
    normal: float = Field(description="What the normal range read, volts.")
    low: float = Field(description="What the low range read, volts.")
    ok: bool


class AdcRangeTestResult(BaseModel):
    passed: bool = Field(description="Both ranges agree with the set points within 5 % + 30 mV.")
    points: List[AdcRangeTestPointResult]


class AdcRangeResult(BaseModel):
    range: str = Field(description="The ADC input range in use: normal (±32.8 V) or low (±5.46 V).")
    supported: bool = Field(description="The board has the low range (analog module v3r4 and later).")
    fullscale: float = Field(description="Full scale of the range in use, volts (±).")
    normal_fullscale: float = Field(description="Full scale of the normal range, volts (±).")
    low_fullscale: Optional[float] = Field(None, description="Full scale of the low range, volts (±); null without it.")
    test: Optional[AdcRangeTestResult] = Field(None, description="The self-test's result (test=true only).")


class DacOutputResult(BaseModel):
    path: str
    voltage: Optional[float] = Field(description="Voltage produced; null when only routing.")
    code: Optional[int] = Field(description="The DAC level as an 8-bit code (0..255); null when only routing.")
    code16: Optional[int] = Field(default=None, description=(
        "The full 16-bit DAC code (firmware 3.8.1 and later); null when only routing or on older firmware."))


class CurrentOutResult(BaseModel):
    current: Optional[float] = Field(description=(
        "Loop current now held on the 4-20 mA output, in amps; null when only the range was read."))
    code: Optional[int] = Field(description="The 16-bit DAC code holding it; null when only the range was read.")
    min_current: float = Field(description="Lowest current the output can do, in amps (its live zero, a little above 0.004).")
    max_current: float = Field(description="Highest current the output can do, in amps (about 0.0201).")


class AdcReadResult(BaseModel):
    source: str
    voltage: float
    count: int
    span: int
    offset: Optional[float] = Field(None, description=(
        "The pod's own calibration offset in volts, already taken out of voltage (current_in only)."))
    current: Optional[float] = Field(None, description=(
        "Loop current in amps on the 4-20 mA input (current_in only): 0.004 to 0.020 for a live loop."))
    sense_ohms: Optional[float] = Field(None, description=(
        "The resistance current was computed with, ohms (current_in only, firmware 3.10.13+): 249 up to "
        "analog module v3r4, about 100 from v4 (100 ohm behind a 30 mA limiter, so a loop reads at most "
        "28.5 to 31.5 mA). Null on older firmware (249)."))
    range: Optional[str] = Field(None, description=(
        "The ADC input range the reading was taken in: normal or low (firmware 3.9.5+)."))
    fullscale: Optional[float] = Field(None, description="That range's full scale, volts (±).")
    overrange: bool = Field(False, description=(
        "A sample sat on an ADC rail: the input is past fullscale and voltage is only a bound. "
        "Read again in the normal range."))


class DacLineResult(BaseModel):
    a: float = Field(description="Volts at 16-bit code 0 (volts = a + b * code16).")
    b: float = Field(description="Volts per 16-bit code.")
    offset: float = Field(description="Offset against the built-in line in volts (at 0 V on 12v, at code 0 on the others).")
    gain_ppm: int = Field(description="Gain against the built-in line, ppm.")


class CalibrationResult(BaseModel):
    source: str
    calibrated: bool = Field(description="True when the pod has its own calibration stored.")
    offset: float = Field(description="What the input read with nothing connected, in volts. Taken out of every reading.")
    a: float = Field(description="The fit the pod now uses: volts at count 0 (volts = a + b * count).")
    b: float = Field(description="Volts per count.")
    count: Optional[int] = Field(None, description="Mean raw count of the calibration measurement (only right after calibrating).")
    span: Optional[int] = Field(None, description="Its peak-to-peak spread in counts.")
    samples: Optional[int] = Field(None, description="Samples averaged.")
    dac: Dict[str, Optional[DacLineResult]] = Field(default_factory=dict, description=(
        "This pod's DMM line per DAC output (3v3, 5v, 12v); null = the built-in line. Empty before firmware 3.9.4."))
    adc_gain_ppm: Dict[str, Optional[int]] = Field(default_factory=dict, description=(
        "ADC gain correction per source (cal1, cal2, ext) in ppm; null = the built-in gain."))
    dmm: bool = Field(False, description="True when any DMM-guided part is stored.")
    adc_comp: Optional[Dict[str, float]] = Field(None, description=(
        "The ADC input's recorded frequency response: hf_dc_gain (high-frequency gain against DC, 1.0 "
        "is flat) and c_top_pf. Reference only, no reading is scaled with it. null: not measured."))
    adc_low_gain_ppm: Optional[int] = Field(None, description=(
        "The ADC low range's gain correction in ppm (analog module v3r4+); null = the nominal divider ratio."))
    zero_count: Optional[float] = Field(None, description=(
        "The raw zero the offset is derived from: the mean ADC count with J8 open, unwrapped (firmware 3.9.4+)."))
    measured: Optional[Dict[str, float]] = Field(None, description=(
        "After calibrate_adc_gain: v1, v2 (what the DAC put out), r1, r2 (what the ADC read before the gain) "
        "and residual (offset left after it), in volts."))


class AdcCaptureResult(BaseModel):
    samples: int
    sample_rate_hz: float
    duration: float
    source: Optional[str] = None
    unit: Literal["V", "A"] = Field("V", description=(
        "Unit of mean, min, max, peak_to_peak, rms, rms_ac and the envelope: volts, or amps for a "
        "capture of the 4-20 mA input (source current_in): 0.004 to 0.020 for a live loop."))
    mean: float
    min: float
    max: float
    peak_to_peak: float
    rms: float
    rms_ac: float
    dominant_frequency_hz: Optional[float] = None
    envelope_step: float = Field(description="Seconds covered by each envelope point.")
    envelope_min: List[float]
    envelope_max: List[float]
    trigger: Optional[str] = Field(None, description=(
        "The trigger that started the capture, e.g. 'LA9 rising'; null for a free-running capture. "
        "t = 0 is the trigger moment."))
    range: Optional[str] = Field(None, description=(
        "The ADC input range the capture was scaled for: normal or low (firmware 3.9.5+)."))
    oversample: int = Field(1, description="ADC conversions averaged into each sample; 1 for a plain capture.")
    clipped_samples: int = Field(0, description=(
        "Samples on an ADC rail: the input went past the range's full scale. Capture again in the normal range."))


class LaChannelSummary(BaseModel):
    la: int
    initial: int
    final: int
    edges: int
    high_fraction: float
    first_edge: Optional[float] = Field(None, description="Seconds from capture start.")
    est_frequency_hz: Optional[float] = None


class LaCaptureResult(BaseModel):
    samples: int
    sample_rate_hz: float
    duration: float
    channels: List[LaChannelSummary]
    trigger: Optional[str] = Field(None, description=(
        "The trigger that started the capture, e.g. 'LA9 rising'; null for a free-running capture. "
        "t = 0 is the trigger moment."))
    pre_samples: int = Field(0, description=(
        "Samples before the trigger (trigger_pre_samples): the trigger is at this sample index."))
    truncated: Optional[str] = Field(None, description=(
        "Above 12 MS/s only: why the capture stopped early ('busy': the signals changed too often, "
        "'memory'), so it holds fewer samples than asked; null when complete."))
    send: Optional[SendResultModel] = Field(None, description="What the capture's send did.")


class PulseStats(BaseModel):
    count: int
    min: Optional[float] = Field(None, description="Seconds.")
    max: Optional[float] = Field(None, description="Seconds.")
    mean: Optional[float] = Field(None, description="Seconds.")


class LaTimingResult(BaseModel):
    la: int
    edge: str
    edge_times: List[float] = Field(description="Edge timestamps in seconds from the capture start.")
    truncated: bool = Field(description="More edges exist than edge_times lists.")
    frequency_hz: Optional[float] = Field(None, description="From the rising edges; null with fewer than two.")
    duty_cycle: float
    high_pulses: PulseStats
    low_pulses: PulseStats
    to_la: Optional[int] = None
    delay: Optional[float] = Field(None, description=(
        "Seconds from the first `edge` on la (at or after `after`) to the next `to_edge` on to_la; "
        "null when to_la is not given or either edge is missing."))
    resolution: float = Field(description="Timestamp resolution in seconds (one sample).")


class CorrelatedCaptureResult(BaseModel):
    adc: AdcCaptureResult
    la: LaCaptureResult


class DecodeResult(BaseModel):
    protocol: str
    count: int
    items: List[str]
    truncated: bool
    text: Optional[str] = Field(None, description="UART only: the decoded bytes as text.")
    speed: Optional[str] = Field(None, description="USB only: full or low.")
    transfers: Optional[List[str]] = Field(None, description=(
        "USB only: one line per control transfer (request, status, descriptor read back)."))
    errors: Optional[int] = Field(None, description=(
        "USB, Modbus, CAN, 1-Wire, SMBus/PMBus: packets, frames or transactions with an error."))
    sof_count: Optional[int] = Field(None, description="USB only: start-of-frame packets (left out of items).")


# -- DAC ------------------------------------------------------------------------------

class GenerateResult(BaseModel):
    waveform: str
    freq_hz: float
    dac_path: str
    cotrig: bool


class StopResult(BaseModel):
    stopped: bool = True


class SensorStopResult(StopResult):
    instances: List[str] = Field(default_factory=list, description="The instances the pod stopped.")


class ReplayResult(BaseModel):
    samples: int
    sample_rate_hz: float
    dac_path: str
    deep: bool
    cotrig: bool
    switched_image: Optional[Literal["loop", "deep_replay"]] = Field(None, description=(
        "The gateware image this call switched the pod to; null when no switch was needed."))


class WaveformInfo(BaseModel):
    id: str
    name: str
    kind: str
    sample_count: int
    sample_rate_hz: float
    unit: str = Field("V", description=(
        "Unit of the stored values: V, or mA for a recording of the 4-20 mA input and for segments "
        "made for the current_out path. A mA recording replays faithfully only on current_out."))
    dac_path: Optional[str] = Field(None, description="The output path stored with it, if any.")


class WaveformList(BaseModel):
    waveforms: List[WaveformInfo]


class CloudDevice(BaseModel):
    id: str
    name: str
    online: bool = Field(description="The pod is connected to embeddedci.com right now.")
    connection: str = Field(description="Pass this to connect to drive the pod over the cloud.")
    last_active_at: Optional[str] = None
    parameters: Dict[str, str] = Field(default_factory=dict,
                                       description="What the pod last reported (firmware, board, ...).")


class CloudDeviceList(BaseModel):
    auth: Literal["api_key", "benchpod_login"] = Field(description=(
        "The credential used: BENCHPOD_API_KEY, or the `benchpod login` session."))
    devices: List[CloudDevice]


class CloudRunList(BaseModel):
    auth: Literal["api_key", "benchpod_login"]
    runs: List[Dict[str, Any]] = Field(description=(
        "Newest first: id, url, suite, dut, outcome, valid, counts, started, duration_ms, build_id, "
        "device_name, tests_ref, tests_sha, firmware, github_run_url."))
    next_before: Optional[str] = Field(None, description=(
        "More runs exist: pass this as `before` for the next page."))
    org_pods: Optional[int] = Field(None, description="How many pods the organization has.")


class CloudRun(BaseModel):
    auth: Literal["api_key", "benchpod_login"]
    summary: Dict[str, Any] = Field(description=(
        "id, url, suite, dut, outcome, counts, valid, health_reasons, pod, tests, build_id, "
        "failed_cases (id, outcome, the message's first line, whether a trace was uploaded) and "
        "measurements_out_of_limits."))
    files: List[Dict[str, Any]] = Field(default_factory=list, description=(
        "The uploaded files (name, size_bytes, expired): junit.xml, the traces of failed cases."))
    run: Optional[Dict[str, Any]] = Field(None, description="The full run.json, with full=true.")


class CloudRunCompare(BaseModel):
    auth: Literal["api_key", "benchpod_login"]
    found: bool = Field(description="False when there is no earlier run to compare with.")
    message: Optional[str] = None
    diff: Dict[str, Any] = Field(default_factory=dict, description=(
        "a (the earlier run), b (this one), comparable, reasons, flags, inputs_changed, cases "
        "(newly_failing, fixed, still_failing, new, removed, newly_skipped), measurements, slower, "
        "calls_slower, a_run (the earlier run's summary)."))


class CloudRunTrace(BaseModel):
    auth: Literal["api_key", "benchpod_login"]
    case: str
    trace: str = Field(description="The trace file's name in the run.")
    lines: List[Dict[str, Any]] = Field(description=(
        "One object per pod call: t (s since the run started), op, cmd, req, ms, ok, resp or "
        "error; long req/resp are shortened."))
    total: int
    errors: int = Field(description="Calls that failed (ok false).")
    shown: int
    truncated: bool = Field(description="More lines exist than `limit` returned.")


class RecordingResult(BaseModel):
    id: str
    name: str
    kind: str
    sample_count: int


# -- control loop ---------------------------------------------------------------------

class LoopArmResult(BaseModel):
    armed: bool
    k: int
    vmin: int
    vmax: int
    tick_div: int
    curve_points: int
    source: Optional[str]
    input_code: int
    step: int
    switched_image: Optional[Literal["loop", "deep_replay"]] = Field(None, description=(
        "The gateware image this call switched the pod to; null when no switch was needed."))


class LoopStateResult(BaseModel):
    source: Optional[str]
    input_code: int
    step: int
    output_code: int


class LoopProbeResult(BaseModel):
    i: int = Field(description="Latest raw ADC reading.")
    v: int = Field(description="DAC code driven this tick.")
    input_code: Optional[int]
    source: Optional[str]
    loop_input: int = Field(description="The value the loop indexed the curve with.")


class FpgaImageResult(BaseModel):
    image: str
    version: int
    features: int


# -- CAN ------------------------------------------------------------------------------

class CanOpenResult(BaseModel):
    open: bool
    bitrate: Optional[int] = None
    mode: Optional[str] = None
    term: Optional[bool] = None
    data_bitrate: Optional[int] = None
    fd: Optional[bool] = None


class CanFrameInfo(BaseModel):
    id: int
    id_hex: str
    data: List[int]
    ext: bool
    rtr: bool
    fd: bool = False
    brs: bool = False
    ts_ms: int


class CanReadResult(BaseModel):
    frames: List[CanFrameInfo]
    matched: Optional[bool] = None


class CanFaultSpec(BaseModel):
    """What to do to frames the pod sends (firmware can_fault): skip them or corrupt a data byte."""

    action: Literal["skip", "corrupt"] = Field(description="skip: the frame is not sent. corrupt: data byte `byte` is XORed with `xor` (the CRC stays valid).")
    byte: int = Field(0, ge=0, le=63, description="corrupt: which data byte.")
    xor: int = Field(255, ge=1, le=255, description="corrupt: the bits to flip.")
    count: Optional[int] = Field(None, ge=0, description="Apply to this many frames, then the rule is spent (0: no limit). Default: 1 for can_write, no limit for can_respond.")
    every: int = Field(1, ge=1, description="Apply to every Nth matching frame.")
    mask: Optional[int] = Field(None, ge=0, le=0x1FFFFFFF, description="Match the id on these bits only.")


class CanFaultInfo(Compact):
    action: str
    can_id: int
    ext: bool = False
    matched: Optional[int] = Field(None, description="Frames the rule matched.")
    applied: Optional[int] = Field(None, description="Frames it skipped or corrupted.")
    remaining: Optional[bool] = Field(None, description="The rule stays on the pod (until can_respond clear=true or can_close).")


class CanWriteResult(BaseModel):
    queued: bool = True
    dlc: Optional[int] = None
    fd: Optional[bool] = None
    brs: Optional[bool] = None
    fault: Optional[CanFaultInfo] = Field(None, description="With `fault`: what the rule did to this frame (applied 1 = the frame was skipped or corrupted).")


class CanRespondResult(BaseModel):
    cleared: bool = False
    rules: Optional[int] = None
    fault: Optional[CanFaultInfo] = Field(None, description="With `fault`: the rule installed for the replies.")


class CommandResult(BaseModel):
    reply: Any = None


class DeviceReply(BaseModel):
    """A firmware reply passed through unmodified (diagnostic fields vary by firmware)."""

    reply: Dict[str, Any] = Field(default_factory=dict)


class StepResult(BaseModel):
    la: int
    steps: int
    delay: float
    status: str = "started"


class LanTlsResult(BaseModel):
    """The pod's LAN API over TLS (firmware 3.9.3+)."""
    port: int = Field(description="The TLS port (8443).")
    https_only: bool = Field(description="True: plaintext 8080 is refused on Ethernet and Wi-Fi (the USB link keeps it).")
    sessions: int = Field(description="TLS connections open now (at most 2).")
    origin: str = Field("", description='"generated" (the pod made it) or "user" (installed).')
    key: str = Field("", description='The key type, e.g. "EC P-256".')
    subject: str = Field("", description="The certificate's subject.")
    san: List[str] = Field(default_factory=list, description="The certificate's DNS names.")
    not_after: str = Field("", description="Valid until (YYYY-MM-DD).")
    sha256: str = Field("", description="SHA-256 of the certificate: the value clients pin.")
    connected_over_tls: bool = Field(False, description="Whether this MCP server's connection to the pod uses TLS.")
    error: str = Field("", description="Why there is no certificate in use.")


class PairResult(BaseModel):
    """This computer on the pod's list of paired computers (firmware 4.0.1+)."""
    paired: bool = Field(description="This computer is on the pod's list: it can control the pod over Ethernet and Wi-Fi.")
    name: str = Field("", description="The name the pod lists this computer under.")
    pairing_required: bool = Field(description=(
        "Whether the pod wants computers on the network paired. False: every computer there can control it."))
    count: int = Field(description="How many computers are paired with the pod.")
    max: int = Field(description="How many it can hold.")
    computers: List[str] = Field(default_factory=list, description="The names of all paired computers.")
    connection: str = Field(description="The connection the pairing went over.")
    note: str = Field("", description="What to do next.")


class SigKeyInfo(BaseModel):
    kind: str = Field(description='"ed25519" or "lms".')
    key_id: str = Field(description="The key id (16 hex digits).")
    revoked: bool = Field(description="True: manifests signed with this key are refused.")
    in_loader: Optional[bool] = Field(None, description=(
        "Whether the running boot loader trusts this key too; null when the pod reports no loader."))


class SigLockResult(BaseModel):
    """The pod's signature locks (firmware feature sig_lock)."""
    sig_policy: str = Field(description='"pq-required" (only format 2 manifests) or "format1-allowed".')
    pq_required: bool = Field(description="True when sig_policy is pq-required.")
    keys: List[SigKeyInfo] = Field(default_factory=list, description="The signing keys this firmware trusts.")
    revoked_release_keys: List[str] = Field(default_factory=list, description="Revoked HSS release key ids.")
    warning: str = Field("", description="Set when require_pq was forced.")
    loader_version: Optional[int] = Field(None, description="The running boot loader's version; null when not reported.")


class LoaderUpdateResult(BaseModel):
    """The boot loader check or update (firmware feature loader_update)."""
    result: str = Field(description=(
        '"would-update" (check: a write would replace the loader), "done" (written, runs from the next '
        'reset), "same", or a refusal word (not-confirmed, unsigned, need-format2, bad-image, no-policy, '
        'downgrade, missing-key, low-supply, busy, no-loader).'))
    loader_version: Optional[int] = Field(None, description="The running loader's version.")
    release_loader_version: Optional[int] = Field(None, description="The loader version in this firmware's release file.")
    reason: str = Field("", description="Why not, for a refusal word.")
    sectors: Optional[int] = Field(None, description="Sectors written (after a write).")
    us: Optional[int] = Field(None, description="Microseconds the write took (after a write).")


class LogLevelResult(BaseModel):
    """The pod's console log level (firmware newer than 3.10.12)."""
    level: str = Field(description='"error", "warn", "info" (the default) or "debug". Stored on the pod.')


class RebootResult(BaseModel):
    """The pod restarted and answered again."""
    mode: str = Field(description='"soft" or "hard".')
    firmware: Optional[str] = Field(None, description="Firmware version the pod runs now.")
    la_voltage: Optional[float] = Field(None, description=(
        "The I/O voltage the pod has after the restart, from the wiring profile; null when it has none."))
    note: str = Field("", description="What the restart cleared and what to set again.")


class UsbInterfaceInfo(BaseModel):
    number: int
    alt: int
    interface_class: int = Field(description="USB interface class code (8 mass storage, 2 CDC, 254 DFU, ...).")
    class_name: str = Field(description='The pod\'s name for the class: "msc", "cdc", "cdc_data", "hid", "dfu", ...')
    subclass: int
    protocol: int
    endpoints: int


class UsbDeviceInfo(BaseModel):
    """The USB device that enumerated on the pod's host port."""
    vid: int
    pid: int
    vid_pid: str = Field(description='"16c0:0478", as lsusb writes it.')
    speed: str
    manufacturer: str = ""
    product: str = ""
    serial: str = ""
    max_power_ma: Optional[int] = Field(None, description="What the device declares it draws.")
    interfaces: List[UsbInterfaceInfo] = Field(default_factory=list)


class UsbHostResult(BaseModel):
    """The pod's USB host state."""
    mode: str = Field(description='"device" (normal), "starting", "host" or "stopping".')
    port: str = Field(description='"usb_a", "usb_c", or "none" in device mode.')
    hosting: bool
    attached: bool = Field(description="A device is enumerated now.")
    enumeration: str = Field(description='"none", "running", "done" or "stuck".')
    connected: bool = Field(description="A device's pull-up is on the port. False while the board draws power: its USB lines do not reach the pod.")
    line_speed: str = Field(description='"full", "low" (D+ and D- swapped on a full-speed board) or "none".')
    enumerations: int
    remaining_s: int = Field(description="Seconds until host mode ends by itself.")
    device: Optional[UsbDeviceInfo] = None
    note: str = ""


class DetectFindingInfo(BaseModel):
    """One thing that answered a detect probe."""
    method: str = Field(description="The probe: swd, jtag, updi, pic, c2, tpi, pdi, sbw, esp32 or usb.")
    chip: Optional[str] = Field(None, description=(
        'The part ("STM32F446"). None when only the vendor or the debug port is known; for a debug '
        "port alone it names the port."))
    vendor: Optional[str] = None
    core: Optional[str] = Field(None, description='For example "Cortex-M4".')
    id: Optional[str] = Field(None, description=(
        'The number the match rests on: the STM32 DBGMCU_IDCODE ("0x10006421"), a JTAG IDCODE, the '
        'programming-mode ID bytes, or "vid:pid" for USB.'))
    confidence: Literal["high", "medium", "low"] = Field(description=(
        "high: an exact table match. medium: vendor and core known, part not. low: only a debug "
        "port answered."))
    pins: Dict[str, Any] = Field(default_factory=dict, description=(
        'The LA channels used by role ("swclk": 11); "nrst" is the pod\'s reset pin.'))
    raw: Dict[str, Any] = Field(default_factory=dict, description="The pod's reply.")
    invasive: bool = Field(description="The probe reset the chip or drove its programming pins.")


class DetectSkipped(BaseModel):
    """A probe that was wired but not run, or got no answer."""
    method: str
    reason: str


class DetectToolResult(BaseModel):
    """What is wired to the pod. An empty findings list with skipped reasons is a normal result."""
    powered: bool = Field(description="The target's power supply is on; when false nothing was probed.")
    findings: List[DetectFindingInfo] = Field(default_factory=list)
    skipped: List[DetectSkipped] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)


class UsbFlashToolResult(BaseModel):
    """A USB flash. ok=false is a normal result: read result, phase and note."""
    ok: bool
    mode: str = Field("", description="The loader used: uf2, file, dfu, teensy, avr, samd, esp or picoboot.")
    reason: str = Field("", description="Why the server chose that loader, in words.")
    length: int = 0
    address: Optional[int] = None
    name: str = Field("", description="The drive file name (mode file).")
    protocol: str = Field("", description="avr: the bootloader found; samd: sam-ba; esp: the chip.")
    ms: int = 0
    result: str = Field("", description="The pod's outcome: ok, aborted, or what went wrong.")
    phase: str = Field("", description="Where a failed flash stopped.")
    note: str = Field("", description=(
        "After a failure: what went wrong and where. After a success with verify: what the read-back "
        "found (\"verified 4 blocks\", \"verify skipped: the board left its bootloader\")."))
    device: Optional[UsbDeviceInfo] = None


class UsbCheckToolResult(BaseModel):
    """A check of the board's own USB firmware. passed=false is a normal result: read result."""
    test: str
    ran: bool = Field(description="The check ran to its end (error is empty). False: it stopped early, see error.")
    passed: Optional[bool] = Field(None, description="The verdict. Null when the check did not end.")
    error: str = Field("", description=(
        "Why it stopped early: aborted, host_stopped, not_powered_by_efuse1, no_device, monitor_error, "
        "efuse_error, bus_busy, bus_timeout. Empty when it ran to its end."))
    phase: str = ""
    done: int = Field(0, description="Cycles done (milliseconds for power and suspend).")
    total: int = 0
    ms: int = Field(0, description="Milliseconds the check took.")
    result: Dict[str, Any] = Field(default_factory=dict, description=(
        "The numbers of the test, with the board's vid and pid. Currents in uA, times in ms. "
        "enumerate: cycles, ok, no_connect, stuck, timeout and connect_ms, descriptor_ms, mount_ms "
        "(min, avg, max). power: samples, avg_ua, min_ua, peak_ua, limit_ma, verdict "
        "(ok, avg_over, peak_over, no_limit). suspend: avg_ua, limit_ua, current, suspend_ok, resume "
        "(signaling or failed), answers, recovered_by_reset, port_reinit, reinit_ok. reset: cycles, ok, "
        "stuck, timeout, identity_changed, reenumerate_ms. replug: lengths, one {off_ms, stayed, "
        "reenumerated, failed} per dropout length."))


class UsbHidInterfaceInfo(BaseModel):
    instance: int = Field(description="The number to pass back as instance (0 or 1).")
    interface: int = Field(description="The USB interface number.")
    protocol: str = Field(description='"keyboard", "mouse" or "none".')
    descriptor_len: int = Field(description="Bytes of the report descriptor (0: the pod could not read it).")
    descriptor_hex: str = Field(description="The whole report descriptor as hex.")
    truncated: bool = False


class UsbHidReportInfo(BaseModel):
    ms: int = Field(description="Milliseconds since the capture started.")
    instance: int
    data_hex: str = Field(description="The report as hex (with several report IDs the first byte is the ID).")


class UsbHidResult(BaseModel):
    """The board's HID interfaces, the capture state or input reports, by action."""
    action: str
    attached: Optional[bool] = Field(None, description="list: a device is attached.")
    interfaces: List[UsbHidInterfaceInfo] = Field(default_factory=list, description="list: the HID interfaces.")
    capturing: Optional[bool] = Field(None, description=(
        "start, stop, read: whether the capture runs. False after a read means it ended (the board "
        "detached or host mode ended)."))
    buffered: Optional[int] = Field(None, description="start, stop: reports waiting in the pod's ring of 64.")
    dropped: Optional[int] = Field(None, description="Reports lost to a full ring since the capture started.")
    reports: List[UsbHidReportInfo] = Field(default_factory=list, description="read: the reports taken from the ring.")


class UsbNetworkResult(BaseModel):
    """The pod's USB network setting."""
    enabled: bool = Field(description="Whether the pod's USB port is also a network adapter.")
    note: str = Field("", description="What happens next, after a change.")


# -- timed sequences ----------------------------------------------------------------------

class SequenceStepRow(Compact):
    i: int = Field(description="Step number, from 0.")
    line: int = Field(description="Line in the `source` text you sent (line 1 = its first line); 0 when unknown.")
    section: str = Field(description="prepare (untimed), body (timed) or finally.")
    command: str = Field(description="The call, such as gpio.high or can.write.")
    planned_us: Optional[float] = Field(None, description="Planned start, microseconds after the body began (null for setup steps).")
    started_us: Optional[float] = Field(None, description="When the pod started the step, microseconds after the body began.")
    late_us: Optional[float] = Field(None, description="started minus planned, microseconds.")
    ok: bool = True
    level: str = Field("", description=(
        "Timing level of a body step: bounded (only an FPGA write the pod prepared before the run happens at "
        "the deadline, within 2 us) or best_effort (the whole command runs at its deadline). Empty for setup "
        "steps and for pods without timing levels."))
    resource: str = Field("", description="The pod resource the step uses (fpga, stepper, ...); empty when not reported.")
    effect_us: Optional[float] = Field(None, description="Bounded steps: when the change reached the pin, microseconds after the body began.")
    masked_us: Optional[float] = Field(None, description="Bounded steps: how long the pod kept interrupts off for the step's write, microseconds.")
    late_ns: Optional[int] = Field(None, description="Bounded steps: how late the write started, nanoseconds (late_us at a finer resolution).")
    overlapped_with: Optional[int] = Field(None, description="With allow_overlap: the step this one collides with.")
    trigger: bool = Field(False, description="True for a trigger_out step.")
    chained: bool = Field(False, description="True when the step had no sleep or at before it and the pod moved it after the previous step on its resource (planned_us is the moved time).")
    measured_us: Optional[float] = Field(None, description="Measured runs (capture): when the step's effect was seen in the capture, microseconds after the body began; null when nothing matched or the command is not on a captured pin.")
    measured_offset_us: Optional[float] = Field(None, description="Measured runs: measured_us minus planned_us, microseconds (positive: later than planned).")
    measured_width_us: Optional[float] = Field(None, description="Measured runs: a pulse's width as captured, microseconds.")
    measured_end_us: Optional[float] = Field(None, description="Measured runs: a pulse's trailing edge, or the end of a decoded SPI, I2C or UART frame, microseconds after the body began.")
    measured_ok: Optional[bool] = Field(None, description="Measured runs, frame steps: true when the decoded bytes equal the bytes sent, false when they differ, null when not decoded.")
    tol_us: Optional[float] = Field(None, description="The step's tolerance from sleep(..., tol=), microseconds.")
    iter: List[int] = Field(default_factory=list, description="Control flow: the iteration numbers of the loops around this occurrence, outermost first (empty for a step outside a loop). A step in a loop appears once per pass (the pod lists the first 128 occurrences, then each step's last).")
    after_decision: bool = Field(False, description="Control flow: the step was planned less than 20 us after a decision and the pod moved it later (planned_us is the moved time). Put a sleep(20 * us) before it.")
    after_edge: bool = Field(False, description="The step came closer to a wait's edge (or start_on's) than the reaction time (60 us; 2.06 ms for an edge wait with a timeout over 100 ms) and moved to it.")
    wait: str = Field("", description="Set on a wait entry: edge (wait_for a pin edge), poll (wait_for a condition), uart or can.")
    event_time_us: Optional[float] = Field(None, description="A met wait: when the edge or the bytes or frame were seen, microseconds after the body began (the steps after the wait are timed from it).")
    waited_us: Optional[float] = Field(None, description="A wait, or a `with deadline` entry: how long it waited, microseconds.")
    expired: Optional[bool] = Field(None, description="A `with deadline` entry: true when the deadline ran out.")
    ran_bounded: bool = Field(False, description="A hard step whose arm failed or came too late: it ran bounded, late (a timing fault with guarantee_broken).")
    guarantee_broken: bool = Field(False, description="A hard step that was off its plan by more than one FPGA clock (84 ns), deferred, collided or not applied as armed.")
    value: Any = Field(None, description="A read's value ({'value': 1.6}) or the reply of a call, per occurrence; null for other steps.")
    task: str = Field("body", description="'body', or the name of the `with task(...)` the step belongs to (see `tasks`). Its times are on the body's clock too.")
    waited_for: Optional[Dict[str, Any]] = Field(None, description="Tasks: {'task': name, 'line': N} when this step had to wait for another cursor's step because both needed the pod at once.")


class SequenceTaskRow(Compact):
    name: str = Field(description="The task's name (the `task` of its steps).")
    line: int = Field(0, description="Line of its `with task(...)` in `source`.")
    start_us: Optional[float] = Field(None, description="When it started, microseconds after the body began.")
    end_us: Optional[float] = Field(None, description="When it ended, microseconds after the body began.")
    outcome: str = Field("done", description="done (ran to its last step), cancelled (the body ended first with cancel_at_end=True, or another cursor's fault stopped it) or failed (its own fault stopped every cursor).")


class SequenceFaultRow(Compact):
    category: str = Field(description=(
        "step_error, connection, safe_state, monitor, max_duration, start_timeout, timing, capture, unsplit, expect, "
        "bus, power, wait_timeout or deadline."))
    owner: str = Field(description="bench (the pod or link) or dut (the device under test).")
    line: Optional[int] = Field(None, description="Line in `source`.")
    step: Optional[int] = None
    code: str = Field("", description="BP error code when the pod gave one.")
    message: str = ""
    action: str = Field("", description="What the fault policy did: fail, warn, ignore or retry(n).")
    monitor: Optional[int] = Field(None, description="A monitor fault: the index of the monitor in `monitors`.")
    task: str = Field("body", description="The task whose step faulted (its outcome in `tasks` is failed); 'body' for the body.")
    fix: str = Field("", description="What to do about it, when the SDK knows.")
    guarantee_broken: bool = Field(False, description="A timing fault of a hard step that broke its guarantee (fails by default).")
    max_misses_exceeded: bool = Field(False, description="A timing fault that is the miss after max_misses: the pod stopped the body for it.")


class SequenceCheckRow(Compact):
    line: int
    ok: bool
    message: str = ""


class SequenceFpgaRow(Compact):
    ppm: Optional[float] = Field(None, description="The FPGA clock against the sequence clock, parts per million (the pod corrects for it).")
    lead_min_ns: Optional[int] = Field(None, description="The least time from reaching a hard step to its edge, nanoseconds.")
    lead_min_step: Optional[int] = Field(None, description="The step with that least lead.")
    slack_ns: Optional[int] = Field(None, description="The least time left between an arm's end and its edge, nanoseconds.")
    broken: Optional[Dict[str, int]] = Field(None, description="Set only when a hard step did not hold its plan: off_plan, flags, not_applied, failed (step counts) and off_max_ns (the largest miss).")


class SequenceYieldRow(Compact):
    tick: int = 0
    mon_sleep: int = 0
    served: int = Field(0, description="Pings and sequence status or abort lines answered during the run.")
    busy: int = Field(0, description="Other commands that had to wait until the run ended.")
    busy_kind: int = Field(0, description="Kind of the last waiting command: 12 held aside, 13 more pings than one answer, 14 a command on a sync run's own connection, 15 a command other than ping.")
    serve_max_ns: Optional[int] = None


class SequenceTimingRow(Compact):
    bounded_steps: int = Field(description="How many body steps ran at the bounded level.")
    hard_steps: int = Field(0, description="How many body steps ran at the hard level (the FPGA applied frames armed before the deadline).")
    max_late_us: Optional[float] = Field(None, description="The latest start of a bounded or hard step after its planned time, microseconds.")
    max_late_step: Optional[int] = Field(None, description="The step that started latest.")
    max_masked_us: Optional[float] = Field(None, description="The longest the pod kept interrupts off for one bounded step's write, microseconds.")
    misses: Optional[int] = Field(None, description="Timing misses that count for max_misses (a bounded step late past its bound, a hard step off its plan).")
    max_misses: Optional[int] = Field(None, description="The limit that was set (from the fault policy `timing(max_misses=N)`).")
    load_pct: Optional[float] = Field(None, description="The pod's busy share of the body (masked windows, arms, posts and monitor samples), percent. High values go with late steps and slipped monitor samples.")
    monitor_us: Optional[float] = Field(None, description="CPU time the monitors used, microseconds.")
    yields: Optional[int] = None
    late_decisions: int = Field(0, description="Control flow: decisions that came late and moved the timeline (the next step kept its time from the decision).")
    late_decision_max_us: Optional[float] = None
    fpga: Optional[SequenceFpgaRow] = Field(None, description="Runs with hard steps: the FPGA clock summary; null without hard steps or when the clock sync failed (the hard steps then ran bounded).")
    yield_info: Optional[SequenceYieldRow] = Field(None, description="How the pod's own work went between steps (answers to ping and status while monitors run).")
    health: List[str] = Field(default_factory=list, description="Plain-language findings about the timing: a broken hard guarantee, misses over the limit, a high pod load, a late decision. Empty when nothing stands out.")


class SequenceTriggerOut(Compact):
    la: Optional[int] = Field(None, description="The LA channel the pulse went to.")
    issued_us: Optional[float] = Field(None, description="When the write started, microseconds from t0 (negative: before).")
    effect_us: Optional[float] = Field(None, description="When the pulse reached the pin, microseconds from t0 (negative: before).")
    late_ns: Optional[int] = None
    ok: bool = True
    with_step: Optional[int] = Field(None, description="Set when the pulse rode in this step's write (the first bounded step was too close to t0).")


class SequenceCaptureRow(Compact):
    la_channels: List[int] = Field(default_factory=list, description="The LA channels the run asked about (the pod records all 14).")
    la_rate_hz: Optional[float] = None
    la_samples: int = 0
    la_t0_sample: Optional[float] = Field(None, description="The LA sample index that lines up with t0.")
    adc_rate_hz: Optional[float] = None
    adc_samples: int = 0
    adc_source: str = ""
    pre_us: Optional[float] = Field(None, description="How long before t0 the capture started.")
    post_us: Optional[float] = Field(None, description="How long after the body's last step it went on.")
    t0_uncertainty_ns: Optional[float] = Field(None, description="How well the pod places t0 in the samples, nanoseconds.")
    truncated: bool = Field(False, description="The capture holds less than its window (the sample memory ran out); error says why.")
    error: Optional[Dict[str, Any]] = Field(None, description="The pod's capture error {reason, message}, or null.")
    read_error: str = Field("", description="Why the samples could not be read back, when they could not.")
    step: Optional[int] = Field(None, description="A capture step (bp.capture in the body): its step number; null for the run's capture option.")
    window_us: Optional[List[float]] = Field(None, description="A capture step: the window it kept, [from, to] microseconds after t0.")
    trigger: Optional[Dict[str, Any]] = Field(None, description="A capture step with a trigger: {kind, la, timeout_us, triggered, exact, t_us (the edge, after t0), sample}.")


TIMELINE_CALLS = ("gpio.high", "gpio.low", "gpio.set", "gpio.pulse", "gpio.release", "power_on",
                  "power_off", "can.write", "dac_output", "dac_stop", "current_out", "adc_read", "reset_target")


class TimelineItemSpec(BaseModel):
    """One command of a timeline: what to run and when."""

    call: Literal["gpio.high", "gpio.low", "gpio.set", "gpio.pulse", "gpio.release", "power_on",
                  "power_off", "can.write", "dac_output", "dac_stop", "current_out", "adc_read",
                  "reset_target"] = Field(description=(
        "The command. Args: gpio.high/low/release {pin}, gpio.set {pin, level}, gpio.pulse {pin, width_s, "
        "count}, power_on/power_off {supply}, can.write {id, data, ext}, dac_output {path, volts}, dac_stop {}, "
        "current_out {current_a}, adc_read {source}, reset_target {pulse_s}. A pin is 1-14, 'LA5' or a wiring name."))
    args: Dict[str, Any] = Field(default_factory=dict)
    at_s: Optional[float] = Field(None, ge=0, description="Run at this time, seconds after the first item (not before the previous item). Not for the first item.")
    after_s: Optional[float] = Field(None, ge=0, description="Run this long after the previous item. Give at_s or after_s, not both; neither: right after the previous item. Not for the first item.")


class SequenceCheckSpec(BaseModel):
    """One check evaluated on the capture after the run (times in seconds, signals as wiring names or LA numbers)."""
    check: Literal["assert_timing", "stays_in", "settles_within", "responds_within", "cycle_time"] = Field(description=(
        "assert_timing: every measured step within `tol` seconds of its plan (default 100 us). "
        "stays_in: `signal` stays between `lo` and `hi` for at least `strictness` of the samples in `during`. "
        "settles_within: `signal` is within `target` +- `tol` within `within` seconds after `after`, and stays there. "
        "responds_within: a digital `signal` has an `edge` within `within` seconds after `after`. "
        "cycle_time: the periods between rising edges of a digital `signal` are `period` +- `tol` in `during`."))
    signal: Optional[Union[int, str]] = Field(None, description="A wiring name or LA number (digital, from the LA), or 'ext' (analog, from the ADC; the run needs capture with adc).")
    tol: Optional[float] = Field(None, description="assert_timing and cycle_time: seconds. settles_within: the signal's unit (volts for the ADC).")
    lo: Optional[float] = Field(None, description="stays_in: lower limit (volts for the ADC, 0 or 1 for a digital line).")
    hi: Optional[float] = Field(None, description="stays_in: upper limit.")
    during: Optional[List[float]] = Field(None, description="[start, stop] seconds after t0 (stays_in, cycle_time); default the whole capture.")
    strictness: float = Field(1.0, ge=0, le=1, description="stays_in: the fraction of samples that must be inside (0.99).")
    target: Optional[float] = Field(None, description="settles_within: the level to settle at.")
    within: Optional[float] = Field(None, description="settles_within, responds_within: seconds after `after`.")
    after: Optional[Union[float, Dict[str, Union[int, str, List[int]]]]] = Field(None, description=(
        "A time in seconds after t0, or a step: {'step': 4} (a step index), {'step': 'power_on'} (the first step of that call) "
        "or {'line': 12} (the first step on that line of `source`); add 'iter' for a step inside a loop: {'step': 4, 'iter': 2} "
        "(the pass in that loop) or {'line': 12, 'iter': [1, 0]} (one number per loop around it, outermost first). Default t0."))
    edge: Optional[Literal["rising", "falling"]] = Field(None, description="responds_within: the edge direction.")
    period: Optional[float] = Field(None, description="cycle_time: the expected period, seconds.")


class SequenceCheckOutcome(Compact):
    check: str
    signal: str = ""
    status: Literal["passed", "failed", "inconclusive"] = Field(description="inconclusive: the capture did not hold what the check needed (no capture, a failed capture, a window outside it).")
    measured: Optional[float] = Field(None, description="The measured value: a fraction in the window, a settling or response time in seconds, the worst period error or the worst step deviation.")
    expected: str = ""
    message: str = ""
    at_us: Optional[float] = Field(None, description="Where it failed, microseconds after t0.")


class SequenceMonitorRow(Compact):
    m: int = Field(description="Monitor index.")
    name: Optional[str] = None
    line: int = 0
    every_us: Optional[float] = Field(None, description="Sample period, microseconds.")
    on_fail: str = Field("fault", description="fault (the body goes on, the test fails), abort (the body stops, finally runs) or safe_state (the body stops, safe_state then finally).")
    confirm: int = 1
    samples: int = 0
    violations: int = 0
    read_errors: int = 0
    first_violation_us: Optional[float] = Field(None, description="When the first sample failed, microseconds after the body began.")
    first_value: List[float] = Field(default_factory=list, description="The values the first failing sample read (GPIO 0 or 1, ADC volts).")
    min: List[float] = Field(default_factory=list)
    max: List[float] = Field(default_factory=list)
    max_gap_us: Optional[float] = Field(None, description="The longest gap between two samples (over twice `every` is a timing warning).")
    slipped: int = Field(0, description="Samples that ran late because a timed step was due: they run right after it.")
    max_slip_us: Optional[float] = None
    tripped: bool = Field(False, description="The monitor acted on on_fail.")
    reaction_us: Optional[float] = Field(None, description="From the failing sample to the first effect of its action, microseconds.")


class SequenceSafeStateRow(Compact):
    reason: str = Field(description="Why the run tripped: monitor, link, abort, timeout, max_duration, max_misses or fault (safe_state_on='any_fault').")
    monitor: Optional[int] = Field(None, description="The monitor that tripped (index in `monitors`).")
    trigger_us: Optional[float] = Field(None, description="When the trip happened, microseconds after the body began.")
    first_effect_us: Optional[float] = Field(None, description="When the first safe_state step took effect.")
    reaction_us: Optional[float] = Field(None, description="Trip to first effect, microseconds (about 44 for a GPIO monitor).")
    ok: bool = Field(True, description="False when a safe_state step failed (a safe_state fault, owner bench; the other steps still ran).")
    failed_steps: int = 0
    ignored: int = Field(0, description="Second trips during safe_state or finally: counted only.")


class SequenceLinkRow(Compact):
    timeout_s: Optional[float] = Field(None, description="The heartbeat (link_timeout) the run had; null when off.")
    last_seen_us: Optional[float] = None
    lost: Optional[str] = Field(None, description="null (the link held), closed (the connection closed) or timeout (no command within link_timeout).")
    lost_at_us: Optional[float] = None


class SequenceMaxDurationRow(Compact):
    i: int = Field(description="The step that set the output.")
    line: int = 0
    output: str = Field("", description="LA13 (a pin), dac:cal1, rail:5v or current_out.")
    limit_us: Optional[float] = None
    set_us: Optional[float] = None
    reset_us: Optional[float] = Field(None, description="When the pod put the output back (at expiry, or at the run's end).")
    late_us: Optional[float] = Field(None, description="Expiry to the reset, microseconds.")
    expired: bool = Field(False, description="The output was held past its limit (a max_duration fault, and the run tripped).")
    at_run_end: bool = Field(False, description="The output was still timed when the run ended and was put back.")
    reset_ok: bool = True


class SequenceStepStats(BaseModel):
    i: int
    count: int
    faults: int = 0
    late_min_us: Optional[float] = None
    late_max_us: Optional[float] = None
    late_mean_us: Optional[float] = None


class SequenceStartOn(Compact):
    la: Optional[int] = None
    edge: str = "rising"
    timeout_s: Optional[float] = None
    seen: bool = False
    waited_us: Optional[float] = None


class SequencePrintRow(Compact):
    line: int = Field(description="Line of the print() or log() in `source` (inside a called function: that function's line).")
    t_us: float = Field(description="Microseconds since the body's start (in setup and finally: since the section's start).")
    text: str
    sec: str = Field("body", description="setup, body, finally or task.")
    task: Optional[int] = Field(None, description="The task's number (from 1) when sec is task.")


class SequenceRunResult(Compact):
    summary: str = Field("", description="Read this first: 'PASSED: 20 steps (20 bounded), worst late 3 us (line 3), 0 faults, 4 ms', or 'FAILED (device): the fault with its line and what to do', then tasks, safe_state, monitors and timing problems.")
    verdict: str = Field(description="passed, failed (a DUT fault), error (a bench fault) or inconclusive.")
    status: str = Field(description="done, failed, aborted or refused.")
    verdict_reason: str = Field("", description="Why the verdict is inconclusive (empty otherwise).")
    value: Any = Field(None, description="What the function returned.")
    worst_late_us: Optional[float] = Field(None, description="Largest lateness of any timed step, microseconds.")
    worst_late_line: Optional[int] = Field(None, description="Line of that step.")
    faults: List[SequenceFaultRow] = Field(default_factory=list, description="Every fault, with the line, what the policy did and what to do about it.")
    program_checks: List[SequenceCheckRow] = Field(default_factory=list, description="The check() calls and asserts of the program (the checks you pass in `capture_checks` come back in `capture_checks`).")
    prints: List[SequencePrintRow] = Field(default_factory=list, description="The lines print(...) / log(...) wrote while the program ran, in order, with their time (pod firmware with sequence_print). Empty when nothing printed.")
    prints_dropped: int = Field(0, description="Lines past the 64 the pod keeps (or with no room in its reply).")
    table: str = Field("", description="All steps as a text table (times in ns, us or ms), with notes for waits, deadlines, monitors, safe_state, link and max_duration.")
    steps: List[SequenceStepRow] = Field(default_factory=list, description="The steps in detail: only the ones that need a look (a fault, a failed step, late past its level's bound, a wait or a task wait) unless you asked for steps='all'. `steps_listed` says which.")
    steps_listed: str = Field("problems", description="problems, all or none: which steps are in `steps`. The table lists every step.")
    timing: Optional[SequenceTimingRow] = Field(None, description="Summary of the bounded and hard steps, the pod load, misses and the FPGA clock; null when the pod reports none.")
    trigger_out: Optional[SequenceTriggerOut] = Field(None, description="The trigger_out option's pulse; null without the option.")
    mark_steps: Optional[int] = Field(None, description="The LA channel the mark_steps option toggled; null without the option.")
    capture: Optional[SequenceCaptureRow] = Field(None, description="Measured runs: what the capture holds; null without the capture argument.")
    capture_checks: List[SequenceCheckOutcome] = Field(default_factory=list, description="The `capture_checks` you asked for, evaluated on the capture. A failed one is also a fault and sets the verdict.")
    monitors: List[SequenceMonitorRow] = Field(default_factory=list, description="Safety: one entry per monitor() of the program.")
    safe_state: Optional[SequenceSafeStateRow] = Field(None, description="Safety: set when the run tripped (the body stopped, `with safe_state():` and finally ran).")
    link: Optional[SequenceLinkRow] = Field(None, description="Safety: the link heartbeat of the run; `lost` says when the connection closed or went silent.")
    max_duration: List[SequenceMaxDurationRow] = Field(default_factory=list, description="Safety: one entry per output with a max_duration.")
    tasks: List[SequenceTaskRow] = Field(default_factory=list, description="One entry per `with task(...)` of the program, in source order, with how it ended.")
    t0_source: str = Field("timer", description="timer, or start_on (t0 is the external edge).")
    start_on: Optional[SequenceStartOn] = None
    steps_truncated: Optional[Dict[str, Any]] = Field(None, description="Control flow: the pod listed its first 128 step occurrences; `dropped` were not listed and per_step has the counts and lateness of every step that ran more than once. Faults and checks cover every occurrence.")
    timeline: Optional[Dict[str, Any]] = Field(None, description="run_timeline only: items sent, lead_s, late_arrivals (commands that reached the pod after their time) and clock_drift_ppm.")
    reads: List[Dict[str, Any]] = Field(default_factory=list, description="run_timeline only: the values of adc_read items, in order ({item, call, value}).")
    fault_sets: List[Dict[str, Any]] = Field(default_factory=list, description="One entry per `with fault_set(...)`: name, line, switches (on, source step/when/until/duration/end, t_us, took_us; edge, level, deferred for an edge), switch_count, noop.")
    stimuli: List[Dict[str, Any]] = Field(default_factory=list, description="One entry per stimulus(): target, name, line, start_us, duration_us, ticks, late_ticks, stopped, last; dac for a DAC output (rate_hz, samples).")
    sensor_tick: Optional[Dict[str, Any]] = Field(None, description="The tick that stepped sensor stimuli: tick_hz, ticks, slipped, max_slip_us, max_us, planned_us, errors.")
    attempts: int = Field(1, description="Runs made (more than 1 when a retry policy ran it again).")
    run_id: int = 0
    warnings: List[str] = Field(default_factory=list, description="Fault-policy warnings (action warn, retried attempts).")


class SequencePlanStep(Compact):
    i: int
    line: int
    section: str
    command: str
    planned_us: Optional[float] = None
    request: Dict[str, Any] = Field(default_factory=dict, description="The JSON command the pod will send for the step.")
    refusal: str = ""
    level: str = Field("", description="The timing level the step runs at by its command: bounded or best_effort (the pod can downgrade a bounded step when its pin's state is unknown before the run). Empty for setup and finally steps.")
    resource: str = ""
    effect_us: Optional[float] = Field(None, description="Bounded steps: when the change reaches the pin, microseconds after the body began.")
    overlapped_with: Optional[int] = Field(None, description="With allow_overlap: the step this one collides with.")
    chained: bool = Field(False, description="True when the step was moved after the previous one (no sleep or at before it); planned_us is the moved time.")
    loops: int = Field(0, description="Control flow: how many loops are around the step. A looped step is one entry, at the time of its first pass.")
    after_edge: bool = Field(False, description="Planned closer to a wait's edge than the reaction time and moved to it.")
    after_decision: bool = Field(False, description="Planned less than 20 us after a decision and moved later; require bounded or hard refuse it.")
    wait: Optional[Dict[str, Any]] = Field(None, description="A wait step (level 'wait'): its pin, edge and timeout.")
    task: str = Field("body", description="'body', or the name of the task the step belongs to (see `tasks`). Planned times are on the body's clock.")
    max_duration_us: Optional[float] = Field(None, description="A step with max_duration=: the limit, microseconds.")


class SequencePlanMonitor(Compact):
    m: int
    name: Optional[str] = None
    line: int = 0
    read: str = Field("gpio", description="gpio or adc.")
    every_us: Optional[float] = None
    cost_us: Optional[float] = Field(None, description="Pod time per sample.")
    load_pct: Optional[float] = Field(None, description="Share of the pod's time; all monitors together may take 40 %.")
    on_fail: str = "fault"
    confirm: int = 1
    scope: str = "body"


class SequencePlanTask(Compact):
    name: str = Field(description="The task's name.")
    line: int = 0
    cancel_at_end: bool = Field(False, description="The body's end cancels it instead of waiting for it.")
    start_us: Optional[float] = Field(None, description="Planned start, microseconds after the body began.")
    end_us: Optional[float] = Field(None, description="Planned end (the first pass of loops), microseconds.")
    anchored: bool = Field(True, description="False when a wait or a decision before the task makes its start depend on the run.")


class SequencePossibleConflict(Compact):
    line: int = Field(description="A step of one cursor, at this line...")
    task: str = Field(description="...in this task ('body' for the body)...")
    other_line: int = Field(description="...may meet the step at this line...")
    other_task: str = Field(description="...of this task at run time. The later one waits and its result has waited_for; require='hard' refuses the pair (BP0111).")


class SequenceFlowRow(Compact):
    i: int
    line: int
    kind: str = Field(description="loop, loop_end, branch (a decision), jump, deadline or deadline_end. Flow steps take no time on the plan.")
    range: Optional[List[int]] = Field(None, description="A for loop: [start, stop, step]; a while loop has while_loop set.")
    timeout_us: Optional[float] = None
    while_loop: bool = False
    wait_for: bool = Field(False, description="A deadline entry that is a polled bp.wait_for(condition, timeout=...).")
    fault: bool = Field(False, description="A deadline with fault=True: running out is a deadline fault.")


class SequenceCheckResult(Compact):
    ok: bool = Field(description="The source compiles.")
    engine: Literal["offline", "pod"] = Field(description="offline: the bundled sequence engine (no pod). pod: the connected pod's compile (dry run).")
    params: List[Dict[str, Any]] = Field(description="The function's parameters (name, required).")
    steps: int = Field(description="Compiled step count.")
    prog_bytes: int = 0
    planned: bool = Field(True, description="False when there is no plan: a parameter has no default and `args` did not give it (see `note`).")
    plan: Optional[List[SequencePlanStep]] = Field(
        None, description="Planned steps, with `args` or the parameters' defaults (sequence engine only).")
    duration_us: Optional[float] = Field(None, description="Planned end of the body, microseconds.")
    refusals: List[Dict[str, Any]] = Field(default_factory=list)
    capture_window: Optional[Dict[str, Any]] = Field(None, description=(
        "With `capture` and args (sequence engine): the planned capture window: la_rate_hz, la_samples (kept), "
        "la_window_samples (the window needs), la_t0_sample, start_us and stop_us from t0, pre_us, post_us, "
        "truncated (the sample memory is shorter than the window) and error."))
    monitors: List[SequencePlanMonitor] = Field(default_factory=list, description="With `args`: each monitor() with its cost and share of the pod, before you run it.")
    monitor_load_pct: Optional[float] = Field(None, description="The monitors' total share of the pod, percent (the pod refuses more than 40).")
    flow: List[SequenceFlowRow] = Field(default_factory=list, description="With `args`: the program's loops, decisions, deadlines and waits.")
    tasks: List[SequencePlanTask] = Field(default_factory=list, description="With `args`: each `with task(...)` with its planned start and end.")
    possible_conflicts: List[SequencePossibleConflict] = Field(default_factory=list, description="With `args`: pairs of steps of two cursors the planner cannot place (after a wait, a decision or a later loop pass) that may need the pod at the same time at run time.")
    table: str = Field("", description="The timeline as a text table.")
    simulated: Optional[Dict[str, Any]] = Field(None, description="With `simulate`: the program run on a model of the pod, shaped like a run_sequence result (summary, faults, table, steps).")
    note: str = Field("", description="What was not done and why (for example no timeline without wasmtime).")
