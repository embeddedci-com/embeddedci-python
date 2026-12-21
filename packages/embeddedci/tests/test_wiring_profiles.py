"""Wiring profiles stored on the pod (firmware wiring_store.h): loading, saving in pieces, revision
conflicts, the default, power-on with a profile, and the error codes on refusals."""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional

import pytest

from embeddedci.benchpod import BenchPod, Wiring
from embeddedci.benchpod.errors import FirmwareError, WiringError, firmware_error


class ProfilePod:
    """A fake pod transport that stores wiring profiles like the firmware does."""

    def __init__(self, profiles: Optional[Dict[str, dict]] = None, default: str = "") -> None:
        self.profiles: Dict[str, bytes] = {n: json.dumps(p).encode() for n, p in (profiles or {}).items()}
        self.revs: Dict[str, int] = {n: 1 for n in self.profiles}
        self.default = default or next(iter(self.profiles), "")
        self.commands: List[dict] = []
        self.la_mv: Optional[int] = None
        self.rails = {1: False, 2: False}
        self._up = b""
        self._up_name = ""
        self._if_rev: Optional[int] = None

    def status(self) -> Dict[str, Any]:
        return {"board": "stm32h563", "adc_bits": 16, "caps": []}

    def ping(self) -> Any:
        return "pong"

    def close(self) -> None:
        pass

    def target_power(self, efuse: int, on: bool, delay_ms: int = 0) -> None:
        self.rails[efuse] = on

    def _fail(self, code: str, msg: str, cmd: str, **values: Any) -> None:
        raise firmware_error(msg, cmd=cmd, code=code, values=values)

    def command(self, req: dict) -> Any:
        self.commands.append(req)
        verb, name = req["cmd"], req.get("name", "")
        if verb == "wiring_list":
            return {"default": self.default or None,
                    "profiles": [{"name": n, "rev": self.revs[n], "bytes": len(b)} for n, b in self.profiles.items()],
                    "max_profiles": 16, "max_bytes": 4096, "free_bytes": 10000}
        if verb == "wiring_get":
            if name not in self.profiles:
                self._fail("BP0007", "no such profile", verb, name=name)
            data, off = self.profiles[name], req.get("offset", 0)
            piece = data[off:off + 600]
            return {"name": name, "rev": self.revs[name], "total": len(data), "offset": off,
                    "data_b64": base64.urlsafe_b64encode(piece).decode().rstrip("=")}
        if verb == "wiring_put":
            b64 = req["data_b64"]
            piece = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
            if req["offset"] == 0:
                self._up, self._up_name, self._if_rev = b"", name, req.get("if_revision")
            self._up += piece
            if len(self._up) < req["total"]:
                return {"name": name, "received": len(self._up), "total": req["total"]}
            if self._if_rev is not None and self._if_rev != self.revs.get(name, 0):
                self._fail("BP0009", "profile changed since it was loaded", verb, name=name,
                           rev=self.revs.get(name, 0))
            self.profiles[name] = self._up
            self.revs[name] = self.revs.get(name, 0) + 1
            self.default = self.default or name
            return {"name": name, "rev": self.revs[name], "default": self.default == name}
        if verb == "wiring_default":
            if req.get("clear"):
                self.default = ""
                return {"default": None}
            if name not in self.profiles:
                self._fail("BP0007", "no such profile", verb, name=name)
            self.default = name
            return {"default": name}
        if verb == "wiring_delete":
            if name == self.default:
                self._fail("BP0013", "cannot delete the default profile", verb, name=name)
            del self.profiles[name]
            return {"name": name, "deleted": True}
        if verb == "la_pull" and "la" in req:
            on = req.get("pull", "off") != "off"
            d = "down" if req["la"] in (7, 8) else "up"
            return {"la": req["la"], "ohms": "4.7k", "state": d if on else "off", "dirs": [d],
                    "pullups_available": True}
        if verb == "la_voltage":
            if "mv" in req:
                self.la_mv = req["mv"]
            return {"mv": self.la_mv or 0, "st": 1}
        if verb == "target_status":
            return {f"efuse{n}": {"enabled": self.rails[n], "fault": False, "valid": True} for n in (1, 2)}
        if verb == "target_power":
            self.rails[req["efuse"]] = req["enabled"] is True
            return {"efuse": req["efuse"], "enabled": req["enabled"], "delay_ms": 0}
        return {}

    def sent(self, verb: str) -> List[dict]:
        return [c for c in self.commands if c["cmd"] == verb]


K66 = {"version": 2, "la_mv": 1800, "efuse": 2, "uart_rx": 3, "uart_tx": 2}
NRF = {"version": 2, "la_mv": 3300, "efuse": 1, "swd_swclk": 11, "swd_swdio": 12}


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for var in ("BENCHPOD_WIRING", "BENCHPOD_WIRING_PROFILE", "BENCHPOD_WIRING_SOURCE"):
        monkeypatch.delenv(var, raising=False)


def test_the_pods_default_profile_is_loaded():
    pod = ProfilePod({"k66": K66, "nrf": NRF}, default="nrf")
    w = BenchPod(transport=pod, lease=False).wiring
    assert (w.source, w.profile_name, w.profile_rev, w.swd_swclk, w.uart_rx) == ("pod", "nrf", 1, 11, None)


def test_a_named_profile_is_loaded_and_a_missing_one_raises():
    pod = ProfilePod({"k66": K66, "nrf": NRF}, default="nrf")
    assert BenchPod(transport=pod, lease=False, wiring_profile="k66").wiring.uart_rx == 3
    with pytest.raises(FirmwareError, match="no wiring profile 'nope'"):
        _ = BenchPod(transport=pod, lease=False, wiring_profile="nope").wiring


def test_a_pod_without_profiles_wires_nothing():
    w = BenchPod(transport=ProfilePod(), lease=False).wiring
    assert w == Wiring() and w.source == "pod"


def test_a_file_and_a_profile_name_together_is_an_error(monkeypatch):
    with pytest.raises(ValueError, match="not both"):
        BenchPod(transport=ProfilePod(), lease=False, wiring={"version": 2}, wiring_profile="k66")
    monkeypatch.setenv("BENCHPOD_WIRING", "wiring.json")
    with pytest.raises(ValueError, match="not both"):
        BenchPod(transport=ProfilePod(), lease=False, wiring_profile="k66")


def test_a_big_profile_goes_both_ways_in_pieces():
    sigs = [{"name": f"S{i}", "la": i + 1, "description": "d" * 80} for i in range(14)]
    pod = ProfilePod({"default": {"version": 2}})
    bp = BenchPod(transport=pod, lease=False)
    saved = bp.save_wiring({"version": 2, "signals": sigs}, name="big")
    assert len(pod.sent("wiring_put")) > 1 and saved.profile_name == "big" and saved.profile_rev == 1
    bp2 = BenchPod(transport=pod, lease=False, wiring_profile="big")
    assert len(bp2.wiring.signals) == 14 and len(pod.sent("wiring_get")) > 1


def test_saving_the_loaded_profile_checks_its_revision():
    pod = ProfilePod({"k66": K66})
    bp = BenchPod(transport=pod, lease=False)
    assert bp.wiring.profile_rev == 1                                       # loaded now, at rev 1
    other = BenchPod(transport=pod, lease=False)
    other.save_wiring(other.wiring.with_changes(uart_baud=9600))          # someone else saves k66
    with pytest.raises(FirmwareError) as exc:
        bp.save_wiring(bp.wiring.with_changes(uart_baud=19200))
    err = exc.value
    assert err.code == "BP0009" and err.values == {"name": "k66", "rev": 2}
    assert isinstance(err, WiringError) and err.name == "k66"
    assert "load it again" in str(err) and err.docs_url.endswith("#BP0009")
    bp.load_wiring("k66")
    assert bp.save_wiring(bp.wiring.with_changes(uart_baud=19200)).profile_rev == 3


def test_saving_under_a_name_does_not_change_the_default():
    pod = ProfilePod({"k66": K66})
    bp = BenchPod(transport=pod, lease=False)
    bp.save_wiring(NRF, name="nrf")
    assert pod.default == "k66" and bp.wiring.profile_name == "nrf"
    assert bp.set_default_wiring("nrf") == "nrf" and pod.default == "nrf"
    assert bp.wiring_profiles()["default"] == "nrf"


def test_deleting_the_default_is_refused_with_its_code():
    pod = ProfilePod({"k66": K66, "nrf": NRF}, default="k66")
    bp = BenchPod(transport=pod, lease=False)
    with pytest.raises(FirmwareError) as exc:
        bp.delete_wiring("k66")
    assert exc.value.code == "BP0013" and isinstance(exc.value, WiringError)
    bp.delete_wiring("nrf")
    assert "nrf" not in pod.profiles


def test_power_on_applies_the_profile_first():
    pod = ProfilePod({"k66": K66, "nrf": NRF}, default="nrf")
    bp = BenchPod(transport=pod, lease=False)
    bp.power_on(wiring_profile="k66")
    assert pod.la_mv == 1800 and pod.rails[2] is True
    tp = pod.sent("target_power")[-1]
    assert tp["profile"] == "k66" and tp["efuse"] == 2
    # A powered board never gets its I/O voltage changed by the next power_on.
    with pytest.raises(Exception, match="power it off first"):
        bp.power_on("external", wiring_profile="nrf")


def test_power_on_with_nothing_wired_needs_a_rail():
    with pytest.raises(ValueError, match="sets no power supply"):
        BenchPod(transport=ProfilePod(), lease=False).power_on()


def test_power_on_sets_the_profiles_pull_resistors():
    pod = ProfilePod({"nrf": {**NRF, "pulls": [2, 1]}}, default="nrf")
    bp = BenchPod(transport=pod, lease=False)
    assert bp.wiring.pulls == (1, 2)
    bp.power_on()
    sets = {c["la"]: c["pull"] for c in pod.sent("la_pull")}
    assert sets == {1: "up", 2: "up", 3: "off", 4: "off", 5: "off", 6: "off", 7: "off", 8: "off"}
    # Sent before the rail goes on.
    order = [c["cmd"] for c in pod.commands]
    assert order.index("target_power") > max(i for i, c in enumerate(order) if c == "la_pull")


def test_power_on_leaves_the_pulls_without_the_key():
    pod = ProfilePod({"nrf": NRF}, default="nrf")
    bp = BenchPod(transport=pod, lease=False)
    bp.power_on()
    assert pod.sent("la_pull") == []


def test_power_on_applies_the_pulls_at_1v8():
    pod = ProfilePod({"k66": {**K66, "pulls": [1]}}, default="k66")
    bp = BenchPod(transport=pod, lease=False)
    bp.power_on()
    sets = {c["la"]: c["pull"] for c in pod.sent("la_pull")}
    assert sets == {1: "up", 2: "off", 3: "off", 4: "off", 5: "off", 6: "off", 7: "off", 8: "off"}


def test_pulls_key():
    w = Wiring.from_dict({"version": 2, "pulls": [3, 1, 3]})
    assert w.pulls == (1, 3) and w.to_dict()["pulls"] == [1, 3]
    assert "pulls" not in Wiring().to_dict()
    with pytest.raises(ValueError, match=r"pulls\[0\] must be an LA channel with a pull resistor"):
        Wiring(pulls=[9])
    assert not Wiring(i2c_sda=7, pulls=[]).warnings()
    assert Wiring(i2c_sda=7, pulls=[7]).warnings()
    assert not Wiring(la_mv=1800, pulls=[1]).warnings()


def test_connect_sets_the_io_voltage_from_the_pods_profile():
    pod = ProfilePod({"nrf": NRF}, default="nrf")
    bp = BenchPod(transport=pod, lease=False)
    assert bp.wiring.source == "pod"   # loaded, as connect does to send the pin directions
    bp._auto_la_voltage()
    assert pod.la_mv == 3300
    # A voltage the pod already has is never changed.
    pod.la_mv = 1800
    bp._auto_la_voltage()
    assert pod.la_mv == 1800


def test_connect_leaves_the_voltage_without_one_in_the_profile_or_for_a_dict_profile():
    pod = ProfilePod({"bare": {"version": 2, "uart_rx": 5}}, default="bare")
    bp = BenchPod(transport=pod, lease=False)
    _ = bp.wiring
    bp._auto_la_voltage()
    assert not pod.la_mv
    bp2 = BenchPod(transport=ProfilePod(), lease=False, wiring={"version": 2, "la_mv": 3300})
    bp2._auto_la_voltage()
    assert bp2.transport.sent("la_voltage") == []   # type: ignore[attr-defined]


def test_j1_activation_and_deactivation():
    pod = ProfilePod()
    bp = BenchPod(transport=pod, lease=False)
    bp.save_wiring(name="board", wiring={"version": 2, "j1_3v3": True, "can_enabled": True})
    bp.set_default_wiring("board")
    active = BenchPod(transport=pod, lease=False).wiring
    assert active.j1_3v3 and active.can_enabled and not active.j1_1v8
    bp.clear_default_wiring()
    assert not pod.default and "board" in pod.profiles
    assert not BenchPod(transport=pod, lease=False).wiring.j1_3v3


def test_reconnect_never_drives_an_inactive_or_stale_voltage():
    pod = ProfilePod({"active": NRF, "draft": NRF}, default="active")
    bp = BenchPod(transport=pod, lease=False, wiring_profile="draft")
    assert bp.wiring.profile_name == "draft"
    bp._auto_la_voltage()
    assert not pod.la_mv
    bp.load_wiring("active")
    pod.revs["active"] += 1
    bp._auto_la_voltage()
    assert not pod.la_mv
    bp.load_wiring()
    bp.clear_default_wiring()
    bp._auto_la_voltage()
    assert not pod.la_mv


def test_j1_profiles_use_all_channels_and_preserve_explicit_down():
    class J1Pod(ProfilePod):
        def command(self, req: dict) -> Any:
            reply = super().command(req)
            if req["cmd"] == "wiring_list":
                reply["j1_profiles"] = True
            return reply

    pod = J1Pod({"active": {"version": 2, "la_mv": 3300, "pulls": [7, 14]}})
    bp = BenchPod(transport=pod, lease=False)
    assert bp.wiring.pull_directions() == {7: "up", 14: "up"}
    bp._auto_la_voltage()
    assert not pod.la_mv
    bp.save_wiring({"version": 2, "la_mv": 3300, "pulls": {"7": "down", "14": "up"}}, name="draft")
    assert json.loads(pod.profiles["draft"])["pulls"] == {"7": "down", "14": "up"}


class J1Pod(ProfilePod):
    def status(self) -> Dict[str, Any]:
        return {**super().status(), "features_rev": 7, "hw": ["vref_out"], "board_rev": "v4"}

    def command(self, req: dict) -> Any:
        reply = super().command(req)
        if req["cmd"] == "wiring_list":
            reply["j1_profiles"] = True
        return reply


def test_j1_profile_with_pulls_needs_la_mv_before_anything_is_sent():
    pod = J1Pod()
    bp = BenchPod(transport=pod, lease=False)
    with pytest.raises(ValueError, match="pulls need la_mv"):
        bp.save_wiring({"version": 2, "pulls": [1, 2]}, name="bad")
    assert not pod.sent("wiring_put")
    bp.save_wiring({"version": 2, "la_mv": 3300, "pulls": [1, 2]}, name="good")
    bp.save_wiring({"version": 2, "pulls": []}, name="nopulls")   # no pulls: nothing to switch


def _j1_bp(**kw):
    pod = J1Pod(kw.pop("profiles", None) or {}, default=kw.pop("default", ""))
    return pod, BenchPod(transport=pod, lease=False, **kw)


def test_j1_pod_builds_j1_profiles_for_the_constructor_and_the_setter():
    from embeddedci.benchpod.wiring import _J1Wiring

    pod, bp = _j1_bp(wiring={"version": 2, "la_mv": 3300, "pulls": [7, 8, 11]})
    assert isinstance(bp.wiring, _J1Wiring)
    # a list means the J1 table's direction (up) when the caller gave a dict
    assert bp.wiring.pull_directions() == {7: "up", 8: "up", 11: "up"}
    bp.wiring = {"version": 2, "la_mv": 3300, "pulls": {"9": "down", "13": "up"}}
    assert isinstance(bp.wiring, _J1Wiring) and bp.wiring.pull_directions() == {9: "down", 13: "up"}
    # a plain Wiring object keeps the directions it meant (7/8 pull down there)
    bp.wiring = Wiring(la_mv=3300, pulls=[7, 8])
    assert isinstance(bp.wiring, _J1Wiring) and bp.wiring.pull_directions() == {7: "down", 8: "down"}
    saved = bp.save_wiring(name="mine")
    assert json.loads(pod.profiles["mine"])["pulls"] == {"7": "down", "8": "down"}
    assert saved.pull_directions() == {7: "down", 8: "down"}


def test_plain_pod_keeps_plain_profiles():
    from embeddedci.benchpod.wiring import _J1Wiring

    bp = BenchPod(transport=ProfilePod(), lease=False, wiring={"version": 2, "la_mv": 3300, "pulls": [7]})
    assert not isinstance(bp.wiring, _J1Wiring) and bp.wiring.pull_directions() == {7: "down"}
    with pytest.raises(ValueError):
        bp.wiring = {"version": 2, "la_mv": 3300, "pulls": [10]}   # LA9-LA14 have no pull on this pod


@pytest.mark.parametrize("mv", [3300, 5000])
def test_power_on_applies_and_resets_every_j1_pull(mv):
    pod, bp = _j1_bp(wiring={"version": 2, "la_mv": mv, "supply": "5v", "pulls": {"10": "down", "2": "up"}})
    bp.power_on()
    sent = {c["la"]: c["pull"] for c in pod.sent("la_pull") if "pull" in c}
    assert sent[10] == "down" and sent[2] == "up"
    assert all(sent[la] == "off" for la in range(1, 15) if la not in (2, 10))
    assert sorted(sent) == list(range(1, 15))
