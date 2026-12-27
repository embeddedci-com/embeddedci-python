"""Test a named GATT echo DUT while checking Wi-Fi through the same RF agent."""
import os
import secrets

from embeddedci.rf import RF


def check(rf: RF, name: str):
    station = rf.wifi(role="station")
    host = rf.wifi(role="ap")
    ap_info, = [r for r in rf.radios(kind="wifi") if "wifi.ap" in r["capabilities"]]
    ssid = ap_info["fixture_ssid"]
    key = secrets.token_hex(16)
    with host.ap(ssid, passphrase=key, security="wpa3-sae") as ap:
        network = station.find_one(ssid=ssid, bssid=ap_info["device_id"])
        assert network["security"] == "wpa3-sae"
        with station.connect(network, passphrase=key) as client:
            ble = rf.ble()
            with ble.connect(ble.find_one(name=name), timeout=20, max_attempts=5) as link:
                echo = link.discover().characteristic("8d1fa002-1832-4ea6-9eb2-17c7529025db",
                                                      service="8d1fa001-1832-4ea6-9eb2-17c7529025db")
                with echo.notifications() as notifications:
                    payload = secrets.token_bytes(16)
                    echo.write(payload)
                    assert client.echo(ap.nonce)["verified"]
                    assert notifications.next().value == echo.read() == payload


if __name__ == "__main__":
    with RF(lease="rf-echo") as agent:
        check(agent, os.environ["RF_ECHO_NAME"])
