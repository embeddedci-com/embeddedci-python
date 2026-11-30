"""BenchPod — the SDK and pytest plugin for an EmbeddedCI BenchPod device.

Connect over the network, USB or the cloud, power the target, flash firmware and assert on
what it does, all from a test::

    from embeddedci import benchpod

    def test_boots(benchpod_target, firmware):   # fixtures from the pytest plugin
        result = benchpod_target.flash(
            file=firmware, target="target/stm32f4x.cfg",
            swclk=benchpod.PIN11, swdio=benchpod.PIN12, nreset=True, check=False,
        )
        assert result.ok

Everything listed in ``__all__`` is the stable public API (semantic versioning applies);
:meth:`BenchPod.command`, :attr:`BenchPod.transport` and :attr:`BenchPod.lowlevel` are escape
hatches outside it. Units are volts, seconds and hertz throughout.
"""

from __future__ import annotations

from . import can
from . import control_loop
from . import decode
from . import detect
from . import dsp
from . import i2c
from . import sensors
from .can import CanBus, CanFrame, CanReadResult
from .capabilities import Capabilities
from .ci import BuildReporter, NoopBuildReporter, make_build_reporter
from .client import LOG_LEVELS, REBOOT_MODES, SIG_LOCK_KINDS, BenchPod
from .sensors import (
    SENSOR_LIBRARY_VERSION,
    DefinitionError,
    LibraryEntry,
    Sensor,
    SensorEmulation,
    SensorLibrary,
    load_definition,
    load_stimulus,
    sensor_library,
)
from .connection import ConnSpec, parse_connection, resolve_connection
from .constants import (
    BMP280_ADDR_PRIMARY,
    BMP280_ADDR_SECONDARY,
    EXTERNAL,
    INTERNAL,
    SUPPLIES,
    PIN1,
    PIN2,
    PIN3,
    PIN4,
    PIN5,
    PIN6,
    PIN7,
    PIN8,
    PIN9,
    PIN10,
    PIN11,
    PIN12,
    PIN13,
    PIN14,
    AdcRange,
    AdcSource,
    CalibrateSource,
    CalibrationPart,
    DacCalPath,
    AdcGainSource,
    AnalogPath,
    CanMode,
    DacOutputPath,
    DacPath,
    DecodeProtocol,
    Edge,
    Efuse,
    FaultType,
    FpgaImage,
    GpioMode,
    LoopSource,
    Pin,
    ReplayMapping,
    TriggerEdge,
    Waveshape,
)
from .control_loop import (
    ControlLoopHandle,
    IVPoint,
    LoopInputMap,
    build_constant_curve,
    build_linear_curve,
    build_panel_curve,
    curve_output_at,
    encode_curve_b64url,
    input_percent_to_code,
)
from .decode import SpiFrame, UartFrame
from .usb_decode import UsbDecode
from . import usb_host
from .usb_host import (
    UsbCheckState,
    UsbConfig,
    UsbDevice,
    UsbFlashResult,
    UsbFlashState,
    UsbHidCapture,
    UsbHidInterface,
    UsbHidReport,
    UsbHidReports,
    UsbHidState,
    UsbHostState,
    UsbInterface,
)
from .errors import (
    BenchPodError,
    CanTimeout,
    ClientTooOldError,
    DacPinoutMismatchError,
    FirmwareTooOldError,
    CloudAuthError,
    ConnectionClosedError,
    ConnectionConfigError,
    DeviceBusyError,
    DirectionConflictError,
    FirmwareError,
    BenchPodWarning,
    FlashError,
    PermissionDeniedError,
    PinConflictError,
    PodBusyError,
    PodLeasedError,
    PodLeaseLostError,
    PodLockedError,
    PodNotPairedError,
    PullConflictError,
    ReplyTooLargeError,
    PullDirectionError,
    TargetUnreachableError,
    TlsDowngradeError,
    TlsPinMismatchError,
    TransportError,
    TransportTimeout,
    TriggerTimeout,
    UartLinkError,
    UartTimeout,
    UnsupportedFeatureError,
    UsbFlashError,
    UsbFlashRefusedError,
    UsbHostError,
    UsbHostPortError,
    UsbCheckNoPowerError,
    UsbCheckRefusedError,
    UsbHostUnavailableError,
    UsbSerialBusyError,
    UsbSerialUnavailableError,
    UsbTimeout,
    WiringError,
    XipUnavailableError,
)
from .detect import DetectFinding, DetectResult
from .flash import FlashResult
from .prog import ProgDeviceError, ProgFlashError, ProgLockedError, ProgNoAnswerError, ProgVerifyError
from .current_monitor import CurrentReading, MonitorProfileSession, MonitorStatus
from .expansion import (
    EXPANSION_CHIPS,
    ExpansionChip,
    ExpansionError,
    ExpansionStatus,
    ExtPinState,
    expansion_chip,
)
from .gpio import ExtPin, GpioPin, LaPinState
from .i2c import I2CByte, I2CMessage, I2CTransaction
from .i2c_master import GpioSend, I2CMaster, I2CNackError, I2CResult, I2CSend, SendResult, SpiSend
from .lease import DeviceLease
from .lowlevel import LowLevel
from .power import PowerProfile, PowerProfileSession
from .replay import DacHandle, Fault, ReplayHandle, Segment
from .results import Capture, CorrelatedCapture, LaCapture, LanClient, LanClients, LanTls, LoaderUpdate, MacAddresses, SigKey, SigLock, Trigger
from .transport.tls import delete_pin as forget_lan_tls, trust_lan_tls
from .server_api import ServerApi, ServerApiError, ServerPermissionDeniedError
from .state import (
    AdcRangeState,
    AdcRangeTest,
    AdcRangeTestPoint,
    AdcReading,
    AnalogPathState,
    Calibration,
    ModuleInfo,
    AdcCompensation,
    DacLine,
    CurrentOutput,
    DacOutput,
    EfuseState,
    SupplyPower,
    InputAlert,
    SupplyState,
    VrefOut,
    FpgaImageInfo,
    LaVoltage,
    LocalLease,
    LoopState,
    PowerStatus,
    PullState,
    RailPower,
    ResetState,
    TargetStatus,
    UsbCcStatus,
)
from .uart import UartCapture, UartEntry, UartSession
from .spi import SpiFlashInfo, SpiFlashResult, SpiSession, SpiStreamResult
from . import motor_emulator
from .motor_emulator import BatteryModel, EmulatorCalibration, MotorEmulator
from .waveforms import Waveform, WaveformLibrary
from .wiring import Signal, Wiring, MonitorSpec
from .header import header_map

__all__ = [
    "BenchPod",
    # console log level
    "LOG_LEVELS",
    # reboot
    "REBOOT_MODES",
    "SIG_LOCK_KINDS",
    # wiring profile
    "Wiring",
    "header_map",
    "Signal",
    # LA pin modes + GPIO
    "GpioPin",
    "LaPinState",
    # GPIO expanders
    "EXPANSION_CHIPS",
    "ExpansionChip",
    "ExpansionError",
    "ExpansionStatus",
    "ExtPin",
    "ExtPinState",
    "expansion_chip",
    "CurrentReading",
    "MonitorProfileSession",
    "MonitorSpec",
    "MonitorStatus",
    # power profiles
    "PowerProfile",
    "PowerProfileSession",
    # device state
    "LaVoltage",
    "LocalLease",
    "SupplyState",
    "EfuseState",
    "SupplyPower",
    "InputAlert",
    "VrefOut",
    "TargetStatus",
    "RailPower",
    "PowerStatus",
    "ResetState",
    "UsbCcStatus",
    "PullState",
    "AnalogPathState",
    "DacOutput",
    "AdcRangeState",
    "AdcRangeTest",
    "AdcRangeTestPoint",
    "AdcReading",
    "Calibration",
    "ModuleInfo",
    "AdcCompensation",
    "DacLine",
    "CurrentOutput",
    "FpgaImageInfo",
    "LoopState",
    # flash + UART
    "FlashResult",
    "DetectResult",
    "DetectFinding",
    "UartCapture",
    "UartEntry",
    "UartSession",
    "SpiSession",
    "SpiFlashInfo",
    "SpiFlashResult",
    "SpiStreamResult",
    # motor & battery emulator
    "motor_emulator",
    "MotorEmulator",
    "EmulatorCalibration",
    "BatteryModel",
    # CAN
    "can",
    "CanBus",
    "CanFrame",
    "CanReadResult",
    # I2C
    "i2c",
    "I2CByte",
    "I2CMessage",
    "I2CTransaction",
    "I2CMaster",
    "I2CResult",
    "I2CNackError",
    # send and capture
    "I2CSend",
    "SpiSend",
    "GpioSend",
    "SendResult",
    # capture / analysis
    "decode",
    "detect",
    "dsp",
    "Capabilities",
    "Capture",
    "LanTls",
    "SigKey",
    "SigLock",
    "LoaderUpdate",
    "MacAddresses",
    "TlsDowngradeError",
    "TlsPinMismatchError",
    "trust_lan_tls",
    "forget_lan_tls",
    "LaCapture",
    "CorrelatedCapture",
    "Trigger",
    "UartFrame",
    "SpiFrame",
    "UsbDecode",
    # DAC output, replay + waveform library
    "DacHandle",
    "ReplayHandle",
    "Fault",
    "Segment",
    "Waveform",
    "WaveformLibrary",
    "ServerApi",
    # in-fabric DAC control loop
    "control_loop",
    "ControlLoopHandle",
    "IVPoint",
    "LoopInputMap",
    "build_panel_curve",
    "build_constant_curve",
    "build_linear_curve",
    "curve_output_at",
    "input_percent_to_code",
    "encode_curve_b64url",
    # emulated sensors
    "sensors",
    "Sensor",
    "SensorEmulation",
    "SensorLibrary",
    "LibraryEntry",
    "SENSOR_LIBRARY_VERSION",
    "sensor_library",
    "load_definition",
    "load_stimulus",
    "DefinitionError",
    # low-level escape hatch
    "LowLevel",
    # connection
    "ConnSpec",
    "resolve_connection",
    "parse_connection",
    # constants + option types
    "Efuse",
    "Pin",
    "FpgaImage",
    "INTERNAL",
    "EXTERNAL",
    "SUPPLIES",
    "BMP280_ADDR_PRIMARY",
    "BMP280_ADDR_SECONDARY",
    "PIN1",
    "PIN2",
    "PIN3",
    "PIN4",
    "PIN5",
    "PIN6",
    "PIN7",
    "PIN8",
    "PIN9",
    "PIN10",
    "PIN11",
    "PIN12",
    "PIN13",
    "PIN14",
    "DacPath",
    "DacOutputPath",
    "AnalogPath",
    "AdcRange",
    "AdcSource",
    "CalibrateSource",
    "CalibrationPart",
    "DacCalPath",
    "AdcGainSource",
    "Waveshape",
    "ReplayMapping",
    "LoopSource",
    "DecodeProtocol",
    "Edge",
    "GpioMode",
    "TriggerEdge",
    "CanMode",
    "FaultType",
    # errors
    "BenchPodError",
    "ConnectionConfigError",
    "TransportError",
    "TransportTimeout",
    "ConnectionClosedError",
    "FirmwareError",
    "BenchPodWarning",
    "FlashError",
    "TargetUnreachableError",
    "DeviceBusyError",
    "CloudAuthError",
    "ServerApiError",
    "ServerPermissionDeniedError",
    "PodLockedError",
    "PodNotPairedError",
    "LanClient",
    "LanClients",
    "PodBusyError",
    "PodLeasedError",
    "PodLeaseLostError",
    "WiringError",
    "ClientTooOldError",
    "DacPinoutMismatchError",
    "FirmwareTooOldError",
    "PermissionDeniedError",
    "UartTimeout",
    "UartLinkError",
    "CanTimeout",
    "PinConflictError",
    "PullConflictError",
    "ReplyTooLargeError",
    "PullDirectionError",
    "DirectionConflictError",
    "TriggerTimeout",
    "UnsupportedFeatureError",
    "UsbHostError",
    "UsbTimeout",
    "UsbHostUnavailableError",
    "UsbHostPortError",
    "UsbFlashRefusedError",
    "UsbFlashError",
    "ProgDeviceError",
    "ProgFlashError",
    "ProgLockedError",
    "ProgNoAnswerError",
    "ProgVerifyError",
    "UsbSerialUnavailableError",
    "UsbSerialBusyError",
    "UsbCheckRefusedError",
    "UsbCheckNoPowerError",
    "XipUnavailableError",
    # USB host mode + USB flashing
    "usb_host",
    "UsbHostState",
    "UsbDevice",
    "UsbConfig",
    "UsbInterface",
    "UsbFlashState",
    "UsbFlashResult",
    "UsbCheckState",
    "UsbHidState",
    "UsbHidInterface",
    "UsbHidReport",
    "UsbHidReports",
    "UsbHidCapture",
    # device lease
    "DeviceLease",
    # CI build reporting
    "BuildReporter",
    "NoopBuildReporter",
    "make_build_reporter",
]
