"""The access point the Network panel makes on a box without its own (`lhpc-hotspot`, core/ap_switch.py): its profile, its
password, what refuses it, a start that fails, and that no other network of the box is changed for it."""

from __future__ import annotations

import json
import os
import types

import pytest

from lhpc.core import ap_network, config, net_devices
from lhpc.core import lifecycle as lcmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

CARD, PSK = "wlp2s0", "correct horse 7"
HOME, HOTSPOT = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
ACTIONS = ControllerService._NET_ACTIONS


class _Pc:
    """The NetworkManager of a PC on HomeWiFi, one Wi-Fi card. `ups`: what the next starts of the access point do ("ok"
    when it is empty)."""

    def __init__(self):
        self.profiles = {HOME: {"connection.id": "HomeWiFi", "connection.autoconnect": "yes"}}
        self.on, self.calls, self.ups, self.secret, self.address = HOME, [], [], "", True
        self.state, self.can_ap = "100 (connected)", "yes"

    def run(self, argv, timeout=None, **_kw):
        if argv[0] == "ip":
            return self._res(0, f"3: {CARD}    inet 192.168.1.40/24 scope global {CARD}\n" if self.on == HOME else "")
        if argv[0] != "nmcli":
            return self._res(1, "")
        self.calls.append(list(argv[1:]))
        return self._res(*self._answer(list(argv[1:])))

    @staticmethod
    def _res(rc, out):
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="" if rc == 0 else "Error: device busy")

    def _name(self, key):
        return next((u for u, p in self.profiles.items() if key in (u, p["connection.id"])), "")

    def _answer(self, args):
        match args:
            case ["-t", "-f", _, "connection", "show"]:
                return 0, "".join(f"{u}:{p['connection.id']}:802-11-wireless:{p['connection.autoconnect']}:0\n"
                                  for u, p in self.profiles.items())
            case ["-t", "-f", _, "connection", "show", "--active"]:
                return 0, f"{self.on}:{self.profiles[self.on]['connection.id']}:802-11-wireless:{CARD}\n" if self.on else ""
            case ["-g", fields, "connection", "show", key]:
                p = self.profiles.get(self._name(key))
                return (0, "".join(p.get(f, "").replace(":", "\\:") + "\n" for f in fields.split(","))) if p else (10, "")
            case ["-g", "IP4.ADDRESS", *_]:
                own = self.profiles.get(self.on, {}).get("ipv4.addresses", "192.168.1.40/24")
                return 0, f"{own}\n" if self.address else "\n"
            case ["-t", "-f", "PERMISSION,VALUE", *_]:
                return 0, "".join(f"{a}:yes\n" for a in ACTIONS)
            case ["-t", "-f", "WIFI-HW,WIFI", "radio"]:
                return 0, "enabled:disabled\n"
            case ["-t", "-f", _, "device", "show"]:
                name = self.profiles.get(self.on, {}).get("connection.id", "")
                return 0, (f"GENERAL.DEVICE:{CARD}\nGENERAL.STATE:{self.state}\nGENERAL.CONNECTION:{name}\n"
                           f"WIFI-PROPERTIES.AP:{self.can_ap}\n")
            case ["connection", "add", "type", "wifi", "ifname", card, "con-name", name, "ssid", ssid, *pairs]:
                self.profiles[HOTSPOT] = {"connection.id": name, "802-11-wireless.ssid": ssid,
                                          "connection.interface-name": card, **dict(zip(pairs[::2], pairs[1::2], strict=True))}
                return 0, f"Connection '{name}' ({HOTSPOT}) successfully added.\n"
            case ["connection", "up", uuid, "ifname", _, *more]:
                if more:
                    with open(more[1], encoding="utf-8") as fh:
                        self.secret = fh.read()
                how = self.ups.pop(0) if self.ups else "ok"
                if how == "fails":
                    self.on = HOME                       # NetworkManager joins the usual Wi-Fi again by itself
                    return 4, ""
                self.on, self.address = uuid, how != "no address"
                return 0, ""
            case ["connection", "delete", uuid]:
                del self.profiles[uuid]
                self.on, self.address = HOME, True
                return 0, ""
            case ["connection", "modify", key, *pairs]:
                self.profiles[self._name(key)].update(zip(pairs[::2], pairs[1::2], strict=True))
                return 0, ""
        return 2, ""

    def did(self, *verbs):
        return [c for c in self.calls if c[:1] == ["connection"] and c[1] in verbs]


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """(service, its NetworkManager, the spawned helpers) of a PC on its Wi-Fi, without a managed firewall."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    fake = FakeSystem(files={"/usr/bin/nmcli": "x", "/usr/sbin/dnsmasq": "x", "/proc/uptime": "100.0 200.0\n",
                             f"/sys/class/net/{CARD}/phy80211": ""})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    svc._system.fs.dirs["/sys/class/net"] = [CARD]
    nm, spawned, now = _Pc(), [], [1000.0]
    svc._system.runner.run = nm.run
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "absent")
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(list(argv)) or 4242)
    monkeypatch.setattr(ap_network, "time", types.SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    return svc, nm, spawned


def _on(svc, **over):
    return svc.network_ap_now(apply=True, **{"ssid": "shack-pc", "psk": PSK, "allow_console": False, **over})


def _helper(svc):
    rec = json.loads(svc._net_pending_path().read_text())
    svc.network_finalize(uuid=rec["uuid"], op_id=rec["op_id"], delay=0.0)
    return json.loads(svc._net_outcome_path().read_text())


def _made(svc, nm):
    """The box with the panel's access point made and on."""
    assert _on(svc).ok and _helper(svc)["ok"]
    nm.calls.clear()


def test_the_panel_makes_an_access_point_and_keeps_its_password_out_of_every_command(pc):
    svc, nm, spawned = pc
    res = _on(svc)
    assert res.ok, res.summary
    pwfile = json.loads(svc._net_pending_path().read_text())["pwfile"]
    assert os.stat(pwfile).st_mode & 0o777 == 0o600
    assert _helper(svc) | {"finished_uptime": 0} == {
        "ok": True, "op": "ap", "uuid": HOTSPOT, "console": "off", "address": "10.42.0.1/24", "ssid": "lhpc-hotspot",
        "cidr": "10.42.0.0/24", "finished_uptime": 0}
    made = nm.profiles[HOTSPOT]
    assert made == {
        "connection.id": "lhpc-hotspot", "connection.interface-name": CARD, "connection.autoconnect": "no",
        "802-11-wireless.ssid": "shack-pc", "802-11-wireless.mode": "ap", "802-11-wireless.band": "bg",
        "ipv4.method": "shared", "ipv4.addresses": "10.42.0.1/24", "802-11-wireless-security.key-mgmt": "wpa-psk",
        "802-11-wireless-security.proto": "rsn", "802-11-wireless-security.pairwise": "ccmp",
        "802-11-wireless-security.group": "ccmp", "802-11-wireless-security.pmf": "disable"}
    assert nm.secret == f"802-11-wireless-security.psk:{PSK}\n" and not os.path.exists(pwfile)
    assert PSK not in json.dumps([nm.calls, spawned, made]) and PSK not in res.summary
    assert nm.did("modify") == []                                          # HomeWiFi still joins by itself


def test_an_access_point_that_is_there_starts_again_without_a_password(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME
    assert svc.network_ap_now(apply=True, allow_console=False).ok and _helper(svc)["ok"]
    assert nm.did("add", "delete", "modify") == [] and nm.did("up") == [["connection", "up", HOTSPOT, "ifname", CARD]]


@pytest.mark.parametrize("on", [HOTSPOT, HOME], ids=["on", "off"])
def test_the_minute_watch_leaves_every_network_of_the_box_alone(pc, on):
    # The home rules of `lhpc-ap` would switch off "connect automatically" of HomeWiFi.
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = on
    svc._net_preferred_path().write_text(json.dumps({"uuid": HOME, "ssid": "HomeWiFi"}))      # left by an older set-up
    assert svc._network_watch_tick()[0] and svc._network_watch_tick(force=True)[0]
    assert nm.did("modify", "up", "down", "add", "delete") == []
    assert nm.profiles[HOME]["connection.autoconnect"] == "yes"


@pytest.mark.parametrize("fault", ["fails", "no address"])
def test_a_first_start_that_fails_removes_the_profile_and_starts_nothing_else(pc, fault):
    svc, nm, _ = pc
    nm.ups = [fault]
    assert _on(svc).ok
    out = _helper(svc)
    assert not out["ok"] and "did not start" in out["error"] and "own AP" not in out["error"]
    assert list(nm.profiles) == [HOME] and len(nm.did("up")) == 1 and nm.did("modify") == []
    assert svc.network_view()["ap"] == ""


def test_a_start_that_failed_never_opens_the_console(pc, monkeypatch):
    svc, nm, _ = pc
    opened = []
    monkeypatch.setattr(svc, "_network_extend_console", lambda *a, **kw: opened.append(a) or ("applied", "", ""))
    nm.ups = ["fails"]
    assert _on(svc, allow_console=True).ok and not _helper(svc)["ok"] and opened == []


def test_a_profile_that_stays_behind_is_named(pc, monkeypatch):
    svc, _, _ = pc
    monkeypatch.setattr(svc, "_nmcli", lambda *a, **kw: (10, "", "not authorized"))
    left = ap_network.drop_profile(svc, HOTSPOT)
    assert "could not be removed" in left


def test_a_firewall_not_verified_for_the_console_refuses_only_with_the_tick(pc, monkeypatch):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_net_console_gate", lambda: (False, "its rules are not live", ["sudo apply-the-firewall"]))
    res = _on(svc, allow_console=True)
    assert not res.ok and "its rules are not live" in res.summary and res.next_commands == ["sudo apply-the-firewall"]
    assert list(nm.profiles) == [HOME] and nm.did("up") == []
    assert _on(svc, allow_console=False).ok


def test_a_later_start_that_fails_keeps_the_profile(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.ups = HOME, ["fails"]
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    svc._invalidate_config()
    assert svc.network_ap_now(apply=True, allow_console=False).ok
    out = _helper(svc)
    assert not out["ok"] and "did not start" in out["error"]
    assert HOTSPOT in nm.profiles and len(nm.did("up")) == 1               # and is not started on its old address


def test_the_panel_sees_at_once_that_another_process_removed_the_profile(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    assert svc.network_view()["ap"] == "lhpc-hotspot"
    del nm.profiles[HOTSPOT]                             # as the detached helper does after a start that failed
    nm.on = HOME
    svc._net_view_invalidate()
    assert svc.network_view()["ap"] == ""


@pytest.mark.parametrize("fault", ["boot id", "uptime", "spawn", "firewall"])
def test_a_refusal_after_the_profile_was_made_removes_it(pc, monkeypatch, fault):
    svc, nm, spawned = pc
    if fault == "boot id":
        monkeypatch.setattr(lcmod, "current_boot_id", lambda: "")
    elif fault == "uptime":
        svc._system.fs.files["/proc/uptime"] = ""
    elif fault == "spawn":
        monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda *a, **kw: None)
    else:
        monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    assert not _on(svc).ok
    assert list(nm.profiles) == [HOME] and nm.did("up", "modify") == [] and spawned == []
    assert not svc._net_pending_path().exists() and list(svc._paths.under("state").glob("network-psk-*")) == []


@pytest.mark.parametrize("change, says", [
    ({"psk": "1234567"}, "8 to 63"), ({"psk": "x" * 64}, "8 to 63"), ({"psk": "pass\nword9"}, "8 to 63"),
    ({"psk": "pässword9"}, "accents"), ({"psk": ""}, "8 to 63"), ({"ssid": ""}, "1 to 32"), ({"ssid": "x" * 33}, "1 to 32"),
    ({"ssid": "ü" * 17}, "1 to 32"), ({"dnsmasq": None}, "dnsmasq-base"), ({"can_ap": "no"}, "cannot be an access point"),
    ({"state": "10 (unmanaged)"}, "does not manage"), ({"state": "20 (unavailable)"}, "switched off"),
])
def test_what_cannot_work_is_refused_before_anything_is_made(pc, change, says):
    svc, nm, spawned = pc
    if "dnsmasq" in change:
        del svc._system.fs.files["/usr/sbin/dnsmasq"]
    for field in ("can_ap", "state"):
        setattr(nm, field, change.get(field, getattr(nm, field)))
    res = _on(svc, **{k: v for k, v in change.items() if k in ("ssid", "psk")})
    assert not res.ok and says in res.summary
    assert nm.did("add", "up", "modify", "delete") == [] and spawned == []


def test_a_console_that_may_not_open_is_refused_only_with_the_tick(pc):
    svc, nm, _ = pc
    config.save_webserver_config(svc._paths, access_mode="no-auth")
    svc._invalidate_config()
    res = _on(svc, allow_console=True)
    assert not res.ok and "Cannot open the console" in res.summary and nm.did("add") == []
    assert _on(svc, allow_console=False).ok


def test_the_tick_opens_the_console_to_the_access_points_network(pc, monkeypatch):
    svc, _, _ = pc
    opened = []

    def extend(cidr, ip="", extra_dns=()):
        opened.append((cidr, ip, list(svc._paths.under("state").glob("network-psk-*"))))       # the password is gone by then
        return "applied", "", "open"
    monkeypatch.setattr(svc, "_network_extend_console", extend)
    assert _on(svc, allow_console=True).ok
    assert _helper(svc)["console"] == "applied" and opened == [("10.42.0.0/24", "10.42.0.1", [])]


def test_the_minute_watch_ends_a_console_step_that_waited_for_the_firewall(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    out = json.loads(svc._net_outcome_path().read_text())
    svc._net_outcome_path().write_text(json.dumps({**out, "console": "pending", "firewall_cmd": "sudo x"}))
    monkeypatch.setattr(svc, "_fw_nginx_decision", lambda: None)
    monkeypatch.setattr(svc, "webserver_apply", lambda automatic=False: types.SimpleNamespace(ok=True, data={}, summary=""))
    svc._network_watch_tick()
    assert json.loads(svc._net_outcome_path().read_text())["console"] == "applied"


def test_the_doctor_speaks_of_the_firewall_only_while_the_access_point_is_on(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: False)
    assert svc.ap_firewall_gap()["interface"] == CARD
    nm.on = HOME
    assert svc.ap_firewall_gap() is None


@pytest.mark.parametrize("joins", ["yes", "no"])
def test_the_question_names_the_only_connection_it_cuts(pc, joins):
    svc, nm, _ = pc
    nm.profiles[HOME]["connection.autoconnect"] = joins
    asked = svc.network_ap_now().data
    assert asked["cuts"] == {"network": "HomeWiFi", "joins": joins == "yes"} and asked["make"] and nm.did("add", "up") == []
    _made(svc, nm)
    nm.on = HOME
    svc._net_view_invalidate()
    asked = svc.network_ap_now().data
    assert (asked["make"], asked["ssid"]) == (False, "shack-pc")


def _row(kind, device, address):
    return {"kind": kind, "device": device, "address": address, "network": "N"}


@pytest.mark.parametrize("others, cut", [
    ([], True), ([("cable", "eth0", "192.168.1.2/24")], False), ([("cable", "eth0", "")], True), ([("vpn", "wg0", "10.8.0.2/24")], True),
    ([("wifi", "wlan1", "192.168.7.2/24")], False), ([("modem", "wwan0", "10.0.0.2/30")], False), ([("usb", "usb0", "172.20.10.2/28")], False),
], ids=["nothing", "cable", "no-cable-in", "vpn", "second-card", "modem", "usb"])
def test_the_only_connection(others, cut):
    rows = [_row("wifi", "wlan0", "192.168.1.3/24"), *(_row(*o) for o in others)]
    assert bool(net_devices.only_connection(rows, "wlan0", set())) is cut
    assert net_devices.only_connection([_row("wifi", "wlan0", "")], "wlan0", set()) == {}      # nothing to cut


def test_a_full_disk_refuses_the_switch(pc, monkeypatch):
    from lhpc.core import reslock

    def full(*_a, **_kw):
        raise OSError("no space left")
    svc, nm, _ = pc
    monkeypatch.setattr(reslock, "operation_lock", full)
    res = _on(svc)
    assert not res.ok and "no space left" in res.summary and nm.did("add") == []


def _subnet(svc, net):
    config.set_network(svc._paths, ap_cidr=net)
    svc._invalidate_config()


def test_a_restart_names_the_access_points_own_wifi(pc):
    svc, nm, _ = pc
    assert _on(svc, ssid="Shack: upstairs").ok and _helper(svc)["ok"]
    _subnet(svc, "10.43.0.0/24")
    assert svc.network_view()["ap_ssid"] == "Shack: upstairs"
    assert "own Wi-Fi ('Shack: upstairs')" in "\n".join(svc.network_ap_now().details)
    res = svc.network_ap_now(apply=True, allow_console=False)
    assert res.ok and "device to 'Shack: upstairs'" in res.summary


@pytest.mark.parametrize("tick", [True, False])
def test_a_changed_range_refuses_only_the_restart_of_a_running_access_point(pc, monkeypatch, tick):
    svc, nm, _ = pc
    _made(svc, nm)
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["10.42.0.0/24"])
    _subnet(svc, "10.43.0.0/24")
    refused = svc.network_ap_now(apply=True, allow_console=tick)
    assert not refused.ok and "would not be reachable" in refused.summary      # the operator may sit on it now
    nm.on = HOME
    assert svc.network_ap_now(apply=True, allow_console=tick).ok               # off: the tick decides about the console


def test_a_box_with_home_rules_never_gets_a_second_access_point(pc):
    svc, nm, _ = pc
    nm.profiles["33333333-3333-3333-3333-333333333333"] = {"connection.id": "lhpc-ap", "connection.autoconnect": "yes"}
    svc._net_cap_cache = ("", float("inf"))                                    # a list that failed a moment ago
    _on(svc)
    assert nm.did("add") == []
