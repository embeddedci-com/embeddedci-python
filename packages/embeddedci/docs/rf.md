# BenchPod RF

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
It leases the agent per test and renews every third of the TTL. A plain
`RF()` client may inspect inventory and capabilities without a lease. Use
`client.acquire("owner")` before operating radios. A lost renewal invalidates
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
