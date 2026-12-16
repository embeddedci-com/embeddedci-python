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
        """Get RF agent inventory and capabilities using RF_CONNECTION and RF_TOKEN."""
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
