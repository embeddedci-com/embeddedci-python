"""Digital board v4 (firmware board_caps.h): 5 V I/O and pin 21 (``set_la_voltage(5.0)``,
:attr:`LaVoltage.vref_out`), and pulls with a direction and a strength on every channel. A pod
without the ``vref_out`` fact behaves as before: 5.0 is refused before anything is sent."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from embeddedci.benchpod import BenchPod, FirmwareError, Wiring
from embeddedci.benchpod.errors import firmware_error


class Pod:
    def __init__(self, v4: bool, features_rev: int = 7, rev: str = "v4") -> None:
        self.v4 = v4
        self.rev = rev
        self.features_rev = features_rev
        self.sent: List[Dict[str, Any]] = []
        self.mv = 0
        self.pin21_mv = 3300
        self.five_v_ok = True
        self.pulls: Dict[int, tuple] = {}
        self.held = ""              # la query: a pull held off ("pin21_down", ...)
        self.subset = True          # firmware with la_pins "la"
        self.too_large = False      # the full la_pins listing does not fit one reply
        self.dut = False            # pin 21 from the DUT (la_voltage vref)
        self.dut_rail_mv = 3280     # what the DUT's rail puts on pin 21 (0: off)
        self.dut_after = 0          # refuse BP0096 for this many la_voltage vref=dut calls first
        self.powered = False

    def status(self) -> Dict[str, Any]:
        hw = ["nrst_pin"] + (["vref_out"] if self.v4 else [])
        return {"board": "stm32h563", "adc_bits": 16, "version": "3.10.13", "features_rev": self.features_rev,
                "gateware": 58, "fpga_image": "deep", "hw": hw, "board_rev": self.rev if self.v4 else "v3"}

    def ping(self) -> Any:
        return "pong"

    def close(self) -> None:
        pass

    def _vref(self) -> Dict[str, Any]:
        if self.dut:
            return {"source": "dut", "set_mv": 0, "mv": self.dut_rail_mv,
                    "state": "ok" if self.dut_rail_mv >= 1650 else "dut_missing", "up": self.dut_rail_mv >= 1650}
        src = "5v" if self.mv == 5000 else "bank"
        return {"source": src, "set_mv": 5000 if src == "5v" else (self.mv or 3300), "mv": self.pin21_mv,
                "state": "ok", "up": True}

    def command(self, req: dict) -> Any:
        if req.get("cmd") == "status":
            return self.status()
        self.sent.append(req)
        if req["cmd"] == "target_power":
            self.powered = bool(req.get("enabled"))
            return {"supply": "5v", "enabled": self.powered}
        if req["cmd"] == "target_status":
            return {"efuse1": {"enabled": self.powered}, "efuse2": {"enabled": False}, "status_supported": True,
                    "supplies": {"5v": {"enabled": self.powered}, "external": {"enabled": False}}}
        if req["cmd"] == "la_voltage":
            if req.get("vref") == "dut":
                if self.dut_after > 0 or self.dut_rail_mv < 1650:
                    self.dut_after -= 1
                    raise firmware_error("", cmd="la_voltage", code="BP0096", values={"mv": self.dut_rail_mv})
                self.dut = True
            elif req.get("vref") == "pod":
                self.dut = False
            if "mv" in req:
                if req["mv"] == 5000 and not self.v4:
                    raise firmware_error("la voltage must be 1800 or 3300 (mv)", cmd="la_voltage")
                if req["mv"] == 5000 and not self.five_v_ok:
                    raise firmware_error("5 V did not come up on pin 21 (4120 mV); check the USB supply",
                                         cmd="la_voltage", code="BP0028", values={"mv": 4120})
                self.mv = req["mv"]
                self.pin21_mv = 4920 if self.mv == 5000 else self.mv
            out: Dict[str, Any] = {"mv": self.mv, "st": 1, "readback_mv": 3300 if self.mv == 5000 else self.mv}
            if self.v4:
                out["vref_out"] = self._vref()
            return out
        if req["cmd"] == "la_pull":
            la = req["la"]
            want = req.get("pull")   # None: a query
            if want is None:
                pass
            elif want != "off":
                self.pulls[la] = (want, "2.2k" if la in (1, 2) else "10k")
            else:
                self.pulls.pop(la, None)
            d, s = self.pulls.get(la, ("off", "none"))
            ohms = {"2.2k": "2.2k", "10k": "10k", "none": "10k"}[s]
            out = {"la": la, "ohms": ohms, "state": d, "dirs": ["up", "down"], "strength": s,
                   "strengths": ["10k", "2.2k", "both"], "pullups_available": True}
            if self.held and d != "off":
                out.update(pullup=0, state="off", held=self.held)
            return out
        if req["cmd"] == "la_pins":
            want = req.get("la") if self.subset else None
            if want is None and self.too_large:
                raise firmware_error("", cmd="la_pins", code="BP0054", values={"bytes": 1900, "limit": 1791})
            pins = [self._entry(n) for n in range(1, 15) if want is None or n in want]
            return {"pins": pins, "pull_dirs": ["up", "down"], "levels": None}
        if req["cmd"] in ("la_dir", "gpio"):   # the same entries, without pull_dirs
            las = req["la"] if isinstance(req["la"], list) else [req["la"]]
            return {"pins": [self._entry(n) for n in las]}
        raise AssertionError(req)

    @staticmethod
    def _entry(n: int) -> Dict[str, Any]:
        return {"la": n, "function": "none", "gpio": None, "level": None,
                "pull": {"dir": "up", "ohms": "10k", "on": False}}


def _bp(v4: bool, features_rev: int = 7, rev: str = "v4") -> "tuple[BenchPod, Pod]":
    pod = Pod(v4, features_rev, rev)
    return BenchPod(transport=pod, lease=False, wiring={"version": 2}), pod


def test_capabilities_say_v4():
    bp, _ = _bp(True)
    assert bp.capabilities.vref_out
    assert bp.supports("la_5v") and bp.supports("la_pull_strength")
    old, _ = _bp(False)
    assert not old.capabilities.vref_out
    assert not old.supports("la_5v") and not old.supports("la_pull_strength")


def test_board_rev_v3r4_still_counts_as_v4():
    # v3r4 = the pre-rename name of v4, what firmware 4.0.x reports
    bp, _ = _bp(True, rev="v3r4")
    assert bp.capabilities.board_rev == "v3r4"
    assert bp.supports("la_5v") and bp.capabilities.vref_out
    assert bp._has_usb_a("v3r4") and bp._has_usb_a("v4") and not bp._has_usb_a("v3r3")


def test_5v_on_v4():
    bp, pod = _bp(True)
    st = bp.set_la_voltage(5.0)
    assert pod.sent[-1] == {"cmd": "la_voltage", "mv": 5000}
    assert st.voltage == 5.0 and st.readback == 3.3
    assert st.vref_out is not None and st.vref_out.source == "5v" and st.vref_out.ok
    assert st.vref_out.measured == pytest.approx(4.92) and st.vref_out.setting == 5.0


def test_5v_refused_before_sending_on_older_boards():
    bp, pod = _bp(False)
    with pytest.raises(ValueError, match="digital board v4"):
        bp.set_la_voltage(5.0)
    assert not [r for r in pod.sent if r["cmd"] == "la_voltage"]
    # 3.3 V is as before, and there is no pin 21 in the reply
    st = bp.set_la_voltage(3.3)
    assert st.voltage == 3.3 and st.vref_out is None


def test_5v_that_did_not_come_up():
    bp, pod = _bp(True)
    pod.five_v_ok = False
    with pytest.raises(FirmwareError) as e:
        bp.set_la_voltage(5.0)
    assert e.value.code == "BP0028"


def test_other_voltages_name_5v_only_where_it_exists():
    bp, _ = _bp(True)
    with pytest.raises(ValueError, match="or 5.0"):
        bp.set_la_voltage(2.5)
    old, _ = _bp(False)
    with pytest.raises(ValueError) as e:
        old.set_la_voltage(2.5)
    assert "5.0" not in str(e.value)


def test_vref_dut_command_and_reply():
    bp, pod = _bp(True, features_rev=28)
    assert bp.supports("vref_dut")
    st = bp.set_la_voltage(3.3, vref="dut")
    assert pod.sent[-1] == {"cmd": "la_voltage", "vref": "dut", "mv": 3300}
    vo = st.vref_out
    assert vo is not None and vo.source == "dut" and vo.from_dut and vo.ok and vo.up
    assert vo.setting == 0.0 and vo.measured == pytest.approx(3.28)
    # the source alone, then back to the pod
    bp.set_la_voltage(vref="dut")
    assert pod.sent[-1] == {"cmd": "la_voltage", "vref": "dut"}
    st = bp.set_la_voltage(vref="pod")
    assert pod.sent[-1] == {"cmd": "la_voltage", "vref": "pod"} and not st.vref_out.from_dut


def test_vref_dut_missing_is_the_catalog_refusal():
    bp, pod = _bp(True, features_rev=28)
    pod.dut_rail_mv = 120
    with pytest.raises(FirmwareError) as e:
        bp.set_la_voltage(3.3, vref="dut")
    assert e.value.code == "BP0096"
    assert "J1 pin 21" in str(e.value) or "pin 21" in str(e.value)


def test_vref_dut_state_while_the_rail_is_down():
    bp, pod = _bp(True, features_rev=28)
    bp.set_la_voltage(3.3, vref="dut")
    pod.dut_rail_mv = 90
    vo = bp.get_la_voltage().vref_out
    assert vo.source == "dut" and vo.state == "dut_missing" and not vo.up and not vo.ok


def test_vref_arguments_are_checked_before_sending():
    bp, pod = _bp(True, features_rev=28)
    with pytest.raises(ValueError, match="vref must be"):
        bp.set_la_voltage(3.3, vref="x")
    with pytest.raises(ValueError, match="needs a voltage, a vref"):
        bp.set_la_voltage()
    with pytest.raises(ValueError, match="5 V I/O is the pod's own source"):
        bp.set_la_voltage(5.0, vref="dut")
    assert not [r for r in pod.sent if r["cmd"] == "la_voltage"]
    # a pod without the feature (older firmware, or a board without pin 21)
    old, opod = _bp(True, features_rev=7)
    with pytest.raises(ValueError, match="feature vref_dut"):
        old.set_la_voltage(3.3, vref="dut")
    assert not [r for r in opod.sent if r["cmd"] == "la_voltage"]
    old.set_la_voltage(3.3, vref="pod")      # the pod always supplies pin 21: plain voltage, no key
    assert opod.sent[-1] == {"cmd": "la_voltage", "mv": 3300}
    v3, vpod = _bp(False, features_rev=28)
    with pytest.raises(ValueError, match="feature vref_dut"):
        v3.set_la_voltage(3.3, vref="dut")


def test_wiring_vref_key():
    w = Wiring(la_mv=3300, vref="dut")
    assert w.to_dict()["vref"] == "dut" and Wiring.from_dict(w.to_dict()) == w
    assert "pin 21 from the DUT" in w.describe()
    # absent = the pod supplies pin 21: the key is not written, "pod" means absent
    assert "vref" not in Wiring(la_mv=3300).to_dict()
    assert Wiring(la_mv=3300, vref="pod").vref is None and Wiring.from_dict({"version": 2, "vref": None}).vref is None
    with pytest.raises(ValueError, match="vref must be 'dut'"):
        Wiring(la_mv=3300, vref="bank")
    with pytest.raises(ValueError, match="does not go with la_mv 5000"):
        Wiring(la_mv=5000, vref="dut")
    assert Wiring(la_mv=1800, vref="DUT").vref == "dut"


def test_power_on_applies_vref_dut_after_the_supply():
    bp, pod = _bp(True, features_rev=28)
    bp.wiring = Wiring(la_mv=3300, supply="5v", vref="dut")
    pod.dut_rail_mv = 0                      # the DUT's rail comes from the pod's supply
    orig = pod.command

    def command(req: dict) -> Any:
        out = orig(req)
        if req.get("cmd") == "target_power" and req.get("enabled"):
            pod.dut_rail_mv = 3280           # the DUT boots when the supply goes on
        return out
    pod.command = command  # type: ignore[method-assign]
    bp.power_on()
    cmds = [(r["cmd"], r.get("vref"), r.get("enabled")) for r in pod.sent if r["cmd"] in ("la_voltage", "target_power")]
    first_dut = next(i for i, c in enumerate(cmds) if c[1] == "dut")
    power = next(i for i, c in enumerate(cmds) if c[0] == "target_power" and c[2])
    assert power < first_dut, cmds           # the voltage first, the supply, then pin 21 from the DUT
    assert pod.dut and bp.get_la_voltage().vref_out.source == "dut"


def test_power_on_retries_while_the_dut_boots_then_raises(monkeypatch):
    import embeddedci.benchpod.client as client
    monkeypatch.setattr(client, "_VREF_DUT_WAIT_S", 0.3)
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    bp, pod = _bp(True, features_rev=28)
    bp.wiring = Wiring(la_mv=3300, supply="5v", vref="dut")
    pod.dut_after = 2
    bp.power_on()
    assert pod.dut
    bp2, pod2 = _bp(True, features_rev=28)
    bp2.wiring = Wiring(la_mv=3300, supply="5v", vref="dut")
    pod2.dut_rail_mv = 0
    ticks = iter(x * 0.2 for x in range(1000))
    monkeypatch.setattr(client.time, "monotonic", lambda: next(ticks))
    with pytest.raises(FirmwareError) as e:
        bp2.power_on()
    assert e.value.code == "BP0096"


def test_power_on_takes_pin_21_back_when_the_profile_has_no_vref():
    bp, pod = _bp(True, features_rev=28)
    bp.set_la_voltage(3.3, vref="dut")
    assert pod.dut
    bp.wiring = Wiring(la_mv=3300, supply="5v")
    bp.power_on()
    assert not pod.dut
    assert {"cmd": "la_voltage", "vref": "pod"} in pod.sent


def test_pull_strength_reported():
    bp, _ = _bp(True)
    st = bp.set_pull(1, "up")
    assert st.state == "up" and st.strength == "2.2k" and st.ohms == "2.2k"
    st = bp.set_pull(9, "down")   # every channel on v4, both ways
    assert st.state == "down" and st.supported == ("up", "down") and st.strength == "10k"
    st = bp.set_pull(9, "off")
    assert st.state == "off" and st.strength == "none"


def test_la_pins_takes_the_directions_said_once():
    bp, _ = _bp(True)
    pins = bp.la_pins()
    assert len(pins) == 14 and all(p.pull_dirs == ("up", "down") for p in pins)


def test_la_pins_subset():
    bp, pod = _bp(True)
    pins = bp.la_pins(la=[9, 3])
    assert pod.sent[-1] == {"cmd": "la_pins", "la": [3, 9]}
    assert [p.la for p in pins] == [3, 9] and pins[0].pull_dirs == ("up", "down")
    # Older firmware ignores "la" and lists all 14: the SDK keeps the ones asked for.
    pod.subset = False
    assert [p.la for p in bp.la_pins(la=5)] == [5]
    # Without la the request is as before.
    bp.la_pins()
    assert pod.sent[-1] == {"cmd": "la_pins"}


def test_la_pins_too_large_reads_in_two_parts():
    bp, pod = _bp(True)
    pod.too_large = True
    pins = bp.la_pins()
    assert [p.la for p in pins] == list(range(1, 15))
    assert pod.sent[-2:] == [{"cmd": "la_pins", "la": [1, 2, 3, 4, 5, 6, 7]},
                             {"cmd": "la_pins", "la": [8, 9, 10, 11, 12, 13, 14]}]


def test_la_dir_and_gpio_entries_pull_both_ways_on_v4():
    bp, _ = _bp(True)
    assert bp.la_dir(9, "dut_input")[0].pull_dirs == ("up", "down")
    assert all(p.pull_dirs == ("up", "down") for p in bp._gpio_configure([4], "input", None))
    # Older boards say dirs per entry; without them an entry keeps its one direction.
    old, _ = _bp(False)
    assert old.la_dir(9, "dut_input")[0].pull_dirs == ("up",)


def test_pull_held_off():
    bp, pod = _bp(True)
    bp.set_pull(2, "up")
    pod.held = "dut_off"
    st = bp.pull_state(2)
    assert st.held == "dut_off" and not st.enabled and st.state == "off" and st.strength == "2.2k"
    pod.held = ""
    st = bp.pull_state(2)
    assert st.held is None and st.enabled


def test_profile_takes_5v():
    assert Wiring(la_mv=5000).la_voltage == 5.0
    with pytest.raises(ValueError, match="1800, 3300 or 5000"):
        Wiring(la_mv=2500)


class PagedPod(Pod):
    """Firmware with la_pins_paged (features rev 12): a reply carries at most ``page`` pins and
    says ``next``; ``from`` continues there, with or without ``la``."""

    def __init__(self, page: int = 5, features_rev: int = 12) -> None:
        super().__init__(True, features_rev)
        self.page = page
        self.bad_next = False

    def command(self, req: dict) -> Any:
        if req.get("cmd") != "la_pins":
            return super().command(req)
        self.sent.append(req)
        want = req.get("la") or list(range(1, 15))
        if self.features_rev < 12:   # older firmware ignores "from"
            start = 1
        else:
            start = req.get("from", 1)
        todo = [n for n in want if n >= start]
        out: Dict[str, Any] = {"pins": [self._entry(n) for n in todo[:self.page]],
                               "pull_dirs": ["up", "down"], "levels": len(self.sent)}
        if len(todo) > self.page:
            out["next"] = 1 if self.bad_next else todo[self.page]
        return out


def test_la_pins_pages_with_from_and_next():
    pod = PagedPod(page=5)
    bp = BenchPod(transport=pod, lease=False, wiring={"version": 2})
    assert bp.supports("la_pins_paged")
    pins = bp.la_pins()
    assert [p.la for p in pins] == list(range(1, 15))
    assert all(p.pull_dirs == ("up", "down") for p in pins)
    assert [r for r in pod.sent if r["cmd"] == "la_pins"] == [
        {"cmd": "la_pins"}, {"cmd": "la_pins", "from": 6}, {"cmd": "la_pins", "from": 11}]


def test_la_pins_pages_a_subset_with_the_same_la():
    pod = PagedPod(page=2)
    bp = BenchPod(transport=pod, lease=False, wiring={"version": 2})
    pins = bp.la_pins(la=[2, 4, 6, 8, 10])
    assert [p.la for p in pins] == [2, 4, 6, 8, 10]
    assert [r for r in pod.sent if r["cmd"] == "la_pins"] == [
        {"cmd": "la_pins", "la": [2, 4, 6, 8, 10]},
        {"cmd": "la_pins", "la": [2, 4, 6, 8, 10], "from": 6},
        {"cmd": "la_pins", "la": [2, 4, 6, 8, 10], "from": 10}]


def test_la_pins_listing_that_fits_is_one_round_trip():
    pod = PagedPod(page=14)
    bp = BenchPod(transport=pod, lease=False, wiring={"version": 2})
    assert len(bp.la_pins()) == 14
    assert [r for r in pod.sent if r["cmd"] == "la_pins"] == [{"cmd": "la_pins"}]


def test_la_pins_stops_when_next_does_not_move_forward():
    pod = PagedPod(page=5)
    pod.bad_next = True
    bp = BenchPod(transport=pod, lease=False, wiring={"version": 2})
    pins = bp.la_pins()
    assert [p.la for p in pins] == [1, 2, 3, 4, 5]
    assert len([r for r in pod.sent if r["cmd"] == "la_pins"]) == 1


def test_la_pins_ignores_next_without_the_feature():
    # Firmware before la_pins_paged never says next; if a reply did, the SDK would not page.
    pod = PagedPod(page=5, features_rev=11)
    bp = BenchPod(transport=pod, lease=False, wiring={"version": 2})
    assert not bp.supports("la_pins_paged")
    assert [p.la for p in bp.la_pins()] == [1, 2, 3, 4, 5]
    assert [r for r in pod.sent if r["cmd"] == "la_pins"] == [{"cmd": "la_pins"}]
