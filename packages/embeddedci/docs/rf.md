# EmbeddedCI RF

Import `RF` from `embeddedci.rf`, alongside `BenchPod` from `embeddedci.benchpod`
and `AIVision` from `embeddedci.aivision`. Each product has a separate connection
and lease. The RF agent controls Wi-Fi and BLE together. Actuator operations
remain available through the existing AI Vision API.

The [combined example](../examples/rf_echo.py) exercises the physical AP,
station and GATT peer. Use `rf.has("wifi.ap")` for capability checks and
`rf.radios(kind="wifi")` for per-radio inventory. Select by role when exactly
one device implements it, or by ID with `rf.wifi("wifi2")`. Choose a lease
at construction with `lease`, `lease_ttl_s` and `lease_wait`, or use
`acquire_lease`, `lease()` and `release_lease()` for explicit control.

Install the SDK with the discovery and pytest extras. Set `RF_CONNECTION` to
an HTTPS origin or `discover` (exactly one local agent). Set `RF_TOKEN` to
the provisioned bearer token. For a private CA set `RF_CA_FILE` to its trusted
PEM file. Trust the device identity out of band. Discovery only supplies a host.
Use numeric loopback for local HTTP tests. LAN connections require TLS.

```python
from embeddedci.rf import RF

with RF(lease="bench/echo") as rf:
    print(rf.status())
    ble = rf.ble()
    dut = ble.find_one(name="BP-Pi4")
    with ble.connect(dut, timeout=20, max_attempts=3) as link:
        echo = link.discover().characteristic("8d1fa002-1832-4ea6-9eb2-17c7529025db")
        with echo.notifications() as events:
            echo.write(b"test")
            assert events.next(timeout=2).value == echo.read() == b"test"
```

The `rf` pytest fixture uses the same environment or `--rf` and `--rf-token`.
It skips unconfigured benches, accepts the `rf` ini option and `--rf-lease`,
and leases the agent per session and renews every third of the TTL. A plain
`RF()` client may inspect inventory and capabilities without a lease. Use
`client.acquire_lease("owner")` before operating radios. A lost renewal invalidates
the session. Writes are never retried automatically.

Call `link.pair(level=2)` for encryption. Verify the returned security level
and bond flag. After disconnect, `ble.unpair(dut)` clears only that target's
peer-side bond. Clean up the DUT separately. Nordic keys in RAM may be lost
on reset. Use `link.drop("terminate")` for a controlled disconnect or
`link.drop("silent")` to turn the dedicated radio stack off and back on.
Silent drop requires an exclusive link.

```python
def test_setup_network(rf, test_password):
    wifi = rf.wifi()
    (network,) = wifi.scan(ssid="BP-Test")
    with wifi.connect(network, passphrase=test_password) as station:
        assert station.status()["ipv4"]
```

A second dedicated agent can host the fixture with
`with wifi.ap("BP-Test", passphrase=key, security="wpa2-psk") as ap:`.
Pass `ap.nonce` to the station's `echo` method over the test control channel.
Call `ap.status()` for authorized clients and DHCP addresses. Supply only
ephemeral lab credentials. Do not use a management network for these tests.
The simulated station SSID is BP-Test with passphrase benchpod-test.

After a scan, call `ble.marker(250)` to pulse the Nordic P0.29 pin for a
requested 250 µs before automatic event pulses resume. Capture that pin
alongside the DUT trace to align events. The HTTP response acknowledges
the command. It does not measure pulse timing.

For offline analysis, `embeddedci.rf.sc16_power(iq_bytes)` accepts
single-channel SDR-M2 little-endian IQ and returns sample count, rail hits
and integrated power in dBFS. Specify the actual sample full scale and a
measured `reference_dbm` for the exact receive path to obtain dBm. Zero or
clipped captures have no dBm result. Never mix interleaved receive channels.


`WiFiAuthError` means the supplicant reported an authentication rejection.
`WaitTimeout` means the operation deadline expired. Both cases require a
fresh scan before a new association. Use `ble.find_one(address_type="random")`
to filter random addresses. Identity resolving keys stay on the RF host.

With an idle agent, `rf.firmware()` returns the current Nordic version and
the operator-staged image metadata. With a fresh lease, use
`rf.update_firmware(expected_sha256, verify_only=True)` to check the expected
digest without flashing. For installation, put the configured peer into USB
DFU using its side RESET and call `rf.update_firmware(expected_sha256)` under
a new lease. Check the running version after re-enumeration. A lost response
may mean a transfer completed, so inspect before retrying.

## NB-IoT and SDR preview (board coming soon)

These tests require a matching preview agent running with `-sim`. The agent
provides a deterministic API fixture for backend="sim". No waveform processing, subscriber
authentication, physical measurement or network access takes place in this fixture. The
current Wi-Fi and BLE hardware cannot host an NB-IoT cell.

Use the same RF token and lease as above. For local simulation, point
`RF_CONNECTION` at `http://127.0.0.1:8444` and use the simulator’s token in
`RF_TOKEN`. Save the tests below in `test_cell.py` and run
`python -m pytest -q test_cell.py`.

```python
def test_echo(rf):
    assert rf.has("nbiot.sim")
    with rf.nbiot().cell(profile="lab-echo", backend="sim") as cell:
        ue = cell.wait_attached(device="dut-a", timeout=5)
        assert ue.authenticated and ue.apn == "lab"
        cell.simulate_udp(device=ue.device, payload=b"reading")
        uplink = cell.recv_udp(device=ue.device)
        assert uplink.source_ip == ue.ipv4
        assert uplink.payload == b"reading"
        assert cell.wait_echo(device=ue.device).payload == uplink.payload


def test_rejection(rf):
    with rf.nbiot().cell(profile="lab-reject", backend="sim") as cell:
        assert cell.wait_rejected(device="dut-a").cause == 2


def test_power(rf):
    capture = rf.sdr().capture(center_hz=900_000_000, sample_rate_hz=1_920_000, samples=1024)
    assert capture.simulated
    assert -6.1 < capture.measure_power()["dbfs"] < -6.0
```

Select by ID with `rf.nbiot("sdr1")` or `rf.sdr("sdr1")` when more than one
radio matches. The cell context starts immediately and closes on exit.
Closing the session leaves the enclosing lease intact. A released lease
invalidates all of its cell handles. Backend selection is mandatory and
`conducted` is unavailable on the simulator.

| Operation | Result |
| --- | --- |
| `cell.status()`, `cell.devices()` | Session snapshot or list of frozen CellDevice values |
| `cell.wait_attached(device=...)` | Device, AttachRejected with cause, or WaitTimeout |
| `cell.disconnect(device=...)`, `cell.wait_detached(device=...)` | Drop simulated bearer, then check detached state |
| `cell.events()`, `cell.wait_for("attached")` | Session events since creation, including fast attaches. Lost history raises EventGap |
| `cell.send_udp(device=..., payload=...)` | Queue a downlink, readable with recv_udp using direction="downlink" |
| `sdr.images()`, `sdr.image()` | Read-only fixture inventory and active entry |
| `capture.spectrum()` | Frequency (Hz) and bin magnitude (dBFS) lists. Requires the analysis extra |

The simulated gateway uses UDP port 7 and accepts at most 512 payload bytes.
Each direction holds 32 pending datagrams. Drain both uplink and echo queues
before sending more. A receive consumes one datagram. A lost reply can leave
the operation outcome unknown. Never assume it is safe to repeat a write.
A capture is exclusive with a cell and returns 1 to 65536 single-channel
little-endian SC16 pairs. The fixture generates a half-scale tone at one
quarter of the sample rate above centre. There is no dBm calibration.

### Optional NB-IoT IQ backend

For an agent built with the simulation package available, start the agent
with `-sim -iq-python /absolute/path/to/venv/bin/python`. This interpreter
must have the BenchPod NB-IoT model installed. Only the agent host needs
the DSP dependencies. Check the selected radio for `nbiot.iq`.
The following tests run through the agent with the regular pytest fixture.

```python
def test_iq_payload(rf):
    assert rf.has("nbiot.iq")
    with rf.nbiot().cell(profile="lab-echo", backend="iq", timeout=60) as cell:
        ue = cell.wait_attached(device="dut-a")
        assert ue.authenticated
        before = cell.status()["subframes"]
        cell.simulate_udp(device=ue.device, payload=b"temp=21")
        packet = cell.recv_udp(device=ue.device)
        assert packet.source_ip == ue.ipv4
        assert packet.payload == b"temp=21"
        assert cell.wait_echo(device=ue.device).payload == packet.payload
        assert cell.status()["subframes"] > before


def test_wrong_sim(rf):
    with rf.nbiot().cell(profile="lab-bad-sim", backend="iq", timeout=60) as cell:
        device = cell.wait_rejected(device="dut-a")
        assert device.reason == "authentication_failed"
        assert not device.authenticated and device.ipv4 is None
```

The IQ worker runs random access, RRC, test-SIM authentication, NAS security,
bearer activation and protected UDP through a simulated radio. Opening the
cell waits for the attach outcome. Request an appropriate startup timeout.
The simulated clock advances during operations and pauses between them.
A call to simulate_udp waits for the modeled round trip. recv_udp and
wait_echo consume the independently decoded packets. No host relay is used.

lab-reject tests an unknown subscriber with cause 2. lab-bad-sim exercises
an authentication failure after the challenge. AttachRejected.reason
distinguishes them even when no numeric cause exists. The simulation
assumes cell configuration and ideal timing. It does not establish real
modem compatibility, RF performance or real-time scheduling.

## Registered RF agents

Set `RF_CONNECTION=embeddedci:radio-lab` to use the same target from Python,
pytest and MCP. Run `benchpod login` or set `BENCHPOD_API_KEY` to an API key
with the **Control RF** scope. GitHub Actions can use the same OIDC exchange
as BenchPod with the agent allowed for that repository. No LAN token is sent.
The RF server routes and a paired agent are required.

```python
from embeddedci.rf import RF

with RF("embeddedci:radio-lab", lease="udp-smoke", lease_wait=10) as rf:
    assert rf.has("nbiot.iq")
    with rf.nbiot().cell(profile="lab-echo", backend="iq", timeout=60) as cell:
        ue = cell.wait_attached(device="dut-a")
        assert ue.authenticated
        cell.simulate_udp(device=ue.device, payload=b"hello")
        assert cell.wait_echo(device=ue.device).payload == b"hello"
```

Use `lab-bad-sim` to exercise authentication failure and `lab-reject` for
an unknown subscriber. The simulated subscribers, IP bearer and IQ samples
stay in software. The MCP tools `rf_nbiot_iq` and `rf_iq_power` return test
results without exporting packet contents. The power tool measures a separate
synthetic tone in dBFS.
