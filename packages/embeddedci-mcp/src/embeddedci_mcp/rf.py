"""Short-lived RF operations use the operator-configured origin and credentials."""
from typing import Any
from mcp.types import ToolAnnotations


def _client(**kwargs):
    # Older SDKs supported by the MCP package may lack RF.
    try:
        from embeddedci.rf import RF
    except ModuleNotFoundError as exc:
        if exc.name != "embeddedci.rf":
            raise
        raise ValueError("RF tools require a newer SDK. Please upgrade embeddedci.") from exc
    return RF(**kwargs)


def register(mcp):
    @mcp.tool(annotations=ToolAnnotations(title="RF agent status", openWorldHint=False, readOnlyHint=True))
    def rf_status() -> dict[str, Any]:
        """Get RF agent inventory and capabilities using RF_CONNECTION and the configured credentials."""
        with _client() as client:
            return client.status()

    @mcp.tool(annotations=ToolAnnotations(title="Scan test Wi-Fi", openWorldHint=False, readOnlyHint=False, destructiveHint=False))
    def rf_wifi_scan(ssid: str = "", channel: int = 0, timeout: float = 10) -> list[dict[str, Any]]:
        """Lease the dedicated RF fixture and passively scan 2.4 GHz Wi-Fi."""
        with _client(lease="mcp/wifi-scan") as client:
            return client.wifi().scan(ssid, channel, timeout)

    @mcp.tool(annotations=ToolAnnotations(title="Scan BLE targets", openWorldHint=False, readOnlyHint=False, destructiveHint=False))
    def rf_ble_scan(name: str = "", timeout: float = 5) -> list[dict[str, Any]]:
        """Scan configured BLE test targets. Handles expire at the end of this call."""
        with _client(lease="mcp/ble-scan") as client:
            return client.ble().scan(name, timeout)

    @mcp.tool(annotations=ToolAnnotations(title="Discover GATT services", openWorldHint=False, readOnlyHint=False, destructiveHint=False))
    def rf_ble_discover(name: str) -> list[dict[str, Any]]:
        """Connect to one matching fixture DUT, discover GATT services and disconnect."""
        with _client(lease="mcp/ble-discover") as client:
            ble = client.ble()
            with ble.connect(ble.find_one(name=name), max_attempts=3) as link:
                return link.discover().services

    @mcp.tool(annotations=ToolAnnotations(title="Verify BLE echo", openWorldHint=False, readOnlyHint=False, destructiveHint=True))
    def rf_ble_echo(name: str, uuid: str, value_b64: str) -> dict[str, Any]:
        """Write a known echo characteristic and verify notification and readback."""
        import base64
        if not name.strip() or uuid.lower() != "8d1fa002-1832-4ea6-9eb2-17c7529025db":
            raise ValueError("expected the named BenchPod echo fixture and its echo UUID")
        value = base64.b64decode(value_b64, validate=True)
        if not 1 <= len(value) <= 20:
            raise ValueError("expected 1 to 20 echo bytes")
        with _client(lease="mcp/ble-echo") as client:
            ble = client.ble()
            with ble.connect(ble.find_one(name=name), max_attempts=3) as link:
                echo = link.discover().characteristic(uuid, service="8d1fa001-1832-4ea6-9eb2-17c7529025db")
                with echo.notifications() as notifications:
                    echo.write(value)
                    return {"notification_matches": notifications.next().value == value,
                            "readback_matches": echo.read() == value}

    @mcp.tool(annotations=ToolAnnotations(title="Test simulated NB-IoT attach", openWorldHint=False, readOnlyHint=False, destructiveHint=False))
    def rf_nbiot_iq(profile: str = "lab-echo") -> dict[str, Any]:
        """Simulate NB-IoT with IQ samples. Use lab-echo for a valid SIM and UDP echo, lab-bad-sim for failed authentication or lab-reject for an unknown subscriber. No RF transmission."""
        if profile not in ("lab-echo", "lab-reject", "lab-bad-sim"):
            raise ValueError("expected a lab profile")
        with _client(lease="mcp/nbiot") as client:
            with client.nbiot().cell(profile=profile, backend="iq", timeout=60) as cell:
                result: dict[str, Any] = {"backend": cell.backend}
                if profile == "lab-echo":
                    ue = cell.wait_attached(device="dut-a")
                    cell.simulate_udp(device=ue.device, payload=b"embeddedci")
                    result["echo_matches"] = cell.wait_echo(device=ue.device).payload == b"embeddedci"
                else:
                    ue = cell.wait_rejected(device="dut-a")
                result.update(authenticated=ue.authenticated, ipv4=ue.ipv4,
                              steps=[e["data"]["type"] for e in cell.events()])
                return result

    @mcp.tool(annotations=ToolAnnotations(title="Measure simulated IQ power", openWorldHint=False, readOnlyHint=False, destructiveHint=False))
    def rf_iq_power() -> dict[str, Any]:
        """Measure a short simulated SC16 fixture in dBFS, without transmitting."""
        with _client(lease="mcp/iq-power") as client:
            if not client.has("nbiot.sim"):
                raise ValueError("requires a simulated RF fixture")
            capture = client.sdr("sdr1").capture(center_hz=900000000, sample_rate_hz=1920000, samples=256)
            return capture.measure_power()
