"""pytest integration for BenchPod.

Registered via the ``pytest11`` entry point, so any project that installs this
package gets the options and fixtures automatically. Resolution order for the
connection is: ``--benchpod-connection`` CLI flag > ``benchpod_connection`` ini
option > ``BENCHPOD_CONNECTION`` environment variable. With no connection
configured the fixtures ``skip`` rather than fail, so the suite stays green
without hardware.

Unlike ``BenchPod()``, the plugin never falls back to the connection ``benchpod-cli`` saved on
this machine: a suite must not start driving hardware just because a developer once ran
``benchpod set-connection``. Opt in with ``--benchpod-connection=saved`` (or ``saved`` in the
ini option or ``BENCHPOD_CONNECTION``).
"""

from __future__ import annotations

import os
from typing import Any, ClassVar, Dict, Iterator, List, Optional, Union

import pytest

from .client import BenchPod
from .cli_config import SAVED_KEYWORD, config_path, saved_connection
from .connection import ENV_VAR
from .wiring import Wiring
from .constants import PULL_TABLE, efuse_supply, supply_efuse, warn_efuse
from .runs import pytest_runs as _runs
from .runs.pytest_runs import measure  # noqa: F401 -- a fixture of this plugin

#: The channels whose network pulls DOWN rather than up.
_PULL_OHMS = {la: hw.ohms for la, hw in PULL_TABLE.items()}
_PULLDOWN_CHANNELS = frozenset(la for la, hw in PULL_TABLE.items() if "down" in hw.dirs)


class BenchPodPins:
    """The pod's 14 generic logic-analyzer channels (``pin_1`` .. ``pin_14``)
    plus the target-power ``supply``.

    The pod has **no dedicated SWD/UART/I2C pins** — it exposes 14 identical LA
    channels (LA1..LA14) and any DUT signal can be wired to any of them. So this
    fixture names the channels by number, not by role: ``pins.pin_11`` is LA
    channel 11, nothing more. A test maps its own bench wiring at the top of the
    file, e.g. ``swclk = pins.pin_11`` — that mapping is bench-specific and lives
    with the test, not here.

    Eight of the fourteen channels carry a fixed bias network, and the direction is
    NOT the same for all of them:

    ===========  =========  =====================================
    Channels     Network    Value
    ===========  =========  =====================================
    LA1, LA2     pull-up    4.7k
    LA3, LA4     pull-up    2.2k
    LA5, LA6     pull-up    10k
    LA7, LA8     pull-down  10k
    LA9 - LA14   none       --
    ===========  =========  =====================================

    Use :meth:`has_pullup` before relying on one for an open-drain bus (I2C):
    LA7/LA8 would pull the bus the wrong way. The networks are referenced to
    +3V3, so the pod only engages them while the LA bank is at 3.3 V.
    """

    #: channel -> resistance, for the channels that pull UP.
    PULLUP_OHMS: ClassVar[Dict[int, str]] = {
        ch: ohms for ch, ohms in _PULL_OHMS.items() if ch not in _PULLDOWN_CHANNELS
    }
    #: channel -> resistance, for the channels that pull DOWN.
    PULLDOWN_OHMS: ClassVar[Dict[int, str]] = {
        ch: ohms for ch, ohms in _PULL_OHMS.items() if ch in _PULLDOWN_CHANNELS
    }

    def __init__(self, supply: str = "5v", *, efuse: Optional[int] = None) -> None:
        # LA1..LA14 are identity-numbered: pin_<n> is simply channel <n>.
        for channel in range(1, 15):
            setattr(self, f"pin_{channel}", channel)
        if efuse is not None:
            warn_efuse()
            supply = efuse_supply(efuse)
        #: The target-power supply: ``"5v"``, ``"external"``, ``"3v3"`` or ``"1v8"``.
        self.supply = supply

    @property
    def efuse(self) -> Optional[int]:
        """Deprecated: :attr:`supply`. 1 for ``"5v"``, 2 for ``"external"``, ``None`` otherwise."""
        warn_efuse("BenchPodPins.efuse")
        return supply_efuse(self.supply)

    @staticmethod
    def has_pullup(channel: int) -> bool:
        """True if LA ``channel``'s fixed resistor pulls UP (LA1-LA6 only).

        False for LA7/LA8, whose resistors pull DOWN — asking for a pull-up
        there and getting one would silently drive an open-drain bus low.
        """
        return channel in _PULL_OHMS and channel not in _PULLDOWN_CHANNELS

    @staticmethod
    def has_pulldown(channel: int) -> bool:
        """True if LA ``channel``'s fixed resistor pulls DOWN (LA7/LA8 only)."""
        return channel in _PULLDOWN_CHANNELS

    @staticmethod
    def pullup_ohms(channel: int) -> Optional[str]:
        """The pull-UP value on LA ``channel`` (e.g. ``"4.7k"``), or None.

        None for LA7/LA8 even though they carry a resistor: it pulls down.
        Use :meth:`pull_ohms` for the value regardless of direction.
        """
        if channel in _PULLDOWN_CHANNELS:
            return None
        return _PULL_OHMS.get(channel)

    @staticmethod
    def pull_ohms(channel: int) -> Optional[str]:
        """The fixed resistance on LA ``channel``, whichever way it pulls."""
        return _PULL_OHMS.get(channel)

    @staticmethod
    def pull_direction(channel: int) -> Optional[str]:
        """``"up"``, ``"down"``, or None when the channel has no resistor."""
        if channel not in _PULL_OHMS:
            return None
        return "down" if channel in _PULLDOWN_CHANNELS else "up"


def pytest_addoption(parser: "pytest.Parser") -> None:
    group = parser.getgroup("benchpod", "BenchPod hardware-in-the-loop options")
    group.addoption(
        "--benchpod-connection",
        action="store",
        default=None,
        dest="benchpod_connection",
        help="BenchPod connection: host[:port], a serial device path, 'usb' (auto-detect), "
        "'usb:<name>' (one of several USB pods), 'discover' (mDNS), 'embeddedci:<device-name>' to drive a named device through "
        "embeddedci.com, or 'saved' for the default connection benchpod-cli saved "
        f"(never used unless asked for). Falls back to the {ENV_VAR} env var.",
    )
    group.addoption(
        "--benchpod-api-base",
        action="store",
        default=None,
        dest="benchpod_api_base",
        help="embeddedci API base URL for the 'embeddedci:' destination "
        "(default https://www.embeddedci.com; falls back to BENCHPOD_API_BASE).",
    )
    group.addoption(
        "--benchpod-api-key",
        action="store",
        default=None,
        dest="benchpod_api_key",
        help="embeddedci API key (eci_…). Authenticates the cloud destination "
        "('embeddedci:<device>') outside GitHub Actions, and unlocks the cloud waveform "
        "library on a LAN/serial connection. Falls back to BENCHPOD_API_KEY.",
    )
    group.addoption(
        "--benchpod-firmware",
        action="store",
        default=None,
        dest="benchpod_firmware",
        help="Path to a firmware image, for tests that flash a real target.",
    )
    group.addoption(
        "--benchpod-efuse", action="store", type=int, default=None,
        dest="benchpod_efuse",
        help="Older spelling of --benchpod-supply: 1 = 5v, 2 = external.",
    )
    group.addoption(
        "--benchpod-supply", action="store", choices=("5v", "external", "3v3", "1v8"), default=None,
        dest="benchpod_supply",
        help="Target-power supply (default: the wiring profile's supply).",
    )
    group.addoption(
        "--benchpod-la-voltage", action="store", type=float, default=None,
        dest="benchpod_la_voltage",
        help="Override the LA I/O-bank voltage (1.8 or 3.3 volts) for this run. Normally set "
        "once in conftest.py by overriding the benchpod_la_voltage fixture; this flag wins "
        "over it (e.g. a CI job for a 1V8 board variant).",
    )
    group.addoption(
        "--benchpod-wiring", action="store", default=None, dest="benchpod_wiring",
        help="Wiring profile file (.json or .toml): which DUT signal is on which LA channel. Normally "
        "set once by overriding the benchpod_wiring fixture in conftest.py; this flag wins over it. "
        "Without either: BENCHPOD_WIRING, then a profile stored on the pod (--benchpod-wiring-profile, "
        "else the pod's default), then (older firmware) the profile stored on embeddedci.com "
        "(BENCHPOD_WIRING_SOURCE=local skips it), else nothing is wired.",
    )
    group.addoption(
        "--benchpod-wiring-profile", action="store", default=None, dest="benchpod_wiring_profile",
        help="Name of a wiring profile stored on the pod to run with (default: the pod's default "
        "profile; also BENCHPOD_WIRING_PROFILE). Cannot be combined with --benchpod-wiring.",
    )
    group.addoption(
        "--benchpod-discover",
        action="store_true",
        default=False,
        dest="benchpod_discover",
        help="When no connection is configured, find a BenchPod on the LAN via "
        "mDNS (needs the 'discovery' extra: pip install 'embeddedci[discovery]'). Errors if "
        "zero or several are found.",
    )
    group.addoption(
        "--benchpod-build-target",
        action="store",
        default=None,
        dest="benchpod_build_target",
        help="Target/platform id recorded with a reported build (e.g. 'stm32f4'); "
        "used by the 'build_report' fixture. Falls back to BENCHPOD_BUILD_TARGET.",
    )
    group.addoption(
        "--benchpod-lease-wait",
        action="store",
        type=float,
        default=600.0,
        dest="benchpod_lease_wait",
        help="For the cloud ('embeddedci:') destination, how long (seconds) to wait for a busy "
        "shared device to free before failing (default 600). Concurrent runs queue on the device.",
    )
    group.addoption(
        "--benchpod-no-lease",
        action="store_true",
        default=False,
        dest="benchpod_no_lease",
        help="Do not take an exclusive lease on the cloud device (allows concurrent access; "
        "only safe when you know no other run will use the same device).",
    )
    group.addoption(
        "--benchpod-faults",
        action="store",
        default=None,
        dest="benchpod_faults",
        help="Fault policy for timed sequences, as key=action pairs: --benchpod-faults "
        "bench=retry(2),dut=fail,bus=warn. Keys: a category (step_error, expect, bus, power, "
        "connection, unsplit, wait_timeout, start_timeout), bench, dut, or a BP code. Actions: fail, "
        "warn, ignore, retry(n). Overrides [tool.benchpod.faults] in pyproject.toml and the benchpod_faults ini key.",
    )
    group.addoption(
        "--benchpod-inconclusive",
        action="store",
        default=None,
        choices=("fail", "skip"),
        dest="benchpod_inconclusive",
        help="What a timed sequence whose verdict is 'inconclusive' (its evidence is missing: the capture "
        "failed, the body ended early) does to a test: fail (default) or skip. Also the ini option "
        "benchpod_inconclusive.",
    )
    group.addoption(
        "--benchpod-html",
        action="store",
        default=None,
        dest="benchpod_html",
        metavar="FILE.html",
        help="Write an HTML report of the timed-sequence runs of this session (per test: verdict, faults with "
        "file:line, the step table with planned and actual times, tasks, monitors, safe_state, a timing chart) "
        "to FILE.html: one self-contained file. Also the ini option benchpod_html. Not with pytest-xdist.",
    )
    group.addoption(
        "--benchpod-sensor-library",
        action="store",
        default=None,
        dest="benchpod_sensor_library",
        help="Sensor library version for the benchpod_sensors fixture: 'latest' or a release "
        "such as 0.2.0 (default: the version this SDK pins, or BENCHPOD_SENSOR_LIBRARY).",
    )
    _runs.add_options(parser)
    parser.addini(
        "benchpod_inconclusive",
        help="'fail' (default) or 'skip': what an inconclusive timed sequence does to its test.",
        default="fail",
    )
    parser.addini(
        "benchpod_html",
        help="Path of the HTML report of the session's timed-sequence runs (same as --benchpod-html).",
        default=None,
    )
    parser.addini(
        "benchpod_faults",
        help="Fault policy for timed sequences, the same text as --benchpod-faults (for example "
        "'bench=retry(2),bus=warn'). The command line wins key by key.",
        default="",
    )
    parser.addini(
        "benchpod_connection",
        help="Default BenchPod connection (host[:port], device path, 'usb', or "
        "'embeddedci:<device-name>').",
        default=None,
    )


def pytest_configure(config: "pytest.Config") -> None:
    # Test run recording (--embeddedci-run-dir / benchpod ci) and the measure fixture's limits.
    pm = getattr(config, "pluginmanager", None)
    if pm is not None and not pm.has_plugin(_runs.PLUGIN_NAME):
        pm.register(_runs.RunsPlugin(config), _runs.PLUGIN_NAME)
    config.addinivalue_line(
        "markers",
        "hardware: test needs a real BenchPod (and usually a wired DUT); "
        "skipped automatically when no --benchpod-connection is configured.",
    )
    config.addinivalue_line(
        "markers",
        "benchpod_faults(**faults): fault policy of timed sequences for this test, e.g. "
        "benchpod_faults(bus='warn', bench='retry(2)'). Wins over bench.faults.set(), "
        "--benchpod-faults and pyproject.toml; loses to @on_pod(faults=) and step-level faults.",
    )
    config.addinivalue_line(
        "markers",
        "benchpod_capability(name): skip the test unless the connected device advertises the "
        "given capability (e.g. 'scope', 'analyzer', 'dac_replay'); 'dac_control_loop' and "
        "'dac_deep_replay' switch the gateware image when the pod carries both; 'spi_master' and "
        "'i2c_master' switch from the emulation image to the loop image (gateware v65+: "
        "it has no bus masters) and skip while emulated sensors run; 'analog' skips "
        "on the digital-only board (firmware that does not say counts as analog).",
    )


def _pyproject_faults(config: "pytest.Config") -> Dict[str, Any]:
    """``[tool.benchpod.faults]`` (or ``[tool.embeddedci.faults]``) of the project's pyproject.toml."""
    path = config.rootpath / "pyproject.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if "faults" not in text:
        return {}
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[import-not-found,no-redef]
        except ImportError:
            raise pytest.UsageError(
                "pyproject.toml has a faults table; reading it needs Python 3.11+ or `pip install tomli`. "
                "Use --benchpod-faults instead, or one of those.") from None
    try:
        tool = tomllib.loads(text).get("tool", {})
    except ValueError as exc:
        raise pytest.UsageError(f"{path}: {exc}") from None
    out: Dict[str, Any] = {}
    for section in ("embeddedci", "benchpod"):          # benchpod wins when both are there
        table = tool.get(section, {}).get("faults", {})
        if isinstance(table, dict):
            out.update(table)
    return out


def pytest_sessionstart(session: "pytest.Session") -> None:
    from .sequences import faults as _faults

    session.config._benchpod_outer_faults = _faults.project_faults()     # type: ignore[attr-defined]
    _configure_faults(session.config)
    _configure_html(session.config)


def pytest_unconfigure(config: "pytest.Config") -> None:
    # The project fault level is module state: a session run in this process (pytester) puts back the one before it.
    outer = getattr(config, "_benchpod_outer_faults", None)
    if outer is not None:
        from .sequences import faults as _faults

        _faults.restore_project_faults(outer)


def _configure_html(config: "pytest.Config") -> None:
    """``--benchpod-html`` / ``benchpod_html``: start collecting the session's sequence runs."""
    path = config.getoption("benchpod_html", None) or config.getini("benchpod_html")
    if path and not hasattr(config, "workerinput"):         # an xdist worker has no say
        collector = _HtmlReport(config, str(path))
        config._benchpod_html = collector                    # type: ignore[attr-defined]
        config.pluginmanager.register(collector, "benchpod-html")


def _configure_faults(config: "pytest.Config") -> None:
    """The project level of the sequence fault policy: ``[tool.benchpod.faults]`` and
    ``--benchpod-faults`` (a bad one stops the run with a usage error)."""
    from .sequences import faults as _faults

    try:
        cli = config.getoption("benchpod_faults", None)
        ini = config.getini("benchpod_faults")
        merged: Dict[str, Any] = {}
        if ini:
            merged.update(_faults.parse_faults_option(ini))
        if cli:
            merged.update(_faults.parse_faults_option(cli))        # the command line wins
        _faults.set_project_faults(_pyproject_faults(config), merged or None)
    except ValueError as exc:
        raise pytest.UsageError(f"benchpod faults: {exc}") from None


_OUTCOME_RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


class _HtmlReport:
    """``--benchpod-html``: collects the sequence runs of each test and the test's outcome, and writes the
    report when the session ends (see :mod:`embeddedci.benchpod.sequences.report`)."""

    def __init__(self, config: "pytest.Config", path: str) -> None:
        self.config = config
        self.path = path if os.path.isabs(path) else os.path.join(str(config.invocation_params.dir), path)
        self.docs: Dict[str, List[Dict[str, Any]]] = {}
        self.outcome: Dict[str, str] = {}
        self.duration: Dict[str, float] = {}
        self.reason: Dict[str, str] = {}
        self.written: Optional[str] = None
        self.error = ""

    def add(self, nodeid: str, results: List[Any]) -> None:
        from .sequences.report import document_of

        try:
            self.docs.setdefault(nodeid, []).extend(document_of(r) for r in results)
        except Exception as exc:                                # a report must never fail the test
            self.error = f"could not read a sequence run of {nodeid}: {exc}"

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.when == "setup":
            outcome = "error" if report.failed else "skipped" if report.skipped else "passed"
        elif report.when == "call":
            outcome = "failed" if report.failed else "skipped" if report.skipped else "passed"
        else:
            outcome = "error" if report.failed else "passed"
        node = report.nodeid
        if _OUTCOME_RANK[outcome] >= _OUTCOME_RANK.get(self.outcome.get(node, "passed"), 0):
            self.outcome[node] = outcome
            if report.failed:
                crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
                text = getattr(crash, "message", None) or str(getattr(report, "longreprtext", "") or "")
                self.reason[node] = (text.strip().splitlines() or [""])[0][:300]
        self.duration[node] = self.duration.get(node, 0.0) + float(getattr(report, "duration", 0.0) or 0.0)

    def pytest_sessionfinish(self, session: "pytest.Session") -> None:
        from .sequences.report import TestEntry, write_report

        entries = [TestEntry(node, self.outcome.get(node, "passed"), docs, self.duration.get(node), self.reason.get(node, ""))
                   for node, docs in self.docs.items()]
        if not entries:
            return
        try:
            self.written = write_report(self.path, entries)
        except OSError as exc:
            self.error = f"could not write {self.path}: {exc}"

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if self.written:
            runs = sum(len(d) for d in self.docs.values())
            terminalreporter.write_line(f"BenchPod sequence report: {self.written} ({len(self.docs)} tests, {runs} runs)")
        elif self.error:
            terminalreporter.write_line(f"BenchPod sequence report: {self.error}", yellow=True)
        else:
            terminalreporter.write_line("BenchPod sequence report: no timed sequence ran, no report written", yellow=True)


@pytest.fixture(autouse=True)
def _benchpod_sequence_results(request: "pytest.FixtureRequest") -> Iterator[None]:
    """Collect the results of the timed sequences a test runs, so the report can say ``inconclusive`` and
    the run folder can keep the saved runs (see :func:`pytest_runtest_makereport`)."""
    from .sequences import core as _core

    found: List[Any] = []
    request.node._benchpod_seq_results = found          # type: ignore[attr-defined]
    prev = _core.collect_results(found)
    try:
        yield
    finally:
        _core.collect_results(prev)
        report = getattr(request.config, "_benchpod_html", None)
        if report is not None and found:
            report.add(request.node.nodeid, found)


@pytest.fixture(autouse=True)
def _benchpod_fault_marker(request: "pytest.FixtureRequest") -> Iterator[None]:
    """``@pytest.mark.benchpod_faults(...)``: the test level of the sequence fault policy, in force
    while the test runs. A mark closer to the test wins over one on its class or module."""
    from .sequences import faults as _faults

    merged: Dict[str, Any] = {}
    marks = list(request.node.iter_markers(name="benchpod_faults"))
    if not marks:
        yield
        return
    for mark in reversed(marks):                        # farthest first, the closest overrides
        merged.update(mark.kwargs)
    try:
        token = _faults.set_marker_faults(merged)
    except ValueError as exc:
        raise pytest.UsageError(f"benchpod_faults marker on {request.node.nodeid}: {exc}") from None
    try:
        yield
    finally:
        try:
            _faults.reset_marker_faults(token)
        except ValueError:
            pass


#: Capabilities that come with one gateware image, and that image.
_IMAGE_CAPABILITIES = {"dac_control_loop": "LOOP", "dac_deep_replay": "DEEP_REPLAY"}

#: Capabilities that need the bus masters, which the emulation image lacks from gateware v65, and
#: the name the SDK gives the feature in its refusal.
_BUS_MASTER_CAPABILITIES = {"spi_master": "the SPI master", "i2c_master": "the I2C master"}


@pytest.fixture(autouse=True)
def _benchpod_capability_gate(request: "pytest.FixtureRequest") -> None:
    """Honor ``@pytest.mark.hardware`` and ``@pytest.mark.benchpod_capability(...)``.

    Autouse so it runs during setup: a ``hardware`` test skips when no connection is configured
    (even if it never requests a device fixture), and a ``benchpod_capability`` test resolves the
    ``benchpod`` device and skips on any capability it lacks — except an image-bound one
    (``dac_control_loop`` / ``dac_deep_replay``) on a pod that carries both gateware images, which
    is switched to the right image instead, as the SDK does for ``control_loop`` / ``replay``.
    ``spi_master`` and ``i2c_master`` switch the emulation image (gateware v65+, no bus
    masters) to the loop image, and skip when emulated sensors run.
    ``analog`` follows :attr:`BenchPod.can_analog`: only the digital-only board skips it.
    """
    if request.node.get_closest_marker("hardware") and not _resolve_connection(request.config):
        pytest.skip(f"hardware test: no BenchPod connection configured (--benchpod-connection / {ENV_VAR})")
    marks = list(request.node.iter_markers(name="benchpod_capability"))
    if not marks:
        return
    from .constants import FpgaImage

    pod = request.getfixturevalue("benchpod")  # may itself skip if no connection
    caps = pod.capabilities
    for mark in marks:
        for name in map(str, mark.args):
            if name == "analog":
                if not pod.can_analog:
                    pytest.skip("digital-only board: no analog front end (DAC, ADC, 4-20 mA)")
                continue
            if getattr(caps, name, False):
                feature = _BUS_MASTER_CAPABILITIES.get(name)
                if feature is not None:
                    from .errors import UnsupportedFeatureError

                    try:
                        pod._ensure_bus_masters(feature)
                    except UnsupportedFeatureError as exc:
                        pytest.skip(f"{exc}")
                continue
            image = _IMAGE_CAPABILITIES.get(name)
            if image is not None and (caps.dac_control_loop or caps.dac_deep_replay
                                      or caps.sensors_digital):
                # From the emulation image too, when no I2C/SPI/UART sensor holds it.
                if pod._ensure_image(FpgaImage[image], switch=True,
                                     needed_for=f"a test marked benchpod_capability({name!r})"):
                    continue
            pytest.skip(f"device does not advertise capability {name!r}")


def _resolve_connection(config: "pytest.Config") -> Optional[str]:
    explicit = (
        config.getoption("benchpod_connection")
        or config.getini("benchpod_connection")
        or os.environ.get(ENV_VAR)
    )
    if explicit:
        if str(explicit).strip().lower() == SAVED_KEYWORD:
            return saved_connection()  # None (nothing saved) skips like no connection
        return explicit
    # No explicit target: opt into LAN auto-discovery. "discover" is turned into
    # an mDNS lookup by connection.parse_connection().
    if config.getoption("benchpod_discover"):
        return "discover"
    return None


def _cloud_kwargs(config: "pytest.Config") -> Dict[str, Any]:
    """The server access and lease options every BenchPod the plugin opens gets: the API base and
    key (``--benchpod-api-base`` / ``--benchpod-api-key``, then ``BENCHPOD_API_BASE`` /
    ``BENCHPOD_API_KEY``) and the lease settings. They only matter for the cloud destination and
    the cloud waveform library; a LAN or serial connection ignores the lease."""
    return {
        "api_base": config.getoption("benchpod_api_base") or os.environ.get("BENCHPOD_API_BASE"),
        "api_key": config.getoption("benchpod_api_key") or os.environ.get("BENCHPOD_API_KEY"),
        "lease": not config.getoption("benchpod_no_lease"),
        "lease_wait": config.getoption("benchpod_lease_wait"),
    }


@pytest.fixture(scope="session")
def benchpod_connection(pytestconfig: "pytest.Config") -> str:
    """The configured connection string, or skip the test if none is set."""
    conn = _resolve_connection(pytestconfig)
    if not conn:
        if _asked_for_saved(pytestconfig):
            pytest.skip(f"--benchpod-connection=saved, but benchpod-cli saved no connection in "
                        f"{config_path()} (`benchpod set-connection <address|device|usb>`)")
        pytest.skip(
            "no BenchPod connection configured; pass --benchpod-connection=... "
            f"or set {ENV_VAR}"
        )
    return conn


def _asked_for_saved(config: "pytest.Config") -> bool:
    explicit = (config.getoption("benchpod_connection") or config.getini("benchpod_connection")
                or os.environ.get(ENV_VAR) or "")
    return str(explicit).strip().lower() == SAVED_KEYWORD


LIFT_DAC_LIMITS_ENV = "BENCHPOD_LIFT_DAC_LIMITS"


@pytest.fixture(scope="session", autouse=True)
def _benchpod_lift_dac_limits(pytestconfig: "pytest.Config") -> Iterator[None]:
    """With ``BENCHPOD_LIFT_DAC_LIMITS=1``: clear the pod's DAC output limits for the session and
    put the SAME limits back at the end, even when tests fail.

    The limits protect an external output stage (a solar simulator module on the 5 V path, say).
    With the stage switched off a hardware test run may drive the DAC freely; without the variable
    nothing changes and the pod refuses what the limits forbid. Opens its own short connection, so
    it applies whichever fixture a suite then uses to talk to the pod."""
    conn = _resolve_connection(pytestconfig)
    if os.environ.get(LIFT_DAC_LIMITS_ENV) != "1" or not conn:
        yield
        return
    saved = None
    kwargs = _cloud_kwargs(pytestconfig)
    try:
        with BenchPod(conn, **kwargs) as pod:
            # The digital-only board has no DAC (and refuses dac_limits): nothing to lift.
            limits = pod.command({"cmd": "dac_limits"}) if pod.can_analog else None
            if isinstance(limits, dict) and limits.get("enabled"):
                pod.command({"cmd": "dac_limits", "enabled": False})
                saved = limits
    except Exception as exc:                      # older firmware has no dac_limits: nothing to do
        print(f"[benchpod] {LIFT_DAC_LIMITS_ENV}: could not read/clear DAC limits: {exc}")
    try:
        yield
    finally:
        if saved is not None:
            restore = {"cmd": "dac_limits", "path": saved["path"], "inverted": saved["inverted"],
                       "min_mv": saved["min_mv"], "max_mv": saved["max_mv"]}
            with BenchPod(conn, **kwargs) as pod:
                pod.command(restore)


@pytest.fixture(scope="session")
def benchpod_la_voltage() -> Optional[float]:
    """The I/O voltage of the board under test, selected on the pod when the session connects.

    The pod refuses flashing, UART, LA capture, pull resistors and sensor emulation until an
    LA bank voltage is chosen, so set it ONCE for your test suite by overriding this fixture in
    ``conftest.py`` — nothing has to be repeated on the command line::

        @pytest.fixture(scope="session")
        def benchpod_la_voltage():
            return 3.3  # the DUT's I/O voltage — change to 1.8 for a 1V8 board

    The default returns ``None``, which falls back to ``BENCHPOD_LA_VOLTAGE`` (and otherwise
    leaves the pod's current setting alone). ``--benchpod-la-voltage`` overrides it for one run.
    """
    return None


@pytest.fixture(scope="session")
def benchpod_wiring() -> Optional[Union[Wiring, Dict[str, Any], str]]:
    """The bench's wiring profile: which DUT signal is on which LA channel.

    Set it ONCE for a test suite by overriding this fixture in ``conftest.py`` — a
    :class:`~embeddedci.benchpod.wiring.Wiring`, a dict, or a path to a ``.json``/``.toml`` file::

        from embeddedci.benchpod import Signal, Wiring

        @pytest.fixture(scope="session")
        def benchpod_wiring():
            return Wiring(uart_rx=3, uart_tx=4, signals=[Signal("TRIGGER", 9, "output")])

    Tests then use names and defaults: ``benchpod.open_uart()``, ``benchpod.signal("TRIGGER")``.
    The default returns ``None``: ``BENCHPOD_WIRING``, then the pod's profile stored on
    embeddedci.com (edited in the web UI; for a LAN or USB pod when an API key or the
    ``benchpod login`` session is available; ``BENCHPOD_WIRING_SOURCE=local`` skips it), then the
    defaults. ``--benchpod-wiring`` overrides it.
    """
    return None


@pytest.fixture(scope="session")
def benchpod(benchpod_connection: str, benchpod_la_voltage: Optional[float],
             benchpod_wiring: Optional[Union[Wiring, Dict[str, Any], str]],
             pytestconfig: "pytest.Config") -> Iterator[BenchPod]:
    """A connected :class:`BenchPod` for the test session, with the LA voltage selected
    (see :func:`benchpod_la_voltage`) and the wiring profile loaded (see :func:`benchpod_wiring`).

    An explicit wiring profile also supplies the LA voltage when neither ``--benchpod-la-voltage``,
    the ``benchpod_la_voltage`` fixture nor ``BENCHPOD_LA_VOLTAGE`` sets one. Every LA channel left
    in GPIO mode is released when the session starts and ends, so a crashed run never leaves a DUT
    pin driven.

    For the cloud (``embeddedci:``) destination this takes an exclusive lease on the shared device,
    waiting up to ``--benchpod-lease-wait`` seconds if another run is using it (so concurrent CI
    runs queue instead of colliding). Disable with ``--benchpod-no-lease``.
    """
    wiring_arg = pytestconfig.getoption("benchpod_wiring") or benchpod_wiring
    wiring = Wiring.coerce(wiring_arg) if wiring_arg is not None else None
    la_voltage = pytestconfig.getoption("benchpod_la_voltage")
    if la_voltage is None:
        la_voltage = benchpod_la_voltage  # None still lets BenchPod read BENCHPOD_LA_VOLTAGE
    if la_voltage is None and wiring is not None and not os.environ.get("BENCHPOD_LA_VOLTAGE"):
        la_voltage = wiring.la_voltage
    profile_name = pytestconfig.getoption("benchpod_wiring_profile")
    device = BenchPod(
        benchpod_connection,
        la_voltage=la_voltage,
        wiring=wiring,
        **({"wiring_profile": profile_name} if profile_name else {}),
        **_cloud_kwargs(pytestconfig),
    )
    _release_gpio(device)
    try:
        yield device
    finally:
        try:
            _release_gpio(device)
        finally:
            device.close()


def _release_gpio(device: BenchPod) -> None:
    try:
        if device.capabilities.la_pins:
            device.release_gpio()
    except Exception:
        pass


@pytest.fixture
def benchpod_target(benchpod: BenchPod, pytestconfig: "pytest.Config") -> Iterator[BenchPod]:
    """A BenchPod whose target is powered on for the test, off at teardown.

    The supply is ``--benchpod-supply`` when given, else the wiring profile's — the same supply
    ``power_cycle_and_capture`` and ``measure_power`` default to.
    """
    efuse = pytestconfig.getoption("benchpod_efuse")
    supply = (pytestconfig.getoption("benchpod_supply") or (efuse_supply(efuse) if efuse else None)
              or benchpod.wiring.supply)
    benchpod.power_on(supply)
    try:
        yield benchpod
    finally:
        benchpod.power_off(supply)


@pytest.fixture(scope="session")
def benchpod_pins(pytestconfig: "pytest.Config") -> BenchPodPins:
    """The pod's generic LA channels (``pin_1`` .. ``pin_14``) and the target-power supply.

    Channels are not roles — map your bench wiring (which signal is on which LA
    channel) in the test itself. The supply comes from ``--benchpod-supply`` (or the older ``--benchpod-efuse``; default ``"5v"``).
    """
    efuse = pytestconfig.getoption("benchpod_efuse")
    return BenchPodPins(supply=pytestconfig.getoption("benchpod_supply")
                        or (efuse_supply(efuse) if efuse else "5v"))


@pytest.fixture(scope="session")
def pins(benchpod_pins: BenchPodPins) -> BenchPodPins:
    """Short alias for :func:`benchpod_pins` — the pod's LA channels + eFuse."""
    return benchpod_pins


@pytest.fixture
def firmware(pytestconfig: "pytest.Config") -> str:
    """Path to the DUT firmware image (``--benchpod-firmware``), or skip."""
    fw = pytestconfig.getoption("benchpod_firmware")
    if not fw:
        pytest.skip("no DUT firmware set; pass --benchpod-firmware=<path-to.elf>")
    return fw


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: "pytest.Item", call: "pytest.CallInfo"):  # type: ignore[name-defined]
    """Stash each phase's report on the item so the ``build_report`` fixture's teardown can read
    the test outcome (``item.rep_call`` etc.)."""
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
    if rep.when == "call":
        _sequence_verdicts(item, rep)
    if rep.when == "call" and rep.failed and call.excinfo is not None:
        from .sequences import SequenceBenchError

        if isinstance(call.excinfo.value, SequenceBenchError):
            # A bench fault is not the device's fault: report it as ERROR, like a broken fixture.
            rep.when = "setup"


def _sequence_verdicts(item: "pytest.Item", rep: Any) -> None:
    """After the test body: keep the saved runs in the run folder, and turn a passed test whose sequence
    is ``inconclusive`` into FAILED (``--benchpod-inconclusive=skip``: skipped) with the reason."""
    results = list(getattr(item, "_benchpod_seq_results", None) or [])
    if not results:
        return
    try:
        from .runs.active import active_run

        run = active_run()
        if run is not None:
            from .sequences.store import dump_result
            import gzip
            import json

            for n, r in enumerate(results, 1):
                for a in (*r.attempts, r):
                    data = json.dumps(dump_result(a), separators=(",", ":"), default=str).encode("utf-8")
                    run.add_sequence_run(item.nodeid, f"{r.name or 'sequence'}-{n}-attempt{a.attempt}",
                                         gzip.compress(data, mtime=0))
    except Exception:                                   # saving a run must never fail the test
        pass
    if not rep.passed:
        return
    bad = [r for r in results if r.verdict == "inconclusive"]
    if not bad:
        return
    reasons = "; ".join(f"{r.name or 'sequence'}: {r.verdict_reason or 'its evidence is missing'}" for r in bad)
    mode = item.config.getoption("benchpod_inconclusive", None) or item.config.getini("benchpod_inconclusive") \
        or "fail"
    if mode == "skip":
        rep.outcome = "skipped"
        rep.longrepr = (str(item.path), (item.reportinfo()[1] or 0) + 1, f"Skipped: sequence inconclusive: {reasons}")
    else:
        rep.outcome = "failed"
        rep.longrepr = f"sequence inconclusive: {reasons}\n(--benchpod-inconclusive=skip skips such a test)"


@pytest.fixture
def build_report(request: "pytest.FixtureRequest", pytestconfig: "pytest.Config") -> Iterator[object]:
    """Opt a test into reporting its run as a GitHub-sourced build on embeddedci.com.

    Requesting this fixture is the explicit opt-in: a test that does not request it never makes any
    cloud build call. Even when requested, reporting is *active only* inside GitHub Actions with a
    mintable OIDC token — locally and in non-GitHub CI the fixture yields an inert no-op reporter, so
    the same test keeps running unchanged.

    Use it to upload the firmware that was tested and record the wiring, e.g.::

        def test_boots(benchpod, firmware, build_report):
            build_report.record_wiring(target="target/stm32f4x.cfg", swclk=11, swdio=12, nreset=True)
            build_report.upload_artifacts([firmware])
            ...  # the pytest pass/fail is captured automatically

    The build status (pass/fail) is captured automatically from the test result at teardown.

    The session's test run is recorded too and uploaded at the end, linked to the build: every
    test's outcome, measurements and pod-call timings, and the traces of the failed tests (see
    ``--embeddedci-upload``). The build page shows it under Tests.
    """
    from .ci import make_build_reporter

    target = pytestconfig.getoption("benchpod_build_target") or os.environ.get("BENCHPOD_BUILD_TARGET") or ""
    reporter = make_build_reporter(
        api_base=pytestconfig.getoption("benchpod_api_base") or os.environ.get("BENCHPOD_API_BASE"),
        target=target,
    )
    try:
        yield reporter
    finally:
        rep_call = getattr(request.node, "rep_call", None)
        rep_setup = getattr(request.node, "rep_setup", None)
        if rep_setup is not None and not rep_setup.passed:
            reporter.set_result(False, "test setup failed")
        elif rep_call is not None:
            reporter.set_result(rep_call.passed, "" if rep_call.passed else rep_call.longreprtext)
        else:
            reporter.set_result(False, "test did not run")
        log_text = _collect_pytest_log(request.node)
        if log_text:
            reporter.upload_logs("pytest.log", log_text)
        reporter.finalize()
        # The session's test run is uploaded at the end, linked to this build.
        runs = request.config.pluginmanager.get_plugin(_runs.PLUGIN_NAME)
        build_id = getattr(reporter, "build_id", None)
        if runs is not None and getattr(reporter, "active", False) and build_id:
            runs.link_build(build_id, reporter.api_base, reporter.session_token)


def _collect_pytest_log(node: "pytest.Item") -> str:
    """Assemble the captured pytest output (stdout/stderr/log + any traceback) across the test's
    setup/call/teardown phases, so it can be uploaded as the build's pytest log."""
    parts = []
    for phase in ("setup", "call", "teardown"):
        rep = getattr(node, f"rep_{phase}", None)
        if rep is None:
            continue
        for label, attr in (("stdout", "capstdout"), ("stderr", "capstderr"), ("log", "caplog")):
            text = (getattr(rep, attr, "") or "").rstrip()
            if text:
                parts.append(f"===== {phase} {label} =====\n{text}")
        longrepr = (getattr(rep, "longreprtext", "") or "").rstrip()
        if longrepr:
            parts.append(f"===== {phase} traceback =====\n{longrepr}")
    return "\n\n".join(parts)


@pytest.fixture
def benchpod_sensors(request: "pytest.FixtureRequest", benchpod: BenchPod) -> Iterator[Any]:
    """``benchpod.sensors`` (a :class:`~embeddedci.benchpod.sensors.SensorEmulation`); stops the
    stimulus and every emulated sensor at teardown. ``--benchpod-sensor-library`` picks the
    sensor library version for names such as ``"bme280"``."""
    if not benchpod.supports("sensors"):
        pytest.skip("the pod's firmware has no sensor emulation (the 'sensors' capability)")
    sensors = benchpod.sensors
    version = request.config.getoption("benchpod_sensor_library", None)
    if version:
        sensors.library_version = version
    try:
        yield sensors
    finally:
        for stop in (sensors.stop_stimulus, sensors.stop):
            try:
                stop()
            except Exception:
                pass


@pytest.fixture(scope="session")
def benchpod_capabilities(benchpod: BenchPod):
    """The connected device's resolved :class:`~embeddedci.benchpod.capabilities.Capabilities`."""
    return benchpod.capabilities


@pytest.fixture
def benchpod_dac(benchpod: BenchPod) -> Iterator[BenchPod]:
    """A BenchPod that stops any running DAC output (generate/replay) at teardown."""
    try:
        yield benchpod
    finally:
        try:
            benchpod.dac_stop()
        except Exception:
            pass


@pytest.fixture
def benchpod_waveforms(benchpod: BenchPod):
    """The cloud waveform library, with automatic cleanup of anything created during the test.

    Yields the :class:`~embeddedci.benchpod.waveforms.WaveformLibrary`; any waveform saved through
    it (``save_recording`` / ``save_waveform`` / ``save_segments``) is tracked and deleted at
    teardown so a test never leaves library litter behind. Needs server access — a cloud
    connection, or an API key (``--benchpod-api-key`` / ``BENCHPOD_API_KEY``); skips otherwise.
    """
    try:
        lib = benchpod.waveforms
    except Exception as exc:  # no API key / server access
        pytest.skip(f"cloud waveform library unavailable: {exc}")
        return

    created: list = []
    for meth in ("save_recording", "save_waveform", "save_segments"):
        orig = getattr(lib, meth)

        def wrap(*a, _orig=orig, **k):
            wf = _orig(*a, **k)
            wid = getattr(wf, "id", None)
            if wid:
                created.append(wid)
            return wf

        setattr(lib, meth, wrap)
    try:
        yield lib
    finally:
        for wid in created:
            try:
                lib.delete(wid)
            except Exception:
                pass
