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
    command = [binary, "-sim", "-listen", address, "-token-file", str(token)]
    if os.environ.get("RF_IQ_PYTHON"):
        command.extend(["-iq-python", os.environ["RF_IQ_PYTHON"]])
    proc = subprocess.Popen(command)
    try:
        for _ in range(350 if os.environ.get("RF_IQ_PYTHON") else 60):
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


def test_cellular_agent(server):
    from embeddedci.rf import AttachRejected, UnsupportedCapability, WaitTimeout

    with RF(server, token="secret", lease="cell-test") as rf:
        assert rf.has("nbiot.sim")
        nb = rf.nbiot()
        sdr = rf.sdr("sdr1")
        with pytest.raises(UnsupportedCapability):
            nb.cell(profile="lab-echo", backend="conducted")
        with nb.cell(profile="lab-echo", backend="sim") as cell:
            with pytest.raises(BusyError):
                sdr.capture(center_hz=900000000, sample_rate_hz=1920000, samples=16)
            device = cell.wait_attached(device="dut-a")
            assert cell.wait_for("attached")["data"]["device"] == device.device
            assert device.authenticated and device.ipv4 == "10.23.0.2"
            for data in (bytes(range(256)), b"", bytes(512)):
                assert cell.simulate_udp(device=device.device, payload=data) == len(data)
                assert cell.recv_udp(device="dut-a").payload == data
                assert cell.wait_echo(device="dut-a").payload == data
            cell.send_udp(device="dut-a", payload=b"ack")
            assert cell.recv_udp(device="dut-a", direction="downlink").payload == b"ack"
            with pytest.raises(WaitTimeout):
                cell.recv_udp(device="dut-a", timeout=0.1)
            assert all("payload" not in event["data"] for event in cell.events())
            cell.disconnect(device="dut-a")
            assert cell.wait_detached(device="dut-a").ipv4 is None
        with pytest.raises(LeaseError):
            cell.status()
        with nb.cell(profile="lab-reject", backend="sim") as rejected:
            assert rejected.wait_rejected(device="dut-a").cause == 2
            with pytest.raises(AttachRejected) as exc:
                rejected.wait_attached(device="dut-a")
            assert exc.value.cause == 2
            assert len(rejected.events()) == 2
        assert sdr.image()["simulated"]
        capture = sdr.capture(center_hz=900000000, sample_rate_hz=1920000, samples=64)
        assert capture.simulated and capture.measure_power()["dbfs"] == pytest.approx(-6.0206)
        stale = nb.cell(profile="lab-echo", backend="sim")
        rf.release_lease()
        rf.acquire_lease("second")
        with pytest.raises(LeaseError):
            stale.devices()
        with nb.cell(profile="lab-echo", backend="sim"):
            pass


def test_cell_preview_offline(monkeypatch):
    from embeddedci.rf import NotFoundError, UnsupportedCapability

    with RF("test.local", token="secret") as rf:
        def inventory(kind):
            return [{"id": name, "kind": kind, "state": "available",
                     "capabilities": ["sdr.capture", "nbiot.sim"]} for name in ("a", "b")]
        monkeypatch.setattr(rf, "radios", inventory)
        with pytest.raises(NotFoundError):
            rf.nbiot()
        with pytest.raises(UnsupportedCapability):
            rf.nbiot("a").cell(profile="lab-echo", backend="conducted")
        with pytest.raises(ValueError):
            rf.sdr("b").capture(center_hz=1, sample_rate_hz=1, samples=65537)
        with pytest.raises(UnsupportedCapability):
            rf.sdr("a").images()


def test_sc16_spectrum():
    pytest.importorskip("numpy")
    import struct
    from embeddedci.rf import IQCapture

    data = struct.pack("<8h", 16384, 0, 0, 16384, -16384, 0, 0, -16384)
    freq, power = IQCapture(1000, 400, 4, 32768, True, data).spectrum()
    assert freq[power.index(max(power))] == 1100
    assert max(power) == pytest.approx(-6.0206)


@pytest.mark.skipif(not os.environ.get("RF_IQ_PYTHON"), reason="requires IQ simulator")
def test_iq_session(server):
    from embeddedci.rf import AttachRejected, RFError

    with RF(server, token="secret", lease="iq-sdk", lease_ttl_s=3) as rf:
        assert rf.has("nbiot.iq")
        nb = rf.nbiot()
        with nb.cell(profile="lab-echo", backend="iq", timeout=60) as cell:
            ue = cell.wait_attached(device="dut-a")
            assert ue.authenticated and ue.ipv4 == "10.23.0.2"
            assert cell.backend == "iq"
            steps = [e["data"]["type"] for e in cell.events()]
            assert steps == ["msg3", "attach_request", "challenge", "authenticated",
                             "attach_accept", "attached"]
            before = cell.status()["subframes"]
            assert before > 0
            for payload in (bytes.fromhex("0866"), bytes(range(256)) * 2, b""):
                cell.simulate_udp(device=ue.device, payload=payload)
                packet = cell.recv_udp(device=ue.device)
                reply = cell.wait_echo(device=ue.device)
                assert packet.payload == reply.payload == payload
                assert packet.source_ip == ue.ipv4 == reply.destination_ip
                assert packet.destination_port == reply.source_port == 7
                assert packet.seq < reply.seq
            cell.send_udp(device=ue.device, payload=b"ack")
            assert cell.recv_udp(device=ue.device, direction="downlink").payload == b"ack"
            assert cell.status()["subframes"] > before
            cell.disconnect(device=ue.device)
            assert not cell.wait_detached(device=ue.device).authenticated
        for profile, reason, cause in (("lab-bad-sim", "authentication_failed", None),
                                       ("lab-reject", "unknown_subscriber", 2)):
            with nb.cell(profile=profile, backend="iq", timeout=60) as cell:
                with pytest.raises(AttachRejected) as exc:
                    cell.wait_attached(device="dut-a")
                assert (exc.value.reason, exc.value.cause) == (reason, cause)
                ue = cell.wait_rejected(device="dut-a")
                assert not ue.authenticated and ue.ipv4 is None
                steps = [e["data"]["type"] for e in cell.events()]
                assert ("challenge" in steps) == (cause is None)
                assert "authenticated" not in steps
                with pytest.raises(RFError, match="no active bearer"):
                    cell.simulate_udp(device=ue.device, payload=b"denied")


def test_rf_cloud_credentials_and_lease(monkeypatch):
    import io
    import json

    monkeypatch.setenv("RF_TOKEN", "lan-only")
    monkeypatch.setenv("RF_CA_FILE", "/missing/lan-only")
    calls = []

    def serve(req, timeout):
        assert req.get_header("User-agent").startswith("embeddedci-python")
        assert req.get_header("Authorization") == "Bearer session"
        assert not req.has_header("X-lease-id")
        calls.append(req.full_url)
        if req.data:
            body = json.loads(req.data)
            return io.BytesIO(json.dumps(dict(body, expires_at="later")).encode())
        assert req.get_header("X-benchpod-lease") == client.lease().id
        return io.BytesIO(b'{"backend":"simulator"}')

    with RF("embeddedci:rf.test", api_base="https://example.org", cloud_token="session") as client:
        monkeypatch.setattr(client._opener, "open", serve)
        client.acquire_lease("test", renew=False)
        assert client.status()["backend"] == "simulator"
    assert calls == [
        "https://example.org/api/cloud/devices/lease?device=rf.test",
        "https://example.org/api/cloud/rf/rf.test/api/v1/status",
        "https://example.org/api/cloud/devices/lease/release?device=rf.test",
    ]


@pytest.mark.parametrize("name", ["", ".", "..", "lab/other", "lab?x"])
def test_rf_invalid_cloud_name(name):
    with pytest.raises(ValueError):
        RF("embeddedci:" + name, cloud_token="unused")
