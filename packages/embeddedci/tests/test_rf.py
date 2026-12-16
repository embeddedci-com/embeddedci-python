"""Set RF_AGENT_BIN to exercise the actual Go server on loopback."""
import os
import socket
import subprocess
import time

import pytest

from embeddedci.rf import RF, AuthError, BusyError, LeaseError, TransportError, BadRequestError, Database


@pytest.mark.parametrize("origin", ["http://192.168.77.1", "http://example.com", "https://user@host", "https://host/path"])
def test_rf_rejects_untrusted_origin(origin):
    with pytest.raises(ValueError):
        RF(origin, token="secret")


def test_no_ambiguous_characteristics():
    db = Database(None, [{"uuid": "180f", "characteristics": [{"uuid": "2a19", "characteristic_id": x} for x in ("a", "b")]}])
    from embeddedci.rf import NotFoundError
    with pytest.raises(NotFoundError):
        db.characteristic("2A19")
    assert db.characteristic("2A19", characteristic_id="b").info["characteristic_id"] == "b"


@pytest.fixture
def server(tmp_path):
    binary = os.environ.get("RF_AGENT_BIN")
    if not binary:
        pytest.skip("RF_AGENT_BIN is unset")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = "127.0.0.1:%d" % sock.getsockname()[1]
    origin = "http://" + address
    token = tmp_path / "token"
    token.write_text("secret")
    proc = subprocess.Popen([binary, "-sim", "-listen", address, "-token-file", str(token)])
    try:
        for _ in range(60):
            try:
                with RF(origin, token="secret") as client:
                    client.status()
                break
            except TransportError:
                time.sleep(.05)
        yield origin
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_agent(server):
    with pytest.raises(AuthError):
        RF(server, token="wrong").status()
    with RF(server, token="secret", lease="sdk", ttl=3) as rf:
        assert {"ble.gatt", "ble.pair", "wifi.station", "wifi.ap"} <= set(rf.capabilities())
        with pytest.raises(BusyError):
            RF(server, token="secret", lease="second")
        ble = rf.ble()
        dut = ble.find_one(name="BP-Pi4")
        assert ble.marker(250) == {"width_us": 250}
        with pytest.raises(BadRequestError):
            ble.marker(0)
        with ble.connect(dut) as link:
            assert link.pair()["bonded"]
            echo = link.discover().characteristic("8d1fa002-1832-4ea6-9eb2-17c7529025db")
            assert echo.read() == b"pi4"
            with echo.notifications() as events:
                with rf.wifi().ap("test", passphrase="temporary-test") as ap:
                    assert ap.status()["stations"][0]["authorized"]
                    for value in (b"abc", bytes(20)):
                        echo.write(value)
                        assert events.next().value == echo.read() == value
            with pytest.raises(BadRequestError):
                echo.write(bytes(21))
            assert link.drop("silent")["dropped"]
            with pytest.raises(LeaseError):
                link.status()
        assert ble.unpair(dut)["removed"]
        time.sleep(3.2)
        wifi = rf.wifi()
        with wifi.connect(wifi.scan()[0], passphrase="benchpod-test") as station:
            assert station.status()["state"] == "ready"
            assert station.echo(bytes(16))["verified"]
    with RF(server, token="secret") as client:
        assert client.status()["lease"] is None


def test_single_channel_power():
    import struct
    from embeddedci.rf import sc16_power

    iq = struct.pack("<hhhh", 16384, 0, 0, -16384)
    assert sc16_power(iq)["dbm"] is None
    assert sc16_power(iq, reference_dbm=-20)["dbm"] == pytest.approx(-26.0206)
    assert sc16_power(bytes(4))["dbfs"] is None
    assert sc16_power(struct.pack("<hh", -32768, 0), reference_dbm=-20)["dbm"] is None
    with pytest.raises(ValueError):
        sc16_power(b"abc")


def test_common_product_api(server, monkeypatch):
    from embeddedci import rf
    monkeypatch.setenv(rf.ENV_CONNECTION, server)
    monkeypatch.setenv(rf.ENV_TOKEN, "secret")
    with rf.RF() as agent:
        assert agent.url == rf.resolve_connection() == server
        assert agent.has("ble.gatt")
        assert agent.radios(kind="wifi")[0]["id"] == "wifi1"
        assert agent.lease() is None
        lease = agent.acquire_lease("suite", ttl_s=20, renew=False)
        assert lease == agent.lease() and lease.who == "suite"
        agent.release_lease()
        assert agent.lease() is None
        assert agent.acquire_lease("next").id != lease.id
        with pytest.raises(ValueError):
            agent.update_firmware("bogus")


def test_rf_roles_and_typed_errors(server):
    from embeddedci.rf import WiFiAuthError, NotFoundError
    with RF(server, token="secret", lease="roles") as agent:
        wifi = agent.wifi(role="station")
        client = agent.ble()
        assert client.find_one(name="BP-Pi4", address_type="public")["name"] == "BP-Pi4"
        with pytest.raises(NotFoundError):
            client.find_one(name="BP-Pi4", address_type="random")
        with pytest.raises(WiFiAuthError) as rejected:
            wifi.connect(wifi.find_one(ssid="BP-Test"), passphrase="incorrect-test")
        assert rejected.value.code == "wifi_auth_failed" and rejected.value.status == 502
        assert "incorrect-test" not in str(rejected.value)
        with wifi.connect(wifi.find_one(ssid="BP-Test"), passphrase="benchpod-test") as link:
            assert link.echo(bytes(16))["verified"]
        assert agent.firmware()["staged"] is False


def test_firmware_contract(monkeypatch):
    calls = []
    with RF("test.local", token="secret") as agent:
        monkeypatch.setattr(agent, "_call", lambda path, body, **kwargs: calls.append((path, body)))
        agent.update_firmware("A" * 64, verify_only=True)
        assert calls == [("/radios/ble1/firmware/update", {"sha256": "a" * 64, "verify_only": True})]
