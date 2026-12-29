"""LAN pairing (firmware 4.0.1+): the pair tool, and what an unpaired connection is told."""

from __future__ import annotations

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import embeddedci.benchpod.transport as transports
import embeddedci_mcp.session as session_mod
from embeddedci.benchpod import BenchPod, Wiring
from embeddedci.benchpod.errors import firmware_error
from embeddedci.benchpod.transport import client_identity
from embeddedci_mcp.guide import GUIDE, INSTRUCTIONS

from conftest import FakeTransport, call

OTHER = {"name": "ci-runner-1", "spki_sha256": "9b" * 32}


class PairingPod(FakeTransport):
    """A 4.0.1 pod: from the network an unpaired computer gets status only; pairing goes over USB or the cloud."""

    def __init__(self, *, network: bool, clients=None, pairing: bool = True) -> None:
        super().__init__()
        self.network, self.pairing = network, pairing
        self.clients = [dict(OTHER)] if clients is None else clients
        self.closed = 0

    def close(self) -> None:
        self.closed += 1

    def status(self):
        st = dict(super().status(), version="4.2.7", lan_pairing=self.pairing)
        if self.network:
            st["lan_paired"] = self._paired()
        return st

    def _paired(self) -> bool:
        return any(c["spki_sha256"] == client_identity.client_key_hash() for c in self.clients)

    def command(self, req):
        refused = self.network and (req["cmd"] == "lan_clients" or self.pairing and not self._paired())
        if refused and req["cmd"] not in ("status", "ping", "lan_tls"):
            self.requests.append(req)
            raise firmware_error("", cmd=req["cmd"], code="BP0081", values={"cmd": req["cmd"]})
        return super().command(req)

    def _cmd_lan_clients(self, req):
        if "add" in req:
            self.clients[:] = [c for c in self.clients if c["spki_sha256"] != req["spki_sha256"]]
            self.clients.append({"name": req["add"], "spki_sha256": req["spki_sha256"]})
        return {"pairing": self.pairing, "count": len(self.clients), "max": 32, "clients": list(self.clients)}


@pytest.fixture(autouse=True)
def _own_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(client_identity, "identity_dir", tmp_path)
    for var in ("BENCHPOD_CLIENT_KEY_PEM", "BENCHPOD_CLIENT_CERT", "BENCHPOD_CLIENT_KEY"):
        monkeypatch.delenv(var, raising=False)
    client_identity.reset()
    yield
    client_identity.reset()


@pytest.fixture
def bench(monkeypatch):
    """Pods by connection string; records how each was opened."""
    pods, opened = {}, []

    def factory(connection=None, *, transport=None, **kwargs):
        opened.append((connection if transport is None else "console", kwargs))
        return BenchPod(transport=transport or pods[connection], lease=False, wiring=Wiring.preset())

    monkeypatch.setattr(session_mod, "BenchPod", factory)
    return pods, opened


def test_an_unpaired_connect_says_so_and_only_that(bench):
    bench[0]["192.168.1.50"] = PairingPod(network=True)
    result = call("connect", connection="192.168.1.50")
    assert result["connected"] is True
    first = result["warnings"][0]
    for want in ("NOT PAIRED", "only status works", "BP0081", "USB-C", "pair(connection='usb')", "ask the user first"):
        assert want in first
    # What the pod refused for want of pairing says nothing about the bench.
    rest = " | ".join(result["warnings"][1:])
    assert "la_dir" not in rest and "pin directions" not in rest and "I/O voltage" not in rest
    assert any("NOT PAIRED" in w for w in call("status")["warnings"])


@pytest.mark.parametrize("fields", [
    {"lan_pairing": True, "lan_paired": True},
    {"lan_pairing": False, "lan_paired": False},
    {"lan_pairing": True},   # USB and the cloud: no pairing needed
    {},                      # firmware before 4.0.1
])
def test_no_pairing_warning_otherwise(connected, fields):
    real = connected.status
    connected.status = lambda: dict(real(), **fields)
    assert not any("PAIRED" in w for w in call("status")["warnings"])


def test_the_la_dir_warning_stays_for_a_held_pin(connected):
    session_mod.SESSION.require().pin_directions_status = "not sent: BP0031: LA3 is in use by gpio"
    assert any("la_dir(from_wiring=true)" in w for w in call("status")["warnings"])


def test_a_refused_tool_names_the_pair_tool(bench):
    bench[0]["192.168.1.50"] = PairingPod(network=True)
    call("connect", connection="192.168.1.50")
    with pytest.raises(ToolError) as info:
        call("gpio_pulse", la=3, width_s=0.001, count=5)
    msg = str(info.value)
    assert "PodNotPairedError" in msg and "BP0081" in msg and "pair(connection='usb')" in msg


def test_pair_over_usb_then_the_network_works(bench):
    pods, opened = bench
    clients = [dict(OTHER)]
    pods["192.168.1.50"] = PairingPod(network=True, clients=clients)
    usb = pods["usb"] = PairingPod(network=False, clients=clients)
    call("connect", connection="192.168.1.50")
    result = call("pair", name="my laptop")
    assert result["paired"] and result["name"] == "my-laptop" and result["pairing_required"]
    assert result["count"] == 2 and result["computers"] == ["ci-runner-1", "my-laptop"]
    assert opened[-1][0] == "usb" and opened[-1][1]["lease"] is False
    assert usb.closed == 1
    assert session_mod.SESSION.connection == "192.168.1.50"   # the session is left as it was
    again = call("connect", connection="192.168.1.50", la_voltage=3.3)
    assert not any("PAIRED" in w for w in again["warnings"])


def test_pair_never_touches_the_pairing_switch_or_other_computers(bench):
    usb = bench[0]["usb:benchpod-baea06"] = PairingPod(network=False)
    call("pair", connection="usb:benchpod-baea06")
    call("pair", connection="usb:benchpod-baea06")   # again: no second entry
    assert not [r for r in usb.requests if r["cmd"] == "lan_policy"]
    assert not [r for r in usb.requests if "remove" in r or "clear" in r]
    assert OTHER in usb.clients and len(usb.clients) == 2


def test_pair_through_the_cloud_takes_the_devices_lease(bench):
    pods, opened = bench
    pods["embeddedci:bench-1"] = PairingPod(network=False)
    assert call("pair", connection="embeddedci:bench-1")["paired"]
    assert opened[-1][1]["lease"] is True


def test_pair_on_the_open_usb_connection_uses_it(bench):
    pods, opened = bench
    usb = pods["usb"] = PairingPod(network=False)
    usb.usb_net = True
    call("connect", connection="usb", la_voltage=3.3)
    assert call("pair")["paired"]
    assert len(opened) == 1 and usb.closed == 0


@pytest.mark.parametrize("connection", ["192.168.1.50", "benchpod-baea06.local", "discover"])
def test_pair_refuses_a_network_address(bench, connection):
    with pytest.raises(ToolError, match="does not take pairing from the network"):
        call("pair", connection=connection)
    assert bench[1] == []


def test_pair_uses_the_console_when_usb_networking_is_off(bench, monkeypatch):
    # Wi-Fi on the pod turns USB networking off: 'usb' then goes to its network address, where the pod
    # refuses pairing although the cable is plugged in.
    pods, opened = bench
    clients = []
    lan = pods["usb:benchpod-baea06"] = PairingPod(network=True, clients=clients)
    lan.usb_lan_fallback = "the pod's USB network is off (Wi-Fi is configured) or down"
    console, asked = PairingPod(network=False, clients=clients), []
    monkeypatch.setattr(transports, "SerialTransport", lambda device, **kw: asked.append((device, kw["pod"])) or console,
                        raising=False)
    assert call("pair", connection="usb:benchpod-baea06")["paired"]
    assert asked == [("", "benchpod-baea06")]
    assert [o[0] for o in opened] == ["usb:benchpod-baea06", "console"]
    assert lan.closed and console.closed
    assert not [r for r in lan.requests if r["cmd"] == "lan_clients"]


def test_pair_says_when_pairing_is_switched_off(bench):
    usb = bench[0]["usb"] = PairingPod(network=False, pairing=False)
    result = call("pair")
    assert result["paired"] and result["pairing_required"] is False
    assert "switched off" in result["note"] and usb.pairing is False


def test_the_tool_and_the_guides_say_what_pairing_changes():
    import anyio

    from embeddedci_mcp.server import mcp

    tool = next(t for t in anyio.run(mcp.list_tools) if t.name == "pair")
    assert "WHO CAN CONTROL THE POD" in tool.description and "never turns" in tool.description
    assert tool.annotations.destructiveHint is True
    assert "BP0081" in INSTRUCTIONS and "pair" in INSTRUCTIONS
    assert "pair(connection='usb')" in GUIDE
