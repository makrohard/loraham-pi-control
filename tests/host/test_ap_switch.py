"""The access point the Network panel makes on a box without its own (`lhpc-hotspot`, core/ap_switch.py): its profile, its
password, what refuses it, a start that fails, and that no other network of the box is changed for it."""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import threading
import time
import types

import htmlq
import network_actions
import nginx_fixture
import pytest
import radios_fixture
import settings_fixture
from interrupts import FAILURES, durable_writes, run_interrupted
from radios_fixture import NO_PID

from lhpc.adapters.cli import main as cli_main
from lhpc.core import (
    ap_fallback,
    ap_network,
    ap_switch,
    config,
    net_devices,
    open_network,
    runtime_fs,
    service_network,
    webserver,
    wifi_profiles,
)
from lhpc.core import lifecycle as lcmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

CARD, STICK, PSK = "wlp2s0", "wlx7", "correct horse 7"
HOME, HOTSPOT = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
CLUB = "33333333-3333-3333-3333-333333333333"
ACTIONS = ControllerService._NET_ACTIONS
RANK, AUTO, USED = "connection.autoconnect-priority", "connection.autoconnect", "connection.timestamp"
FLAGS = "802-11-wireless-security.psk-flags"                                    # nmcli leaves it out for an open network
NOBODY, SOMEBODY = (0, ""), (0, "Station aa:bb:cc:dd:ee:ff (on wlp2s0)\n")      # iw: who is on the access point


def _as_nmcli_reads(line):
    """The password nmcli takes from its password file: a backslash starts an escape, and plain spaces at the ends are dropped."""
    parts = re.findall(r"\\[0-7]{1,3}|\\.?|[^\\]", line.rstrip("\n").removeprefix("802-11-wireless-security.psk:"))
    while parts and parts[0].isspace():
        parts.pop(0)
    while parts and parts[-1].isspace():
        parts.pop()
    named = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
    return "".join(p if p[0] != "\\" else chr(int(p[1:], 8)) if p[1:] and p[1] in "01234567" else named.get(p[1:], p[1:])
                   for p in parts)


class _Pc:
    """The NetworkManager of a PC on HomeWiFi, one Wi-Fi card; `where` = the profile on each card, `on` the first card's.
    `ups`: what the next starts of the access point do ("ok" when it is empty); `secrets`: the passwords it stores, without
    which a protected network does not start; `kept`: what the disk has while a change is only temporary; `mute`: what it does not answer:
    its lists, "profiles", "active" and "devices", one "profile", and the "details" of the stored Wi-Fi."""

    @property
    def on(self):
        return self.where[CARD]

    @on.setter
    def on(self, uuid):
        self.where[CARD], self.held = uuid, {}

    def __init__(self):
        self.profiles = {HOME: {"connection.id": "HomeWiFi", "connection.autoconnect": "yes"}}
        self.where, self.calls, self.ups, self.address = {CARD: HOME}, [], [], True
        self.secrets, self.mute, self.adds = {}, set(), "says its uuid"
        self.kept, self.typed = {}, ""
        self.held = {}                                   # the address that one which runs keeps after a change of its profile
        self.stuck = False
        self.ended = set()                               # by hand (`down`): these do not start by themselves until a restart or `up`
        self.lingers, self.leaving = False, ""           # whether one that was ended is still listed for a moment; its row
        self.state, self.can_ap, self.cable, self.vpn = "100 (connected)", "yes", "", ""
        self.stick = {}                                  # what differs on the second card: state, can_ap
        self.iw = (1, "")                                # its answer: the devices on the access point
        self.allowed = "yes"                             # NetworkManager's answer for every permission the panel asks for
        self.may_scan = "yes"                            # and for the one to scan; "": it does not know that one
        self.silent = ""                                 # the profile whose card NetworkManager does not tell

    def _of(self, card, what):
        return self.stick.get(what, getattr(self, what)) if card == STICK else getattr(self, what)

    def run(self, argv, timeout=None, **_kw):
        if argv[0] == "ip":
            here = {**{c: self.address and uuid and self._address(uuid) for c, uuid in self.where.items()}, "enp3s0": self.cable, "wg0": self.vpn}
            return self._res(0, "".join(f"3: {dev}    inet {a} scope global {dev}\n" for dev, a in here.items() if a))
        if argv[1:2] + argv[3:] == ["dev", "station", "dump"]:
            return self._res(*(self.iw if self.where.get(argv[2]) == HOTSPOT else (237, "")))
        if argv[0] != "nmcli":
            return self._res(1, "")
        self.calls.append(list(argv[1:]))
        self.typed = _kw.get("stdin_text") or ""
        return self._res(*self._answer(list(argv[1:])))

    @staticmethod
    def _res(rc, out):
        return CommandResult(returncode=rc, stdout=out, stderr="" if rc == 0 else "Error: device busy")

    def _address(self, uuid):
        """What it runs with, or its profile's own address, or the one its router gives it; a first new network has HOTSPOT's uuid."""
        router = {HOME: "192.168.1.40/24", HOTSPOT: "192.168.1.40/24", CLUB: "192.168.9.5/24"}
        return self.held.get(uuid) or self.profiles.get(uuid, {}).get("ipv4.addresses") or router.get(uuid)

    def _name(self, key):
        return next((u for u, p in self.profiles.items() if key in (u, p["connection.id"])), "")

    def restart(self):
        """After a restart of the box a profile is what the disk has; a changed rank or address wrote all of it there."""
        for uuid, was in self.kept.items():
            self.profiles[uuid].update(was)
        self.kept, self.ended = {}, set()

    def _by_itself(self, card, but=""):
        """What NetworkManager starts on a card that is free: of those with Auto-join, the access point too, the first in rank."""
        elsewhere = {u for c, u in self.where.items() if c != card}
        return max((u for u, p in self.profiles.items() if p["connection.autoconnect"] == "yes"
                    and u not in elsewhere | self.ended | {but}), key=self._rank, default="")

    def _rank(self, uuid):
        return int(self.profiles[uuid].get("connection.autoconnect-priority", "0"))

    def _answer(self, args):
        match args:
            case ["-t", "-f", _, "connection", "show"] if "profiles" in self.mute:
                return 8, ""
            case ["-t", "-f", _, "connection", "show", "--active"] if "active" in self.mute:
                return 8, ""
            case ["-t", "-f", _, "connection", "show"]:
                return 0, "".join(f"{u}:{p['connection.id']}:802-11-wireless:{p['connection.autoconnect']}:{self._rank(u)}\n"
                                  for u, p in self.profiles.items())
            case ["-t", "-f", _, "connection", "show", "--active"]:
                return 0, self.leaving + "".join(f"{u}:{self.profiles[u]['connection.id']}:802-11-wireless:{c}\n"
                                                 for c, u in self.where.items() if u)
            case ["-t", "-f", fields, "connection", "show", *uuids] if fields.startswith("connection.uuid,connection.interface-name,"):
                gone = self.silent in uuids or any(u not in self.profiles for u in uuids)
                return 10 if gone else 0, "\n".join(f"connection.uuid:{u}\nconnection.interface-name:"
                                                    f"{self.profiles[u].get('connection.interface-name', '')}\n"
                                                    f"connection.timestamp:{self.profiles[u].get('connection.timestamp', '0')}\n"
                                                    + "".join(f"{k}:{self.profiles[u].get(k, '')}\n"
                                                              for k in ("802-11-wireless.mode", "802-11-wireless.mac-address") if k in fields)
                                                    + "".join(f"{k}:{v}\n" for k, v in self.profiles[u].items() if k == FLAGS and k in fields)
                                                    for u in uuids if u in self.profiles)
            case ["-t", "-f", fields, "connection", "show", *_] if fields.startswith("connection.uuid,connection.permissions,") and "details" in self.mute:
                return 8, ""
            case ["-t", "-f", fields, "connection", "show", *uuids] if fields.startswith("connection.uuid,connection.permissions,"):
                return 0, "\n".join("".join(f"{f}:{u if f == 'connection.uuid' else self.profiles[u].get(f, '')}\n" for f in fields.split(","))
                                    for u in uuids)
            case ["-g", "connection.interface-name", "connection", "show", key] if self.silent and self._name(key) == self.silent:
                return 1, ""
            case ["-g", _, "connection", "show", _] if "profile" in self.mute:
                return 8, ""
            case ["-g", fields, "connection", "show", key]:
                p = self.profiles.get(self._name(key))
                return (0, "".join(p.get(f, "").replace(":", "\\:") + "\n" for f in fields.split(","))) if p else (10, "")
            case ["-t", "-f", "PERMISSION,VALUE", *_]:
                return 0, "".join(f"{a}:{self.allowed}\n" for a in ACTIONS) + (
                    f"org.freedesktop.NetworkManager.wifi.scan:{self.may_scan}\n" if self.may_scan else "")
            case ["-t", "-f", "WIFI-HW,WIFI", "radio"]:
                return 0, "enabled:disabled\n"
            case ["-t", "-f", _, "device", "show"] if "devices" in self.mute:
                return 8, ""
            case ["-t", "-f", _, "device", "show"]:
                return 0, "\n".join(
                    f"GENERAL.DEVICE:{c}\nGENERAL.STATE:{self._of(c, 'state')}\nGENERAL.CONNECTION:"
                    f"{self.profiles.get(u, {}).get('connection.id', '')}\nWIFI-PROPERTIES.AP:{self._of(c, 'can_ap')}\n"
                    for c, u in self.where.items())
            case ["connection", "add", "type", "wifi", "ifname", card, "con-name", name, "ssid", ssid, *pairs]:
                new = CLUB if HOTSPOT in self.profiles and "ap" not in pairs else HOTSPOT
                assert new not in self.profiles, "a second profile"
                if self.adds == "fails":
                    return 4, ""
                self.profiles[new] = {"connection.id": name, "802-11-wireless.ssid": ssid,
                                          "connection.interface-name": card, **dict(zip(pairs[::2], pairs[1::2], strict=True))}
                return 0, f"Connection '{name}' ({new}) successfully added.\n" if self.adds == "says its uuid" else "\n"
            case ["connection", "up", uuid, "ifname", card] | ["connection", "up", uuid, "ifname", card, "passwd-file", _]:
                if len(args) > 5:
                    with open(args[6], encoding="utf-8") as fh:
                        self.secrets[uuid] = _as_nmcli_reads(fh.read())
                if "802-11-wireless-security.key-mgmt" in self.profiles[uuid] and uuid not in self.secrets:
                    return 4, ""
                how, self.leaving = self.ups.pop(0) if self.ups else "ok", ""
                self.state = "70 (connecting)" if how == "hangs" else "100 (connected)"
                if how in ("hangs", "later"):            # no address, and nothing else starts meanwhile; or joined after the try
                    self.where[card] = uuid
                    return 4, ""
                if how == "fails":
                    self.where[card] = self._by_itself(card, but=uuid)
                    return 4, ""
                self.where = {c: "" if u == uuid else u for c, u in self.where.items()} | {card: uuid}
                self.address = how != "no address"
                self.held.pop(uuid, None)
                self.ended.discard(uuid)
                return 0, ""
            case ["connection", "down" | "delete" as verb, key]:
                if self.stuck:
                    return 4, ""
                if not (uuid := self._name(key)) or (verb == "down" and uuid not in self.where.values()):
                    return 10, ""
                self.leaving = f"{uuid}:{self.profiles[uuid]['connection.id']}:802-11-wireless:{CARD}\n" if self.lingers else ""
                if verb == "delete":
                    del self.profiles[uuid]
                    self.secrets.pop(uuid, None)
                self.ended.add(uuid)
                if uuid == self.where.get(STICK):
                    self.where[STICK] = ""
                elif uuid == self.on:
                    self.on, self.address = self._by_itself(CARD), True
                return 0, ""
            case ["-t", "-f", "SSID,SIGNAL,SECURITY", *_]:
                return 0, "shack-pc:90:WPA2\n" + ("" if self.on == HOTSPOT else "Club:70:WPA2\n")
            case ["connection", "modify", *_] if self.stuck:
                return 4, ""
            case ["connection", "modify", "--temporary", key, *pairs]:
                p = self.profiles[uuid := self._name(key)]
                self.kept[uuid] = {name: p[name] for name in pairs[::2]} | self.kept.get(uuid, {})
                p.update(zip(pairs[::2], pairs[1::2], strict=True))
                return 0, ""
            case ["connection", "modify", key, *pairs]:
                p = self.profiles[uuid := self._name(key)]
                if "ipv4.addresses" in pairs and uuid in self.where.values():
                    self.held.setdefault(uuid, p["ipv4.addresses"])
                p.update(zip(pairs[::2], pairs[1::2], strict=True))
                self.kept.pop(uuid, None)
                card = p.get("connection.interface-name")
                if p["connection.autoconnect"] == "yes" and self.where.get(card) == "" and uuid not in self.ended:    # its card is free
                    self.where[card] = uuid
                return 0, ""
            case ["connection", "edit", key]:
                if self.stuck:
                    return 0, "Error: Failed to save"
                self.secrets[uuid := self._name(key)] = self.typed
                return 0, f"Connection 'x' ({uuid}) successfully updated.\n"
        return 2, ""

    def did(self, *verbs):
        return [c for c in self.calls if c[:1] == ["connection"] and c[1] in verbs]


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """(service, its NetworkManager, the spawned helpers) of a PC on its Wi-Fi, without a managed firewall."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    fake = FakeSystem(files={"/usr/bin/nmcli": "x", "/usr/sbin/dnsmasq": "x", "/proc/uptime": "100.0 200.0\n",
                             f"/sys/class/net/{CARD}/phy80211": "", "/sys/class/net/enp3s0/type": "1\n",
                             "/sys/class/net/enp3s0/device": "", "/sys/class/net/enp3s0/carrier": "1", "/sys/class/net/wg0/type": "65534\n"})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    svc._system.fs.dirs["/sys/class/net"] = [CARD, "enp3s0", "wg0"]
    nm, spawned, now = _Pc(), [], [time.monotonic()]  # wallclock: read once, no wait; the helper's deadline comes from the real clock
    svc._system.runner.run = nm.run
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "absent")
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-1")
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn",
                        lambda self, argv, log, cwd=None, env=None: spawned.append(list(argv)) or radios_fixture.NO_PID)
    clock = types.SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    for module in (ap_network, ap_fallback):
        monkeypatch.setattr(module, "time", clock)
    return svc, nm, spawned


def _on(svc, **over):
    return svc.network_ap_now(apply=True, **{"ssid": "shack-pc", "psk": PSK, "allow_console": False, **over})


def _again(svc, **over):
    """Switch the access point that is there on; its page asks for no name and no password."""
    return _on(svc, **{"ssid": "", "psk": "", **over})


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
        "connection.id": "lhpc-hotspot", "connection.interface-name": CARD, "connection.autoconnect": "yes",
        "connection.autoconnect-priority": "-999",
        "802-11-wireless.ssid": "shack-pc", "802-11-wireless.mode": "ap", "802-11-wireless.band": "bg",
        "ipv4.method": "shared", "ipv4.addresses": "10.42.0.1/24", "802-11-wireless-security.key-mgmt": "wpa-psk",
        "802-11-wireless-security.proto": "rsn", "802-11-wireless-security.pairwise": "ccmp",
        "802-11-wireless-security.group": "ccmp", "802-11-wireless-security.pmf": "disable"}
    assert nm.secrets[HOTSPOT] == PSK and not os.path.exists(pwfile)
    assert PSK not in json.dumps([nm.calls, spawned, made]) and PSK not in res.summary
    assert [c[2] for c in nm.did("modify")] == [HOTSPOT]                   # HomeWiFi still joins by itself


@pytest.mark.parametrize("way, psk", [
    (way, psk) for way in ("join", "first start") for psk in ("endslash1\\", "back\\slash\\n1", "oct\\101 \\\\ two  spaces")
] + [("join", " ends in a space ")])                     # an access point's page refuses that one
def test_a_password_with_a_backslash_or_a_space_arrives_as_it_was_typed(pc, way, psk):
    svc, nm, _ = pc
    assert (svc.network_connect(ssid="Club", psk=psk, allow_console=False, apply=True) if way == "join" else _on(svc, psk=psk)).ok
    assert _helper(svc)["ok"] and nm.secrets[HOTSPOT] == psk


def test_an_access_point_that_is_there_starts_again_without_a_password(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME
    assert svc.network_ap_now(apply=True, allow_console=False).ok and _helper(svc)["ok"]
    assert nm.did("add", "delete", "edit") == [] and nm.did("up") == [["connection", "up", HOTSPOT, "ifname", CARD]]


@pytest.mark.parametrize("on", [HOTSPOT, HOME], ids=["on", "off"])
def test_the_minute_watch_leaves_every_network_of_the_box_alone(pc, on):
    # The home rules of `lhpc-ap` would switch off "connect automatically" of HomeWiFi.
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = on
    (svc._paths.runtime_root / "state/network-preferred.json").write_text(json.dumps({"uuid": HOME, "ssid": "HomeWiFi"}))  # an older LHPC's
    assert svc._network_watch_tick()[0]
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


@pytest.mark.parametrize("way", ["join", "start now", "on"])
def test_the_helper_opens_only_what_counted_at_the_tick(pc, monkeypatch, way):
    """A stack page is opened while it works. The console counts for a join when it is open, for the first access point always."""
    svc, nm, _ = pc
    told = {}
    monkeypatch.setattr(svc, "_network_extend_console", lambda *a, **kw: told.update(kw) or ("applied", "", ""))
    if way == "join":
        _console_runs_for(svc, "192.168.1.0/24")
        res = svc.network_connect(ssid="Club", psk=PSK, allow_console=True, apply=True)
    else:
        res = (svc.network_ap_now if way == "start now" else svc.network_ap_on)(ssid="shack-pc", psk=PSK, allow_console=True, apply=True)
    assert res.ok, res.summary
    _shared_with(svc, "192.168.1.0/24", page=["192.168.1.0/24"])
    svc._invalidate_config()
    assert _helper(svc)["console"] == "applied" and told["pages"] == [""]
    assert [key for key, *_ in open_network.counted(svc)] == ["", "meshcom"]


@pytest.mark.parametrize("tick", [True, False], ids=["ticked", "not ticked"])
@pytest.mark.parametrize("way", ["join", "start now", "on"])
def test_a_tick_that_cannot_be_saved_stops_everything_before_the_box_leaves_its_network(pc, way, tick):
    """An install holds the settings for its whole run, so the helper could let nobody in there."""
    svc, nm, spawned = pc
    _console_runs_for(svc, "192.168.1.0/24")
    act, ssid = {"join": (svc.network_connect, "Club"), "start now": (svc.network_ap_now, "shack-pc"), "on": (svc.network_ap_on, "shack-pc")}[way]
    with config.config_lock(svc._paths):
        res = act(ssid=ssid, psk=PSK, allow_console=tick, apply=True)
    assert res.ok is not tick, res.summary
    assert ("config is busy" in res.summary and "lear the tick" in res.summary) is tick
    assert (nm.did("add", "modify", "edit", "up", "down", "delete") == [] and spawned == []) is tick
    assert not tick or act(ssid=ssid, psk=PSK, allow_console=True, apply=True).ok       # the install has ended


@pytest.mark.parametrize("op, way, there", [
    ("connect", "network_connect", False), ("ap", "network_ap_now", False), ("ap", "network_ap_now", True), ("ap-on", "network_ap_on", False)],
    ids=["join", "first start", "start again", "on"])
def test_a_yes_opens_only_what_its_page_named(pc, web, csrf, monkeypatch, op, way, there):
    """Another window opens a stack page right after the check that the page is not an old one."""
    svc, nm, _ = pc
    if there:
        _made(svc, nm)
        nm.on = HOME
        _fresh(svc)
    _console_runs_for(svc, "192.168.1.0/24")
    c, real = web(service_factory=lambda: svc), getattr(svc, way)
    _asked, sent = _question(c, {"_csrf": csrf(c), "ssid": "Club"}, f"/network/{op}")

    def later(*args, **kw):
        _shared_with(svc, "192.168.1.0/24", page=["192.168.1.0/24"])
        svc._invalidate_config()
        return real(*args, **kw)
    monkeypatch.setattr(svc, way, later)
    c.post(f"/network/{op}", data={**sent, **({} if there else {"psk": PSK}), "allow_console": "1", "confirmed": "yes"})
    assert json.loads(svc._net_pending_path().read_text())["pages"] == [""]
    assert [key for key, *_ in open_network.counted(svc)] == ["", "meshcom"]


def test_a_profile_that_stays_behind_is_named(pc, monkeypatch):
    svc, _, _ = pc
    monkeypatch.setattr(svc, "_nmcli", lambda *a, **kw: (4, "", "not authorized"))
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
    assert nm.profiles[HOTSPOT]["connection.interface-name"] == CARD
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
    ({"psk": " password9"}, "without a space"), ({"psk": "password9 "}, "without a space"),
    ({"psk": "pässword9"}, "accents"), ({"psk": ""}, "8 to 63"), ({"ssid": ""}, "1 to 32"), ({"ssid": "x" * 33}, "1 to 32"),
    ({"ssid": "shack "}, "without a space"), ({"ssid": " shack"}, "without a space"),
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

    def extend(cidr, ip="", extra_dns=(), **kw):
        opened.append((cidr, ip, list(svc._paths.under("state").glob("network-psk-*"))))       # the password is gone by then
        return "applied", "", "open"
    monkeypatch.setattr(svc, "_network_extend_console", extend)
    assert _on(svc, allow_console=True).ok
    assert _helper(svc)["console"] == "applied" and opened == [("10.42.0.0/24", "10.42.0.1", [])]


@pytest.mark.parametrize("meanwhile", ["", "during the Apply", "at the write"])
def test_the_minute_watch_ends_a_console_step_that_waited_for_the_firewall(pc, monkeypatch, meanwhile):
    """`meanwhile`: when a newer join tries to end. A join stores its result under the lock of the network operations."""
    svc, nm, _ = pc
    _made(svc, nm)
    path = svc._net_outcome_path()
    out = json.loads(path.read_text())
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=[out["cidr"]])
    newer = {**out, "ok": False, "error": "activation failed", "console": "off", "finished_uptime": out["finished_uptime"] + 30.0}
    path.write_text(json.dumps({**out, "console": "pending", "firewall_cmd": "sudo x"}))

    ended, applied, real = [], [], svc._net_outcome

    def a_join_ends():
        stack, err = svc._net_op_lock("network-finalize")
        ended.append(not err)
        if not err:
            with stack:
                path.write_text(json.dumps(newer))

    def apply(automatic=False, wait=True):
        applied.append(1)
        if meanwhile == "during the Apply":
            a_join_ends()
        return types.SimpleNamespace(ok=True, data={}, summary="")

    def read():
        found = real()
        if meanwhile == "at the write" and applied and not ended:
            a_join_ends()
        return found
    monkeypatch.setattr(svc, "_fw_nginx_decision", lambda: None)
    monkeypatch.setattr(svc, "webserver_apply", apply)
    monkeypatch.setattr(svc, "_net_outcome", read)
    svc._network_watch_tick()
    now = json.loads(path.read_text())
    assert ended == {"": [], "during the Apply": [True], "at the write": [False]}[meanwhile]
    assert now == newer if meanwhile == "during the Apply" else now["console"] == "applied"


def test_the_doctor_speaks_of_the_firewall_only_while_the_access_point_is_switched_on(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: False)
    assert svc.ap_firewall_gap()["interface"] == CARD
    nm.on = HOME                                                            # it waits for its turn: still on
    assert svc.ap_firewall_gap()["interface"] == CARD
    nm.profiles[HOTSPOT]["connection.autoconnect"] = "no"
    assert svc.ap_firewall_gap() is None


@pytest.mark.parametrize("joins", ["yes", "no"])
def test_the_question_names_the_only_connection_it_cuts(pc, joins):
    svc, nm, _ = pc
    nm.profiles[HOME]["connection.autoconnect"] = joins
    asked = svc.network_ap_now().data
    assert asked["cuts"] == {"card": CARD, "network": "HomeWiFi", "joins": joins == "yes"} and asked["make"] and nm.did("add", "up") == []
    _made(svc, nm)
    nm.on = HOME
    svc._net_view_invalidate()
    asked = svc.network_ap_now().data
    assert (asked["make"], asked["ssid"]) == (False, "shack-pc")


@pytest.mark.parametrize("cable", ["", "192.168.7.2/24"], ids=["Wi-Fi only", "a cable too"])
def test_the_question_of_the_boxs_own_access_point_names_the_only_connection_too(pc, cable):
    svc, nm, _ = pc
    _home_box(nm)
    nm.cable = cable
    assert svc.network_ap_now().data["cuts"] == {}                             # a restart of the running one cuts no network
    nm.on = HOME
    svc._net_view_invalidate()
    assert svc.network_ap_now().data["cuts"] == ({} if cable else {"network": "HomeWiFi", "joins": False})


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


def test_the_subnet_stays_while_the_access_points_old_one_cannot_be_read(pc):
    """The console is open on the old subnet only; an address that is not known is not NetworkManager's usual one."""
    svc, nm, _ = pc
    _made(svc, nm)
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["10.43.0.0/24"])
    nm.on, nm.profiles[HOTSPOT]["ipv4.addresses"] = HOME, "10.43.0.1/24"
    _subnet(svc, "10.43.0.0/24")
    for nm.mute, says in ((set(), "would not be reachable"), ({"profile"}, "profile could not be read")):
        res = svc.network_set_ap_cidr("10.42.0.0/24", svc.AP_CIDR_CONFIRM)
        svc._invalidate_config()
        assert not res.ok and says in res.summary and svc.config().network.ap_cidr == "10.43.0.0/24"


def test_a_box_with_home_rules_never_gets_a_second_access_point(pc):
    svc, nm, spawned = pc
    _home_box(nm)
    nm.on = HOME
    svc._net_cap_cache = ("", float("inf"), "")                                    # a list that failed a moment ago
    nm.mute = {"profiles"}
    res = _on(svc)
    assert not res.ok and "does not list" in res.summary
    nm.mute = set()
    res = _on(svc)
    assert not res.ok and "has an access point by now ('shack-pc')" in res.summary
    assert nm.did("add", "delete", "modify", "up") == [] and spawned == []
    assert svc.network_ap_now(apply=True).ok and _helper(svc)["ok"] and nm.on == HOTSPOT and nm.did("add") == []


def test_a_name_and_password_never_start_the_access_point_that_is_there(pc):
    # Two pages asked for a new one; the second is sent after the first made it.
    svc, nm, spawned = pc
    _made(svc, nm)
    nm.on = HOME
    res = _on(svc, ssid="other", psk="another horse 8")
    assert not res.ok and "has an access point by now ('shack-pc')" in res.summary and len(spawned) == 1
    assert nm.did("add", "delete", "modify", "up") == [] and svc.network_ap_now().data["make"] is False


def _writes(svc):
    with durable_writes(svc._paths.runtime_root) as log:
        assert _on(svc).ok
    return [path for _what, path in log if not path.startswith("state/locks/")]


def test_the_mark_of_an_unfinished_access_point_is_written_first(pc):
    svc, nm, _ = pc
    assert _writes(svc)[0] == "state/network-ap-unfinished" and ap_network.unfinished(svc).exists()
    assert _helper(svc)["ok"] and not ap_network.unfinished(svc).exists()


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("point, path", [(1, "network-ap-unfinished"), (2, "network-psk-*"), (3, "network-pending.json")],
                         ids=["mark", "password", "record"])                   # 0 = the network lock's owner
def test_an_access_point_whose_making_broke_off_is_made_anew(pc, point, path, failure):
    svc, nm, _ = pc
    log, out = run_interrupted(svc._paths.runtime_root, lambda: _on(svc, ssid="first"), fail_at=point, exc=FAILURES[failure])
    assert log[point][1] == f"state/{path}"
    left = failure == "KeyboardInterrupt" and point > 1
    assert (HOTSPOT in nm.profiles) is left and (left or isinstance(out, KeyboardInterrupt) or not out.ok)
    svc._net_view_invalidate()
    assert svc.network_ap_now().data["make"]                                   # its password was never stored
    assert not svc.network_ap_now(apply=True, allow_console=False).ok and nm.did("up") == []
    assert _on(svc).ok and _helper(svc)["ok"] and nm.on == HOTSPOT
    assert not left or ["connection", "delete", HOTSPOT] in nm.did("delete")    # by its uuid: a name can be another one's, too
    assert nm.profiles[HOTSPOT]["802-11-wireless.ssid"] == "shack-pc" and svc.network_ap_now().data.get("make") is None


def test_an_access_point_that_is_on_is_not_made_anew_whatever_the_mark_says(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    ap_network.unfinished(svc).write_text("")
    asked = svc.network_ap_now()
    nm.mute = {"active"}                                                   # no answer is not "it is off"
    unread = svc.network_ap_now()
    nm.mute = set()
    assert asked.ok and unread.ok and not asked.data.get("make") and not unread.data.get("make")
    assert svc.network_ap_now(apply=True, allow_console=False).ok and nm.did("delete", "add") == []      # a restart


@pytest.mark.parametrize("unread", range(2))
@pytest.mark.parametrize("now", [False, True], ids=["on", "start now"])
def test_a_half_made_access_point_is_never_switched_on_without_its_password(pc, unread, now):
    svc, nm, _ = pc
    assert _on(svc).ok and ap_network.unfinished(svc).exists()                  # the box stops before the helper runs
    svc._net_pending_path().unlink()
    svc._net_cap_cache = None
    svc._net_view_invalidate()
    answer, asked = nm._answer, []

    def once(args):
        if args[-3:] == ["connection", "show", "--active"]:
            asked.append(1)
            if len(asked) == unread + 1:
                return 8, ""
        return answer(args)
    nm._answer = once
    turn = svc.network_ap_now if now else svc.network_ap_on
    res = turn(apply=True, allow_console=False)
    assert not res.ok and ap_network.unfinished(svc).exists(), res.summary
    assert nm.profiles[HOTSPOT][AUTO] == "no" and HOTSPOT not in nm.secrets
    assert len(asked) > unread                                             # that answer was asked for


@pytest.mark.parametrize("adds", ["says nothing", "fails"])
def test_an_add_that_does_not_say_what_it_made_leaves_nothing(pc, adds):
    svc, nm, spawned = pc
    nm.adds = adds
    res = _on(svc)
    assert not res.ok and "Cannot create" in res.summary and list(nm.profiles) == [HOME] and spawned == []
    assert "could not be removed" not in res.summary
    assert not ap_network.unfinished(svc).exists()


def _with_a_cable_of_its_name(nm):
    """A cable connection named like the access point, listed before it: what it stores."""
    nm.profiles, answer = {CLUB: {"connection.id": "lhpc-hotspot", AUTO: "yes", "ipv4.addresses": ""}, **nm.profiles}, nm._answer

    def wired(args):
        rc, out = answer(args)
        return rc, re.sub(rf"^({CLUB}:lhpc-hotspot:)802-11-wireless", r"\g<1>802-3-ethernet", out, flags=re.M) if args[-2:] == ["connection", "show"] else out
    nm._answer = wired
    nm.ended.add(CLUB)                                      # it never starts on the Wi-Fi card
    return dict(nm.profiles[CLUB])


@pytest.mark.parametrize("remove", [False, True], ids=["off", "remove"])
def test_off_and_remove_take_the_access_point_not_a_cable_connection_of_its_name(pc, remove):
    svc, nm, _ = pc
    _made(svc, nm)
    cable = _with_a_cable_of_its_name(nm)
    svc._net_cap_cache = None
    _fresh(svc)
    assert svc.network_ap_off(remove=remove, apply=True).ok and _helper(svc)["ok"]
    assert nm.on == HOME and (HOTSPOT in nm.profiles) is not remove and nm.profiles[CLUB] == cable


@pytest.mark.parametrize("way", ["start", "the minute watch"])
def test_the_access_points_address_never_goes_to_a_cable_connection_of_its_name(pc, way):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME
    cable = _with_a_cable_of_its_name(nm)
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    svc._invalidate_config()
    if way == "start":
        assert _again(svc).ok and _helper(svc)["ok"]
    else:
        assert ap_network.follow_subnet(svc) == ""
    assert nm.profiles[CLUB] == cable and nm.profiles[HOTSPOT]["ipv4.addresses"] == "10.43.0.1/24"


def test_the_card_of_the_access_point_is_taken_beside_a_cable_connection_of_its_name(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where, svc._net_cap_cache = STICK, {CARD: "", STICK: ""}, None
    _with_a_cable_of_its_name(nm)
    assert _again(svc).ok and _helper(svc)["ok"]
    assert nm.where == {CARD: "", STICK: HOTSPOT} and nm.profiles[HOTSPOT]["connection.interface-name"] == STICK


@pytest.mark.parametrize("on, theirs", [("yes", "no"), ("no", "yes")], ids=["waiting", "off"])
def test_the_recommended_firewall_settings_do_not_go_by_a_cable_connection_of_its_name(pc, on, theirs):
    svc, nm, _ = pc
    _made(svc, nm)
    _with_a_cable_of_its_name(nm)
    nm.profiles[CLUB] = {**nm.profiles.pop(CLUB), AUTO: theirs}              # listed after the access point
    nm.profiles[HOTSPOT][AUTO], nm.on, svc._net_cap_cache = on, HOME, None
    assert svc.firewall_configure(ap_enabled=on == "no", ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    assert svc.firewall_configure(recommended=True).ok and _rules(svc) == (on == "yes", CARD, "10.42.0.0/24")


def test_the_firewalls_warning_is_about_the_access_point_not_a_cable_connection_of_its_name(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    _with_a_cable_of_its_name(nm)
    svc._net_cap_cache = None
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    assert svc.ap_firewall_gap()["interface"] == CARD


def test_a_cable_connection_of_its_name_keeps_the_box_reachable(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.cable, nm.profiles[HOME][AUTO], nm.profiles[HOTSPOT][AUTO] = HOME, "192.168.5.9/24", "no", "no"
    svc._system.fs.files["/sys/class/net/enp3s0/carrier"] = "1\n"
    view = _fresh(svc)
    [cable] = [d for d in view["devices"] if d["kind"] == "cable"]
    cable["network"] = "lhpc-hotspot"
    assert view["ap"] == "lhpc-hotspot" and ap_switch.only_until_lost(view) == ""
    view["devices"].remove(cable)
    assert "cannot be reached without a cable" in ap_switch.only_until_lost(view)


def test_the_access_point_is_read_while_another_request_forgets_the_list(pc, monkeypatch):
    """The page's requests share what was read last. Here it is gone again after each look at it."""
    svc, nm, _ = pc
    _made(svc, nm)
    last = []
    monkeypatch.setattr(type(svc), "_net_cap_cache", property(lambda _svc: last.pop() if last else None, lambda _svc, new: last.append(new)), raising=False)
    assert ap_network.profile(svc) == (CARD, nm.profiles[HOTSPOT]["ipv4.addresses"])


def test_a_half_made_access_point_beside_a_cable_connection_of_its_name_is_not_made_anew(pc):
    svc, nm, _ = pc
    assert _on(svc).ok and ap_network.unfinished(svc).exists()                  # the box stops before the helper runs
    svc._net_pending_path().unlink()
    _with_a_cable_of_its_name(nm)
    nm.adds = "fails"
    res = _on(svc)
    assert not res.ok and CLUB in nm.profiles and nm.did("delete") == [], res.summary


@pytest.mark.parametrize("fault", ["", "marker", "add"])
def test_a_cable_connection_with_the_access_points_name_is_never_touched(pc, monkeypatch, fault):
    svc, nm, spawned = pc
    nm.profiles[CLUB] = before = {"connection.id": "lhpc-hotspot", AUTO: "yes"}
    kept, answer = dict(before), nm._answer

    def wired(args):
        rc, out = answer(args)
        return rc, re.sub(rf"^({CLUB}:lhpc-hotspot:)802-11-wireless", r"\g<1>802-3-ethernet", out, flags=re.M) if args[-2:] == ["connection", "show"] else out
    nm._answer = wired
    if fault == "marker":
        write = runtime_fs.atomic_write
        monkeypatch.setattr(runtime_fs, "atomic_write", lambda paths, target, *a, **kw: (_ for _ in ()).throw(OSError("no space left"))
                            if target == ap_network.unfinished(svc) else write(paths, target, *a, **kw))
    nm.adds = "fails" if fault == "add" else nm.adds
    res = _on(svc)
    assert nm.profiles.get(CLUB) == kept and nm.did("delete", "add", "modify") == []
    assert not res.ok and spawned == [] and "lhpc-hotspot" in res.summary


def test_a_start_that_cannot_be_recorded_deletes_nothing(pc, monkeypatch):
    svc, nm, _ = pc
    write = runtime_fs.atomic_write
    monkeypatch.setattr(runtime_fs, "atomic_write", lambda paths, target, *a, **kw: (_ for _ in ()).throw(OSError("no space left"))
                        if target == ap_network.unfinished(svc) else write(paths, target, *a, **kw))
    res = _on(svc)
    assert not res.ok and "no space left" in res.summary and nm.did("delete", "add") == []


def test_a_restart_waits_while_networkmanager_does_not_say_whether_it_is_on(pc):
    svc, nm, spawned = pc
    _made(svc, nm)
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["10.42.0.0/24"])
    _subnet(svc, "10.43.0.0/24")
    nm.mute = {"active"}
    res = svc.network_ap_now(apply=True, allow_console=False)
    assert not res.ok and "did not say which Wi-Fi is on" in res.summary and len(spawned) == 1


@pytest.mark.parametrize("restart", [False, True], ids=["first start", "restart"])
def test_nothing_is_asked_once_the_helper_runs(pc, monkeypatch, restart):
    """The helper gives up while the caller still holds the network lock."""
    svc, nm, _ = pc
    if restart:
        _made(svc, nm)
    asked = []
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda *a, **kw: asked.append(len(nm.calls)) or NO_PID)
    assert (svc.network_ap_now(apply=True, allow_console=False) if restart else _on(svc)).ok
    assert asked == [len(nm.calls)]


def _console(svc, *cidrs):
    """nginx was last proven to let these networks in to the console."""
    webserver.write_evidence(svc._paths, {"applied_snapshot": {
        "console": {"bind": "0.0.0.0", "port": 8443, "allowed_cidrs": list(cidrs)}, "proxies": []}})


@pytest.mark.parametrize("cable, ap_on, named", [
    ("10.42.0.7/24", True, "enp3s0"), ("10.42.0.7/16", False, "enp3s0"), ("192.168.7.2/24", True, ""), ("", True, "")],
    ids=["the same range", "a wider one", "another range", "no cable"])
def test_the_panel_names_a_network_with_the_access_points_address_range(pc, web, cable, ap_on, named):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.cable = HOTSPOT if ap_on else HOME, cable
    svc._net_view_invalidate()
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks?open=network").get_data(as_text=True))
    warned = page.by_id("network-same-range")
    assert page.find("button", **{"aria-label": "Access point off"})
    assert (warned is not None) is bool(named)
    assert not named or (named in warned.text and "10.42.0.0/24" in warned.text)
    if not ap_on:
        assert all(f"[warn] {named} has the access point's address range" in "\n".join(asked().details)
                   for asked in (svc.network_ap_now, svc.network_ap_on))


@pytest.mark.parametrize("ask", ["network_ap_now", "network_ap_on"])
def test_the_question_counts_the_range_of_the_card_that_is_not_picked(two, ask):
    """Both cards are on a Wi-Fi, so the page offers both, and the one it offers first has the access point's range."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where = CARD, {CARD: HOME, STICK: CLUB}
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes", "connection.interface-name": STICK}
    config.set_network(svc._paths, ap_cidr="192.168.1.0/24")                # HomeWiFi's own
    svc._invalidate_config()
    assert _fresh(svc)["card"] == CARD
    said = {card: getattr(svc, ask)(card=card).data for card in ("", STICK, CARD)}
    assert {card: d["same_range"] for card, d in said.items()} == {"": "HomeWiFi", STICK: "HomeWiFi", CARD: ""}
    assert said[STICK]["warns"]


@pytest.mark.parametrize("own, lets_in, warns", [
    ("192.168.7.2/24", "192.168.7.2/32", True), ("192.168.7.2/24", "192.168.7.0/32", True), ("192.168.7.2/24", "192.168.7.255/32", True),
    ("192.168.7.2/24", "192.168.7.9/32", False), ("192.168.7.2/24", "192.168.7.2/31", False), ("10.9.0.0/31", "10.9.0.0/31", False)],
    ids=["the box itself", "the network's address", "its broadcast address", "a laptop", "the box and a laptop", "a network of two"])
def test_an_address_that_no_other_device_has_lets_none_in(pc, own, lets_in, warns):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.cable = own
    _console(svc, "10.42.0.0/24", lets_in)
    _fresh(svc)
    assert bool(_loses_the_box(svc)) is warns


def test_the_range_can_be_changed_before_the_first_access_point_as_its_question_says(pc):
    svc, nm, _ = pc
    nm.cable = "10.42.0.7/24"
    _console_runs_for(svc, "10.42.0.0/24")                                 # lets the cable in, not the new range
    _fresh(svc)
    assert any("Change the range first, with lhpc network --ap-cidr" in line for line in svc.network_ap_now().details)
    nm.mute = {"profiles"}
    res = svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM)
    assert not res.ok and res.data == {"reason": "wifi-state-unread"} and svc.config().network.ap_cidr == "10.42.0.0/24"
    nm.mute = set()
    assert svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM).ok
    assert not any("address range" in line for line in svc.network_ap_now().details)
    _made(svc, nm)
    assert nm.profiles[HOTSPOT]["ipv4.addresses"] == "10.43.0.1/24"


@pytest.mark.parametrize("lets_in", ["192.168.7.0/24", "10.64.3.4/30", "192.168.7.9/32"], ids=["the first", "the second", "one device there"])
def test_off_needs_only_one_of_two_other_connections_let_in(pc, lets_in):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME]["connection.autoconnect"], nm.cable = "no", "192.168.7.2/24"
    svc._system.fs.dirs["/sys/class/net"].append("wwan0")
    run = nm.run
    svc._system.runner.run = lambda argv, *a, **kw: nm._res(0, run(argv).stdout + "9: wwan0    inet 10.64.3.7/30 scope global wwan0\n") \
        if argv[0] == "ip" else run(argv)
    _console(svc, "10.42.0.0/24", lets_in)
    assert [d["device"] for d in _fresh(svc)["devices"] if net_devices.connects(d) and d["device"] != CARD] == ["enp3s0", "wwan0"]
    assert _loses_the_box(svc) == ""


def test_off_warns_when_the_console_lets_in_one_device_on_the_access_point_and_nothing_else(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.cable = "192.168.7.2/24"
    _console(svc, "10.42.0.20/32")
    _fresh(svc)
    assert "the console does not let 192.168.7.0/24 in" in _loses_the_box(svc)


@pytest.mark.parametrize("exposed", [True, False])
def test_a_way_to_the_console_that_is_not_known_is_named_so(pc, exposed):
    """Without a record of the last Apply; a console that is open to nobody loses nothing."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.cable = "192.168.7.2/24"
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=exposed, allowed_cidrs=["10.42.0.0/24"])
    svc._invalidate_config()
    webserver.drop_applied(svc._paths)
    _fresh(svc)
    says = "it is not known whether the console lets 192.168.7.0/24 in"
    assert (says in _loses_the_box(svc)) is exposed
    nm.on = HOME
    _fresh(svc)
    asked = svc.network_ap_now()
    assert (any(says in line for line in asked.details), asked.data["warns"]) == (exposed, exposed)


def _loses_the_box(svc, remove=False):
    """The red warning that Off or Remove takes the last way to the box, "" without one."""
    asked = svc.network_ap_off(remove=remove)
    assert asked.ok, asked.summary
    warned = [line.strip() for line in asked.details if "To get back in" in line]
    assert len(warned) <= 1 and all(line.startswith("[warn]") and ("lhpc network --ap start" in line) is not remove for line in warned)
    assert asked.data["warns"] or not warned
    return "".join(warned)


def _no_way_in_without_it(view):
    """The warning before Auto-join off, as this box would give it without its access point and connected to nothing."""
    return ap_switch.no_way_in({**view, "ap": "", "devices": [{**d, "address": ""} for d in view["devices"]]}, "")


@pytest.mark.parametrize("joins, cable, vpn, lets_in, why", [
    ("yes", "", "", (), "unless HomeWiFi is in range"),
    ("no", "", "", (), "the only way to this box"),
    ("no", "", "10.8.0.2/24", ("10.8.0.0/24",), "the only way to this box"),
    ("no", "192.168.7.2/24", "", ("192.168.0.0/16",), ""),
    ("no", "192.168.7.2/24", "", ("10.42.0.0/24",), "does not let 192.168.7.0/24 in"),
    ("no", "192.168.7.2/24", "", (), ""),
    ("no", "192.168.7.2/24", "", ("10.42.0.0/24", "192.168.7.0/24"), ""),
], ids=["usual Wi-Fi", "nothing else", "only a VPN", "cable", "cable the console does not let in", "console open to nobody",
        "console open to both"])
def test_off_and_remove_warn_before_the_last_way_to_the_box_and_are_never_refused(pc, joins, cable, vpn, lets_in, why):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME]["connection.autoconnect"], nm.cable, nm.vpn = joins, cable, vpn
    _console(svc, *lets_in)
    svc._net_view_invalidate()
    for remove in (False, True):
        warned = _loses_the_box(svc, remove)
        assert why in warned and bool(why) is bool(warned)
        assert svc.network_ap_off(remove=remove, apply=True).ok
        svc._net_pending_path().unlink()
    assert nm.did("down", "delete") == []                                  # only the helper switches


@pytest.mark.parametrize("remove", [False, True], ids=["off", "remove"])
@pytest.mark.parametrize("pulled", [True, False], ids=["the cable is pulled", "the cable stays"])
def test_a_yes_to_off_counts_for_the_warning_that_was_shown(pc, pulled, remove):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.cable = "no", "192.168.7.2/24"
    _console(svc, "192.168.7.0/24")
    _fresh(svc)
    asked = svc.network_ap_off(remove=remove)
    assert asked.ok and asked.data["warns"] == ""
    nm.cable = "" if pulled else nm.cable
    res = svc.network_ap_off(remove=remove, apply=True, warned="")
    assert res.ok and svc._net_pending_path().exists() is not pulled
    if pulled:
        assert "the only way to this box" in " ".join(res.details) and res.data["warns"]
        assert svc.network_ap_off(remove=remove, apply=True, warned=res.data["warns"]).ok and svc._net_pending_path().exists()


def test_off_and_auto_join_off_at_once_leave_a_way_in(pc, monkeypatch):
    """Off's yes was given for "unless HomeWiFi is in range"; HomeWiFi's Auto-join goes off between that check and the switch."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME][AUTO] = "yes"
    _fresh(svc)
    shown = svc.network_ap_off().data["warns"]
    assert "unless HomeWiFi is in range" in shown
    real, other = ap_switch._off_question, []

    def between(*args):
        asked = real(*args)
        if not other:
            other.append(None)
            thread = threading.Thread(target=lambda: other.__setitem__(0, svc.network_autojoin(HOME, False, ask=True)))
            thread.start()
            thread.join(20)
        return asked
    monkeypatch.setattr(ap_switch, "_off_question", between)
    res = svc.network_ap_off(apply=True, warned=shown)
    assert res.ok and svc._net_pending_path().exists()
    assert not other[0].ok and other[0].summary.endswith(": another network step is running. Try again in a minute.") and nm.profiles[HOME][AUTO] == "yes"


def test_the_page_asks_when_the_access_point_starts_just_before_off(pc, web, csrf, monkeypatch):
    """It waited, and nothing was to be asked; now it runs, and is the only way to the box."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, real = HOME, svc.network_ap_off
    _fresh(svc)

    def then_it_runs(**kw):
        res = real(**kw)
        nm.on = HOTSPOT
        return res
    monkeypatch.setattr(svc, "network_ap_off", then_it_runs)
    c = web(service_factory=lambda: svc)
    page, sent = _question(c, {"_csrf": csrf(c)}, "/network/ap-off")
    assert "the only way to this box" in sent["shown_warning"] and not svc._net_pending_path().exists()


@pytest.mark.parametrize("remove", [False, True], ids=["off", "remove"])
def test_a_yes_waits_while_networkmanager_does_not_say_what_is_on(two, remove):
    """Neither the question that was answered nor a new one would say what the box loses."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.where = "no", {CARD: HOME, STICK: HOTSPOT}
    _console(svc, "10.42.0.0/24")
    _fresh(svc)
    shown = svc.network_ap_off(remove=remove).data["warns"]
    assert "the console does not let" in shown and "does not join HomeWiFi by itself" in shown
    nm.mute = {"active"}
    svc._net_view_invalidate()
    res = svc.network_ap_off(remove=remove, apply=True, warned=shown)
    assert not res.ok and res.data == {"reason": "wifi-state-unread"} and not svc._net_pending_path().exists()
    assert svc.network_ap_off(remove=remove, apply=True).ok                # --yes: whatever it warns of


def test_a_yes_to_forget_waits_while_networkmanager_does_not_say_what_is_on(pc):
    svc, nm, _ = pc
    shown = ap_switch.warnings(svc.network_forget(HOME, ask=True).details)
    nm.mute = {"active"}
    res = svc.network_forget(HOME, warned=shown)
    assert shown and not res.ok and res.data == {"reason": "wifi-state-unread"} and HOME in nm.profiles


def test_off_goes_on_when_nothing_is_left_to_warn_of(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME][AUTO] = "no"
    _console(svc, "192.168.7.0/24")
    _fresh(svc)
    warned = svc.network_ap_off().data["warns"]
    nm.cable = "192.168.7.2/24"
    assert warned and svc.network_ap_off(apply=True, warned=warned).ok and svc._net_pending_path().exists()


def test_off_still_warns_while_the_access_points_address_is_not_known(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.cable = "192.168.7.2/24"
    _console(svc, "10.42.0.0/24")
    view = _fresh(svc)
    view["active"]["address"] = ""
    assert "does not let 192.168.7.0/24 in" in ap_switch._off_warning(svc, view, [d for d in view["devices"] if d["kind"] == "cable"], False)


@pytest.mark.parametrize("op", ["ap-off", "ap-remove"])
def test_a_browser_on_the_access_point_ends_it_after_the_red_warning(pc, web, csrf, monkeypatch, op):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME]["connection.autoconnect"] = "no"
    svc._net_view_invalidate()
    c = web(service_factory=lambda: svc)
    monkeypatch.setitem(c.environ_base, "HTTP_X_LHPC_PEER", "remote")
    panel = htmlq.parse(c.get("/stacks").get_data(as_text=True))
    off = panel.find("button", **{"aria-label": "Access point off"})[0]
    assert not off.has_attr("disabled") and off["formaction"].endswith("/network/ap-off")
    assert any(f["action"].endswith("/network/ap-remove") for f in panel.find("form"))
    asked, sent = _question(c, {"_csrf": csrf(c)}, f"/network/{op}")
    assert any("the only way to this box" in d.text and "To get back in" in d.text for d in asked.find("div", class_="depnote-bad"))
    assert c.post(f"/network/{op}", data=sent).status_code in (302, 303)
    assert _helper(svc)["ok"] and nm.on != HOTSPOT and (HOTSPOT in nm.profiles) is (op == "ap-off")


@pytest.mark.parametrize("mute", ["active", "devices", "profiles"])
@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
def test_off_and_remove_wait_while_networkmanager_does_not_say_what_is_on(pc, home, mute):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    for remove in (False,) if home else (False, True):
        nm.mute, svc._net_cap_cache = set(), None
        assert svc._ap_profile()                                           # the page that has the button was read before
        nm.mute = {mute}
        res = svc.network_ap_off(remove=remove)
        assert not res.ok and res.data == {"reason": "wifi-state-unread"}
    nm.mute, svc._net_cap_cache = set(), None
    assert svc.network_ap_off().data["runs"] is True


def test_off_waits_when_the_list_of_networks_is_answered_only_once(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME                                                           # the access point waits
    monkeypatch.setattr(svc, "_ap_profile", lambda: "lhpc-hotspot")        # known from the list a moment before
    nm.mute = {"profiles"}
    res = svc.network_ap_off()
    assert not res.ok and res.data == {"reason": "wifi-state-unread"}


@pytest.mark.parametrize("mute", ["active", "devices"])
def test_auto_join_off_waits_while_networkmanager_does_not_say_what_is_on(pc, mute):
    svc, nm, _ = pc
    _home_box(nm)
    nm.on, nm.profiles[HOTSPOT][AUTO], nm.profiles[HOME][AUTO] = HOME, "no", "yes"
    nm.mute = {mute}
    res = svc.network_autojoin(HOME, False, ask=True)
    assert not res.ok and res.data == {"reason": "wifi-state-unread"} and nm.profiles[HOME][AUTO] == "yes"
    nm.mute = set()
    assert svc.network_autojoin(HOME, False, ask=True).data["ask"]


def test_a_stored_network_that_is_not_described_is_no_way_back(pc):
    """It may ask for its password at every join, or be bound to a card that is gone."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.mute = {"details"}
    _fresh(svc)
    said = _loses_the_box(svc)
    assert "does not tell whether the box joins a Wi-Fi by itself then; if not, this box cannot be reached" in said and "from then on" not in said


@pytest.mark.parametrize("camp, first", [("yes", "NetworkManager does not tell whether the box joins another network by itself"),
                                         ("no", "No other network that this box can join has Auto-join on")])
def test_auto_join_off_says_no_other_network_only_when_that_is_known(pc, camp, first):
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.on, nm.mute = "yes", HOME, {"details"}
    nm.profiles["33333333-3333-3333-3333-333333333333"] = {**nm.profiles[HOME], "connection.id": "Camp", AUTO: camp}
    _fresh(svc)
    assert first in " ".join(svc.network_autojoin(HOME, False, ask=True).details)


@pytest.mark.parametrize("known", [[], [HOME]], ids=["none is described", "only another one is not"])
def test_a_network_with_auto_join_off_is_said_to_stay_away(pc, monkeypatch, known):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.on = "no", HOME
    nm.profiles["33333333-3333-3333-3333-333333333333"] = {**nm.profiles[HOME], "connection.id": "Camp", AUTO: "yes" if known else "no"}
    real = wifi_profiles.wifi_details
    monkeypatch.setattr(wifi_profiles, "wifi_details", lambda s, uuids: {k: v for k, v in real(s, uuids).items() if k in known})
    assert ap_switch.on_warning(_fresh(svc)).endswith("which does not connect again by itself")


@pytest.mark.parametrize("change", [lambda s: s.network_autojoin(HOME, True), lambda s: s.network_password(HOME, PSK),
                                    lambda s: s.network_forget(HOME), lambda s: s.network_connect(uuid=HOME),
                                    lambda s: s.network_connect(uuid=HOME, apply=True, allow_console=False)],
                         ids=["Auto-join", "password", "Forget", "the question before Join", "Join"])
def test_a_stored_network_is_not_called_gone_when_networkmanager_does_not_list_them(pc, change):
    """Who reads that it is gone joins it again, with a password typed once more."""
    svc, nm, _ = pc
    nm.mute, svc._net_cap_cache = {"profiles"}, None
    res = change(svc)
    assert not res.ok and res.data == {"reason": "wifi-state-unread"} and "did not list" in res.summary and nm.did("modify", "delete", "edit") == []


def test_a_network_typed_in_by_name_is_joined_while_networkmanager_does_not_list_the_others(pc):
    svc, nm, _ = pc
    nm.mute = {"profiles"}
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok


def test_a_join_does_not_call_a_network_gone_that_networkmanager_listed_a_moment_before(pc, monkeypatch):
    svc, nm, _ = pc
    lock = svc._net_op_lock
    monkeypatch.setattr(svc, "_net_op_lock", lambda *a: nm.mute.add("profiles") or lock(*a))
    res = svc.network_connect(uuid=HOME, apply=True, allow_console=False)
    assert not res.ok and res.data == {"reason": "wifi-state-unread"} and not svc._net_pending_path().exists()


@pytest.mark.parametrize("left", [[], [CLUB]], ids=["the only one", "another one is left"])
def test_a_join_of_a_network_that_was_forgotten_a_moment_before_starts_nothing(pc, monkeypatch, left):
    svc, nm, _ = pc
    nm.on, lock, others = "", svc._net_op_lock, {u: {"connection.id": "Club", AUTO: "yes"} for u in left}
    monkeypatch.setattr(svc, "_net_op_lock", lambda *a: setattr(nm, "profiles", others) or lock(*a))
    res = svc.network_connect(uuid=HOME, apply=True, allow_console=False)
    assert not res.ok and "no stored network" in res.summary and not svc._net_pending_path().exists()


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
def test_a_network_that_is_not_described_is_not_said_to_stay_away(pc, web, csrf, home):
    """The page before Start it now, the command's question and Off."""
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.on, nm.mute = "yes", HOME, {"details"}
    view, c = _fresh(svc), web(service_factory=lambda: svc)
    page, _sent = _question(c, {"_csrf": csrf(c)}, "/network/ap")
    said, never = " ".join(page.text.split()), "does not join HomeWiFi by itself"
    assert "this cuts HomeWiFi" in said and never not in said and "joins HomeWiFi" not in said
    assert view["cuts"] == {"network": "HomeWiFi", "joins": None}
    off = " ".join(svc.network_ap_off().details)
    assert never not in off and ("cannot say whether the box connects by itself" in off) is not home


def test_the_question_before_reboot_is_quiet_when_only_another_network_is_not_described(pc, monkeypatch):
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.on = "yes", HOME
    nm.profiles["33333333-3333-3333-3333-333333333333"] = {**nm.profiles[HOME], "connection.id": "Camp"}
    real = wifi_profiles.wifi_details
    monkeypatch.setattr(wifi_profiles, "wifi_details", lambda s, uuids: {k: v for k, v in real(s, uuids).items() if k == HOME})
    assert {c["name"]: bool(c["password"]) for c in _fresh(svc)["stored"]} == {"HomeWiFi": True, "Camp": False}
    assert not [line for line in svc.power_action("reboot").details if "[warn]" in line]


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
@pytest.mark.parametrize("mute", ["active", "profiles"])
def test_look_now_does_not_say_that_the_access_point_is_off_when_nobody_knows(pc, mute, home):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    svc._net_cap_cache = None
    assert svc._ap_profile()                                               # the page that has the button was read before
    nm.mute = {mute}
    res = svc.network_look_now(ask=True)
    assert not res.ok and res.data == {"reason": "wifi-state-unread"}


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
@pytest.mark.parametrize("mute, knows", [({"active"}, False), ({"devices"}, True), ({"active", "devices", "profiles", "profile"}, False)],
                         ids=["what is on", "the cards", "nothing"])
def test_a_state_that_networkmanager_does_not_tell_is_not_called_off(pc, web, cli, home, mute, knows):
    """The access point runs. "Off, not set up yet" would send its user to set it up again."""
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    for nm.mute, says in ((mute, knows), (set(), True)):
        svc._net_cap_cache = None
        _fresh(svc)
        [line] = [x for x in cli.run()[1].splitlines() if "Access point:" in x]
        page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks?open=network").get_data(as_text=True))
        assert ("shack-pc" in line, "NetworkManager does not answer" in line) == (says, not says)
        assert ("NetworkManager does not answer" in page.by_id("network-ap").text) is not says
        assert ("AP running" if says else "AP not known") in page.by_id("controller-network").text


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
def test_while_networkmanager_is_down_every_button_says_so_and_nobody_is_sent_to_a_terminal(pc, web, cli, csrf, home):
    """It is down for a moment, for example while its own package is updated: that is no missing right and no missing page."""
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    c, answer = web(service_factory=lambda: svc), nm._answer
    token = csrf(c)

    def panel():
        svc._net_cap_cache = None
        _fresh(svc)
        page = htmlq.parse(c.get("/stacks?open=network").get_data(as_text=True)).by_id("controller-network").text
        return page, page + cli.run()[1]
    nm._answer, svc._net_auth_cache = lambda args: (8, ""), None
    assert "not known" in panel()[1] and not re.search("not authorized|may not change", panel()[1], re.I)
    for op in ("ap-off", "ap", "ap-on", "forget", "connect"):
        said = c.post(f"/network/{op}", data={"_csrf": token, "uuid": HOME, "ssid": "Club"}, follow_redirects=True)
        assert said.status_code == 200 and "Nothing was changed: NetworkManager does not answer" in said.get_data(as_text=True), op
    for args in (["--ap", "on"], ["--ap", "off"], ["--ap", "start"], ["--ap", "remove"], ["--look"]):
        svc._net_auth_cache = None
        code, said = cli.run(*args)
        assert code and "Nothing was changed: NetworkManager does not answer" in said and "Traceback" not in said, args
    nm._answer = answer
    assert "AP running" in panel()[0] and not re.search("not authorized|may not change", panel()[1], re.I)
    assert c.post("/network/nonsense", data={"_csrf": token}).status_code == 404


@pytest.mark.parametrize("op", ["scan", "connect", "autojoin", "password", "forget", "look", "ap", "ap-on", "ap-cidr", "ap-off"])
def test_a_button_says_so_too_while_lhpc_still_knows_the_access_point_but_no_longer_the_right(pc, web, csrf, op):
    """The two answers are kept for a minute each, from different moments."""
    svc, nm, _ = pc
    _home_box(nm)
    svc._net_cap_cache = None
    _fresh(svc)
    c = web(service_factory=lambda: svc)
    token = csrf(c)
    assert svc.network_view()["authorized"] and svc.network_supported()
    svc._net_view_cache = svc._net_auth_cache = None
    nm._answer = lambda args: (8, "")
    said = c.post(f"/network/{op}", data={"_csrf": token, "uuid": HOME, "confirmed": "yes", "psk": "12345678",
                                          "ap_cidr": "10.43.0.0/24", "confirm_phrase": "change-ap-subnet"}, follow_redirects=True)
    assert "Nothing was changed: NetworkManager does not answer" in said.get_data(as_text=True)


def test_the_subnet_command_says_that_networkmanager_does_not_answer(pc, cli):
    svc, nm, _ = pc
    _home_box(nm)
    nm._answer = lambda args: (8, "")
    _fresh(svc)
    svc._net_cap_cache = svc._net_auth_cache = None             # as in a command of its own
    code, said = cli.run("--ap-cidr", "10.43.0.0/24", "--confirm-phrase", "change-ap-subnet")
    assert code and "NetworkManager did not list this box's networks" in said


@pytest.mark.parametrize("gone, says", [(CARD, "no Wi-Fi card was found"), ("nmcli", "NetworkManager does not manage the Wi-Fi card")])
def test_without_a_wifi_card_or_networkmanager_the_answer_is_not_that_it_does_not_answer(pc, cli, gone, says):
    svc, nm, _ = pc
    nm.mute, files = {"active", "devices", "profiles", "profile"}, svc._system.fs
    if gone == CARD:
        files.dirs["/sys/class/net"].remove(CARD)
    else:
        del files.files["/usr/bin/nmcli"]
    assert f"Access point: not possible: {says}" in cli.run()[1]


@pytest.mark.parametrize("mute, on, nmcli, warns", [
    ("active", "a cable", True, False), ("active", HOME, True, True), ("devices", HOME, True, True), ("profiles", HOME, True, True),
    ("details", HOME, True, True), ("active", "", True, False), ("active", HOME, False, False), ("", HOME, True, False)],
    ids=["on a cable alone", "what is on", "the devices", "the networks", "what they are", "not on Wi-Fi", "no NetworkManager", "all answers"])
def test_the_question_before_reboot_says_when_networkmanager_does_not_answer(pc, monkeypatch, mute, on, nmcli, warns):
    svc, nm, _ = pc
    nm.on, nm.cable, nm.mute = ("", "192.168.7.2/24", {mute}) if on == "a cable" else (on, "", {mute})
    if not nmcli:
        del svc._system.fs.files["/usr/bin/nmcli"]
    _fresh(svc)
    says = "cannot say whether the box connects by itself after a restart"
    red = [line for line in svc.power_action("reboot").details if "[warn]" in line]
    assert (any(says in line for line in red), len(red)) == (warns, int(warns))


def test_a_network_without_auto_join_stays_away_whatever_networkmanager_does_not_describe(pc):
    svc, nm, _ = pc
    nm.on, nm.profiles[HOME][AUTO], nm.mute = HOME, "no", {"details"}
    _fresh(svc)
    [red] = [line for line in svc.power_action("reboot").details if "[warn]" in line]
    assert "the box does not join HomeWiFi by itself" in red


@pytest.mark.parametrize("mute", ["active", "devices", "details"])
@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
def test_the_question_before_reboot_is_quiet_when_the_access_point_starts_by_itself_then(pc, home, mute):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.on, nm.mute = HOME, {mute}
    assert _fresh(svc)["ap_auto"]
    assert not any("[warn]" in line for line in svc.power_action("reboot").details)


@pytest.mark.parametrize("op, mute", [("ap", "active"), ("ap", "devices"), ("ap-off", "active"), ("ap-off", "devices"),
                                      ("ap-remove", "active"), ("forget", "active"), ("connect", "active"), ("password", "active")])
def test_the_panel_does_nothing_without_its_question_when_networkmanager_does_not_say_what_is_on(pc, web, csrf, op, mute):
    svc, nm, _ = pc
    if op.startswith("ap"):
        _made(svc, nm)
    if op == "ap":
        nm.on = HOME
    c = web(service_factory=lambda: svc)
    sent, before = {"_csrf": csrf(c), "uuid": HOME}, dict(nm.where)
    nm.mute = {mute}
    svc._net_view_invalidate()
    said = htmlq.parse(c.post(f"/network/{op}", data=sent, follow_redirects=True).get_data(as_text=True))
    assert "NetworkManager did not say which Wi-Fi is on now. Try again in a minute" in " ".join(said.text.split())
    assert not svc._net_pending_path().exists() and nm.did("down", "delete") == [] and nm.where == before
    nm.mute = set()
    svc._net_view_invalidate()
    asked, _form = _question(c, sent, f"/network/{op}")
    assert "[warn]" in asked.text or asked.find("div", class_="depnote-bad")


@pytest.mark.parametrize("op, yes, says", [("ap", {}, "Cannot switch the access point on: NetworkManager did not say"),
                                           ("password", {"psk": "short"}, "8 to 63")], ids=["start", "password"])
def test_a_refused_yes_asks_again_only_when_networkmanager_still_answers(pc, web, csrf, op, yes, says):
    """It would ask without the red warning that stood there before."""
    svc, nm, _ = pc
    _made(svc, nm) if op == "ap" else _home_box(nm)
    nm.on, nm.profiles[HOME][AUTO], nm.profiles[HOTSPOT][AUTO] = HOME, "yes", "no"
    _fresh(svc)
    c = web(service_factory=lambda: svc)
    sent = {"_csrf": csrf(c), "uuid": HOME}
    asked, _form = _question(c, sent, f"/network/{op}")
    assert "[warn]" in asked.text or asked.find("div", class_="depnote-bad")
    nm.mute = {"devices"}
    svc._net_view_invalidate()
    page = htmlq.parse(c.post(f"/network/{op}", data={**sent, **yes, "confirmed": "yes"}, follow_redirects=True).get_data(as_text=True))
    assert says in " ".join(page.text.split())
    assert not page.find("input", name="confirmed") and not svc._net_pending_path().exists() and nm.on == HOME


def test_forget_of_the_network_in_use_waits_when_only_the_second_answer_comes(pc, monkeypatch):
    svc, nm, _ = pc
    _fresh(svc)
    run, nm.mute = nm.run, {"active"}

    def once(argv, *a, **kw):
        res = run(argv, *a, **kw)
        if argv[-1] == "--active":
            nm.mute = set()
        return res
    monkeypatch.setattr(svc._system.runner, "run", once)
    res = svc.network_forget(HOME, ask=True)
    assert not nm.mute and not res.ok and res.data == {"reason": "wifi-state-unread"} and HOME in nm.profiles


@pytest.mark.parametrize("answers_again", [True, False], ids=["the helper reads it", "the helper does not either"])
def test_off_after_the_question_ends_the_access_point_also_without_an_answer(pc, answers_again):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT][AUTO] = "no"                                      # started once by hand
    nm.mute = {"active"}
    assert svc.network_ap_off(apply=True).summary == "Switching the access point off NOW"
    if answers_again:
        nm.mute = set()
    assert _helper(svc)["ok"] and nm.did("down") and nm.on == HOME


@pytest.mark.parametrize("carrier, warns", [("0", True), ("1", False)], ids=["cable out", "cable in"])
def test_a_port_that_keeps_its_address_without_its_cable_is_no_other_way(pc, carrier, warns):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME]["connection.autoconnect"], nm.cable = "no", "192.168.7.2/24"
    svc._system.fs.files["/sys/class/net/enp3s0/carrier"] = carrier
    _console(svc, "192.168.7.0/24")
    svc._net_view_invalidate()
    assert ("the only way to this box" in _loses_the_box(svc)) is warns


@pytest.mark.parametrize("home", [False, True], ids=["the panel's access point", "the box's own"])
@pytest.mark.parametrize("there", [True, False], ids=["the stick is there", "the stick is gone"])
def test_a_network_joined_on_a_usb_stick_is_no_way_back_without_the_stick(two, home, there):
    svc, nm, _ = two
    if home:
        _home_box(nm)
    else:
        _made(svc, nm)
    nm.profiles[HOME] |= {"connection.interface-name": STICK, AUTO: "yes"}
    nm.where = {CARD: HOTSPOT, STICK: ""}
    if not there:
        svc._system.fs.dirs["/sys/class/net"].remove(STICK)
        del nm.where[STICK]
    view = _fresh(svc)
    warned = _loses_the_box(svc)
    assert ("unless HomeWiFi is in range" in warned, "from then on this box cannot be reached over a network" in warned) == (there, not there)
    assert bool(_no_way_in_without_it(view)) is not there                 # the warning before Auto-join off


@pytest.mark.parametrize("first, second, says", [(CLUB, HOME, "No other network"), (HOME, CLUB, "The box does not join HomeWiFi by itself")],
                         ids=["the other one first", "the one in use first"])
def test_the_last_auto_join_does_not_go_without_the_warning_whichever_goes_first(pc, first, second, says):
    svc, nm, _ = pc
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes"}
    _fresh(svc)
    assert not svc.network_autojoin(first, False, ask=True).data and nm.profiles[first][AUTO] == "no"       # one is left
    asked = svc.network_autojoin(second, False, ask=True)
    assert asked.data == {"ask": True} and says in asked.details[0] and nm.profiles[second][AUTO] == "yes"


@pytest.mark.parametrize("home, club, cable, asks", [
    ("no", {AUTO: "yes"}, "", True), ("yes", {AUTO: "yes"}, "", False), ("no", {AUTO: "no"}, "", False),
    ("no", {AUTO: "yes"}, "192.168.7.2/24", False),
    ("no", {AUTO: "yes", "802-11-wireless-security.key-mgmt": "wpa-psk", "802-11-wireless-security.psk-flags": "1"}, "", True),
], ids=["the last with Auto-join", "the one in use has it too", "it had none", "a cable is in", "its password is in a keyring"])
def test_forget_of_a_network_that_is_not_in_use_asks_when_it_is_the_last_with_auto_join(pc, home, club, cable, asks):
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.profiles[CLUB], nm.cable = home, {"connection.id": "Club", **club}, cable
    _fresh(svc)
    asked = svc.network_forget(CLUB, ask=True)
    assert asked.ok and (CLUB in nm.profiles) is asks is ("The box does not join HomeWiFi by itself" in "".join(asked.details))
    assert not asks or (asked.data["ask"] and svc.network_forget(CLUB).ok and CLUB not in nm.profiles)         # and after a yes


def test_forget_goes_by_what_is_set_now_and_not_by_the_view_of_the_page_before(pc):
    """The view is kept for some seconds; Auto-join can be switched off in the desktop's settings meanwhile."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.profiles[CLUB], nm.on = "yes", {"connection.id": "Club", AUTO: "yes"}, ""
    _fresh(svc)
    nm.profiles[HOME][AUTO] = "no"
    assert "No other network" in "".join(svc.network_forget(CLUB, ask=True).details)


@pytest.mark.parametrize("mute", [set(), {"details"}], ids=["described", "not described"])
@pytest.mark.parametrize("club, says", [("no", "No other network that this box can join has Auto-join on"),
                                        ("yes", "NetworkManager does not tell whether the box joins another network by itself")])
def test_forget_asks_for_the_last_auto_join_network_also_when_networkmanager_does_not_describe_the_stored_ones(pc, club, says, mute):
    svc, nm, _ = pc
    nm.on, nm.mute = "", mute
    nm.profiles[HOME][AUTO], nm.profiles[CLUB] = "yes", {**nm.profiles[HOME], "connection.id": "Club", AUTO: club}
    _fresh(svc)
    res = svc.network_forget(HOME, ask=True)
    if club == "yes" and not mute:                                          # the box joins Club by itself
        assert res.data != {"ask": True} and nm.did("delete") != []
    else:
        assert res.data == {"ask": True} and says in " ".join(res.details) and nm.did("delete") == []


def test_forget_waits_while_networkmanager_does_not_describe_the_devices(pc):
    svc, nm, _ = pc
    _home_box(nm)
    nm.on, nm.profiles[CLUB], nm.mute = HOME, {"connection.id": "Club", AUTO: "yes"}, {"devices"}
    _fresh(svc)
    assert svc.network_forget(CLUB, ask=True).data == {"reason": "wifi-state-unread"} and CLUB in nm.profiles


def test_a_network_that_asks_for_its_password_at_every_join_is_no_way_back(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME] |= {"802-11-wireless-security.key-mgmt": "wpa-psk", "802-11-wireless-security.psk-flags": "2"}
    view = _fresh(svc)
    assert view["stored"][0]["password"] == "asked" and view["stored"][0]["autoconnect"]
    assert "from then on this box cannot be reached" in _loses_the_box(svc) and _no_way_in_without_it(view)
    nm.on = HOME
    assert _fresh(svc)["cuts"] == {"network": "HomeWiFi", "joins": False} and not svc.network_ap_now().data["cuts"]["joins"]


@pytest.mark.parametrize("change", [{"802-11-wireless-security.psk-flags": "1"}, {"connection.permissions": "user:anna:"}],
                         ids=["password in a keyring", "one user's network"])
def test_a_network_that_joins_only_with_somebody_logged_in_is_named_so_and_is_no_sure_way_back(pc, change):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME] |= {"802-11-wireless-security.key-mgmt": "wpa-psk", **change}
    view = _fresh(svc)
    assert "unless HomeWiFi is in range and somebody is logged in at the box" in _loses_the_box(svc)
    alone = _no_way_in_without_it(view)
    assert "joins HomeWiFi only while somebody is logged in at it" in alone and "While nobody is, it has no connection" in alone
    nm.on = HOME
    assert _fresh(svc)["cuts"]["joins"] is True                            # somebody may be logged in, so it may come back
    assert svc.network_ap_now().data["cuts"]["joins"] is True              # the page before it too
    says = "the box joins HomeWiFi only while somebody is logged in at it: after a restart"
    asked = svc.network_ap_off()
    assert asked.data["warns"] and any(says in line for line in asked.details)
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    _fresh(svc)
    assert any(says in line for line in svc.power_action("reboot").details)
    assert any("it joins HomeWiFi only while somebody is logged in" in line for line in svc.network_connect(ssid="Club").details)
    leaves = " ".join(svc.network_autojoin(HOME, False, ask=True).details)
    assert "No other network" in leaves and "HomeWiFi" not in leaves        # it is the one that goes


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "the panel's own"])
@pytest.mark.parametrize("change, login", [({"802-11-wireless-security.psk-flags": "1"}, True), ({"connection.permissions": "user:anna:"}, True),
                                           ({}, False)], ids=["password in a keyring", "one user's network", "for the whole box"])
def test_the_page_before_start_it_now_says_that_the_way_back_needs_somebody_logged_in(pc, web, csrf, home, change, login):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.profiles[HOME] |= {AUTO: "yes", "802-11-wireless-security.key-mgmt": "wpa-psk", **change}
    nm.on = HOME
    _fresh(svc)
    c = web(service_factory=lambda: svc)
    page, _sent = _question(c, {"_csrf": csrf(c)}, "/network/ap")
    said = " ".join(page.text.split())
    assert "the box has no other connection, it joins HomeWiFi" in said and ("only while somebody is logged in at it" in said) is login
    assert svc.network_ap_now().data["cuts"].get("login", False) is login
    assert ("only while somebody is logged in at it" in ap_switch.on_warning(svc.network_view())) is login       # the command's line


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "the panel's own"])
def test_the_page_before_start_it_now_names_no_single_way_back_when_another_network_comes_first(pc, web, csrf, home):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.profiles[HOME] |= {AUTO: "yes", RANK: "0"}
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes", RANK: "5"}
    nm.on = HOME
    _fresh(svc)
    page, _sent = _question(c := web(service_factory=lambda: svc), {"_csrf": csrf(c)}, "/network/ap")
    said = " ".join(page.text.split())
    assert [n["uuid"] for n in ap_network.ap_fallback.needs_ap_card(svc, svc._nm_connections())] == [CLUB, HOME]
    assert "joins HomeWiFi or another network with Auto-join" in said and "Auto-join off for each of them" in said


def test_an_access_point_on_a_pulled_stick_does_not_wait_and_on_takes_the_card_that_is_there(two):
    """Its profile names the stick, so NetworkManager starts it on no other card."""
    svc, nm, _ = two
    _made(svc, nm)
    assert nm.where == {CARD: HOME, STICK: HOTSPOT} and _fresh(svc)["ap_auto"]
    svc._system.fs.dirs["/sys/class/net"].remove(STICK)
    del nm.where[STICK]
    view = _fresh(svc)
    assert (view["ap_auto"], view["ap_gone"]) == (False, True)
    assert "has no connection" in " ".join(svc.network_autojoin(HOME, False, ask=True).details)
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"] and nm.profiles[HOTSPOT][AUTO] == "no"     # it would start with the stick
    assert svc.network_ap_on(apply=True).ok and nm.profiles[HOTSPOT]["connection.interface-name"] == CARD
    view = _fresh(svc)
    assert (view["ap_auto"], view["ap_gone"]) == (True, False)


@pytest.mark.parametrize("home, remove", [(False, False), (False, True), (True, False)], ids=["off", "remove", "off, the box's own"])
@pytest.mark.parametrize("cable", ["", "192.168.7.2/24"], ids=["no cable", "cable in"])
def test_off_warns_that_the_box_is_out_of_reach_when_its_usual_wifi_is_not_in_range(pc, home, remove, cable):
    """It usually is not: the access point runs because no known network could be joined."""
    svc, nm, _ = pc
    if home:
        _home_box(nm)
        nm.profiles[HOME][AUTO] = "yes"
    else:
        _made(svc, nm)
    nm.cable = cable
    assert _fresh(svc)["mode"] == "ap"
    told = svc.network_ap_off(remove=remove).details
    assert any("joins its usual Wi-Fi" in line and "HomeWiFi" in line for line in told)
    warned = [line for line in told if "[warn]" in line and "unless HomeWiFi is in range, this box cannot be reached" in line]
    assert len(warned) == (not cable) and all(("until you restart it" in line) is home for line in warned)


def test_off_changes_no_network_and_the_usual_wifi_comes_back(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    asked = "\n".join(svc.network_ap_off().details)
    assert "cut off" in asked and "usual Wi-Fi by itself if it is in range: HomeWiFi" in asked and "stays off" in asked
    assert "only if its settings let that network in" in asked
    assert svc.network_ap_off(apply=True).ok
    out = _helper(svc)
    assert out["ok"] and out["op"] == "off" and nm.on == HOME
    assert nm.did("down", "modify", "delete", "add", "up") == [
        ["connection", "modify", HOTSPOT, "connection.autoconnect", "no"], ["connection", "down", HOTSPOT]]
    assert svc.network_view()["ap"] == "lhpc-hotspot"
    again = svc.network_ap_off(apply=True)
    assert again.ok and again.data["done"] and "off already" in again.summary


def test_the_off_question_warns_when_only_a_cable_is_left(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME]["connection.autoconnect"], nm.cable = "no", "192.168.7.2/24"
    _console(svc, "192.168.7.0/24")
    asked = "\n".join(svc.network_ap_off().details)
    assert "stays connected: Cable 192.168.7.2/24" in asked and "leave the cable plugged in" in asked


def test_the_off_question_does_not_hold_the_box_to_its_cable_while_a_second_card_is_connected(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.cable = "no", "192.168.7.2/24"
    _fresh(svc)
    asked = "\n".join(svc.network_ap_off().details)
    assert "stays connected: Cable 192.168.7.2/24" in asked and "192.168.1.40/24" in asked and "leave the cable plugged in" not in asked


@pytest.mark.parametrize("bind, lets_in", [("0.0.0.0", True), ("192.168.7.2", True), ("192.168.7.9", False), ("127.0.0.1", False)])
def test_a_cable_is_a_way_only_where_the_console_listens(pc, bind, lets_in):
    svc, _, _ = pc
    webserver.write_evidence(svc._paths, {"applied_snapshot": {
        "console": {"bind": bind, "port": 8443, "allowed_cidrs": ["0.0.0.0/0"]}, "proxies": []}})
    assert ap_network.console_open_to(svc, "192.168.7.2/24") is lets_in


@pytest.mark.parametrize("change", [{"allow_console": True}, {"pwfile": "psk"}, {"op": "remove", "own": False}],
                         ids=["opens the console", "has a password", "removes lhpc-ap"])
def test_a_damaged_off_record_does_nothing(pc, change):
    svc, nm, _ = pc
    _made(svc, nm)
    if change.pop("own", True) is False:
        nm.profiles[HOTSPOT]["connection.id"] = "lhpc-ap"
        svc._net_cap_cache = None
    assert svc.network_ap_off(apply=True).ok
    rec = json.loads(svc._net_pending_path().read_text())
    if "pwfile" in change:
        change["pwfile"] = str(svc._paths.under("state", f"network-psk-{rec['op_id']}"))
    svc._net_pending_path().write_text(json.dumps({**rec, **change}))
    assert svc.network_finalize(uuid=rec["uuid"], op_id=rec["op_id"], delay=0.0) == 1
    assert nm.did("down", "delete") == [] and nm.on == HOTSPOT


def _console_runs_for(svc, *cidrs):
    """The console lets these networks in, saved and applied."""
    nginx_fixture.console_open(svc, *cidrs)


def _shared_with(svc, *console, page):
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=list(console))
    config.save_stackweb_config(svc._paths, "meshcom", mode="lan", port=8444, allowed_cidrs=page)
    nginx_fixture.runs_saved(svc)


@pytest.mark.parametrize("on, due", [(True, False), (False, False), (True, True)], ids=["on", "off", "on, a new subnet waits"])
def test_remove_deletes_the_profile_and_closes_what_was_open_to_it(pc, monkeypatch, on, due):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOTSPOT if on else HOME
    _shared_with(svc, "192.168.1.0/24", "10.42.0.0/24", page=["10.42.0.0/24", "192.168.1.0/24"])
    applied = []
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: applied.append(1) or types.SimpleNamespace(ok=True, summary=""))
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    if due:                                                 # what is open is the network it still runs on
        _console_runs_for(svc, "192.168.1.0/24", "10.42.0.0/24", "10.43.0.0/24")
        assert svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM).ok
        nm.calls.clear()
    asked = "\n".join(svc.network_ap_off(remove=True).details)
    assert "deleted" in asked and "range it had before" in asked                # Remove does not know that range
    assert svc.network_ap_off(remove=True, apply=True).ok
    out, cfg = _helper(svc), svc.config()
    assert out["ok"] and "note" not in out and list(nm.profiles) == [HOME] and nm.did("modify") == []
    assert cfg.webserver.allowed_cidrs == ("192.168.1.0/24", *["10.43.0.0/24"] * due) and cfg.webserver.remote_exposed
    assert cfg.stackweb["meshcom"].allowed_cidrs == ("192.168.1.0/24",) and cfg.stackweb["meshcom"].remote
    assert applied == [1] and not cfg.firewall.ap_enabled and svc.network_view()["ap"] == ""


@pytest.mark.parametrize("card, net", [("wlan5", "10.42.0.0/24"), (CARD, "10.77.0.0/24")], ids=["its card", "its network"])
def test_remove_leaves_the_firewall_rules_of_another_access_point_on(pc, card, net):
    svc, nm, _ = pc
    _made(svc, nm)
    assert svc.firewall_configure(ap_enabled=True, ap_interface=card, ap_cidr=net).ok
    assert svc.network_ap_off(remove=True, apply=True).ok and _helper(svc)["ok"]
    assert svc.config().firewall.ap_enabled


def _rules(svc):
    svc._invalidate_config()
    fw = svc.config().firewall
    return fw.ap_enabled, fw.ap_interface, fw.ap_cidr


@pytest.mark.parametrize("way", ["the start", "the hand-over", "the profile", "the console's gate"])
@pytest.mark.parametrize("before, kept", [("none", False), ("off", False), ("on", True)],
                         ids=["the first start", "a start after Off", "its switch is on"])
def test_a_failed_start_takes_the_firewall_rules_it_saved_off_again(pc, monkeypatch, before, kept, way):
    """With them on, the firewall would let every address reach the console's port and the pages'."""
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    _shared_with(svc, "192.168.1.0/24", page=["192.168.1.0/24"])

    def console_from():
        return next(e["allow_cidrs"] for e in svc.firewall_candidate()["proxy_ingress"] if e["port"] == 8443)
    if before != "none":
        _made(svc, nm)
    if before == "off":
        assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    first = {"ssid": "shack-pc", "psk": PSK} if before == "none" else {}
    if way == "the start":
        nm.ups = ["fails"]
        assert svc.network_ap_now(apply=True, allow_console=False, **first).ok and not _helper(svc)["ok"]
    else:
        if way == "the hand-over":
            monkeypatch.setattr(svc, "_net_hand_over", lambda *_a, **_k: "the disk is full")
        elif way == "the console's gate":
            monkeypatch.setattr(svc, "_net_console_gate", lambda: (False, "not verified", []))
        else:                                                              # nothing can be stored in a profile
            answer = nm._answer
            monkeypatch.setattr(nm, "_answer", lambda args: (4, "") if args[1] in ("modify", "edit") else answer(args))
        switch = svc.network_ap_on if way == "the profile" else svc.network_ap_now
        res = switch(apply=True, allow_console=way == "the console's gate", **first)
        assert res.ok is (kept and way == "the profile")                   # it runs already: there is nothing to store
    assert _rules(svc)[0] is kept and console_from() == ([] if kept else ["192.168.1.0/24"])


@pytest.mark.parametrize("on, remove", [(True, True), (True, False), (False, True)], ids=["on, Remove", "on, Off", "it waits, Remove"])
def test_an_access_point_whose_profile_names_no_card_ends_like_one_that_does(pc, monkeypatch, on, remove):
    """A change by hand: its rules and its own address are still those of the card it runs on, or ran on."""
    svc, nm, _ = pc
    _made(svc, nm)
    _shared_with(svc, "192.168.1.0/24", "10.42.0.0/24", page=["192.168.1.0/24"])
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: types.SimpleNamespace(ok=True, summary=""))
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.on = "", HOTSPOT if on else HOME
    assert svc.network_ap_off(remove=remove, apply=True).ok
    if on:
        monkeypatch.setattr(net_devices, "addresses", lambda svc, *_a: {CARD: "10.42.0.1/24"})           # for a moment longer
    out = _helper(svc)
    assert out["ok"] and "note" not in out and not _rules(svc)[0]
    assert ("10.42.0.0/24" in svc.config().webserver.allowed_cidrs) is not remove


@pytest.mark.parametrize("card, stays", [("enp3s0", True), (CARD, False)], ids=["a shared cable", "its own card, for a moment"])
def test_remove_keeps_the_lists_only_for_another_device_with_the_access_points_address(pc, monkeypatch, card, stays):
    """NetworkManager gives a cable that it shares 10.42.0.1/24 too; the access point's card can have it a moment longer than its profile."""
    svc, nm, _ = pc
    _made(svc, nm)
    _shared_with(svc, "192.168.1.0/24", "10.42.0.0/24", page=["192.168.1.0/24"])
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: types.SimpleNamespace(ok=True, summary=""))
    nm.on, nm.cable = HOME, "10.42.0.1/24" if card != CARD else ""
    if card == CARD:
        monkeypatch.setattr(net_devices, "addresses", lambda svc, *_a: {CARD: "10.42.0.1/24"})
    assert svc.network_ap_off(remove=True, apply=True).ok
    out = _helper(svc)
    assert out["ok"] and HOTSPOT not in nm.profiles
    assert (f"({card}) is in it too" in out.get("note", ""), "10.42.0.0/24" in svc.config().webserver.allowed_cidrs) == (stays, stays)


@pytest.mark.parametrize("where", ["the call", "the helper"])
def test_a_start_that_fails_says_when_the_firewall_rules_could_not_be_taken_off(pc, monkeypatch, where):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    save = svc.firewall_configure
    monkeypatch.setattr(svc, "firewall_configure", lambda **kw: save(**kw) if kw.get("ap_enabled") else ActionResult(False, "the disk is full"))
    if where == "the call":
        monkeypatch.setattr(svc, "_net_hand_over", lambda *_a, **_k: "no helper")
        res = _on(svc)
        ok, said = res.ok, res.summary
    else:
        nm.ups = ["fails"]
        assert _on(svc).ok
        out = _helper(svc)
        ok, said = out["ok"], out["error"]
    assert not ok and _rules(svc)[0] is True
    assert "AP rules are still on (the disk is full)" in said and "Firewall page" in said


@pytest.mark.parametrize("way", ["the hand-over", "the profile"])
def test_rules_applied_by_hand_go_off_again_when_the_next_start_is_refused(pc, monkeypatch, way):
    """The first On saves them and asks for their apply; that nobody ran an access point yet is still true at the second."""
    svc, nm, _ = pc
    live = []
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: bool(live))
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    _shared_with(svc, "192.168.1.0/24", page=["192.168.1.0/24"])
    assert _on(svc).data["reason"] == "ap-rules-not-live" and _rules(svc)[0] is True
    live.append(1)
    if way == "the hand-over":
        monkeypatch.setattr(svc, "_net_hand_over", lambda *_a, **_k: "the disk is full")
    else:
        nm.stuck = True
    switch = svc.network_ap_now if way == "the hand-over" else svc.network_ap_on
    assert not switch(apply=True, ssid="shack-pc", psk=PSK, allow_console=False).ok
    console = next(e["allow_cidrs"] for e in svc.firewall_candidate()["proxy_ingress"] if e["port"] == 8443)
    assert _rules(svc)[0] is False and console == ["192.168.1.0/24"]


@pytest.mark.parametrize("before, where, silent, stay", [
    *[(before, "the call", silent, before == "on") for before in ("none", "off", "on") for silent in ("active", "profiles", "profile")],
    ("none", "the helper", "active", False), ("none", "the helper", "profile", False),
    ("off", "the helper", "active", True), ("off", "the helper", "profile", False)])
def test_a_start_that_networkmanager_leaves_without_an_answer_says_when_the_firewall_rules_stay(pc, monkeypatch, before, where, stay, silent):
    """Who knows that the access point is off takes them off; otherwise they stay, and the answer names them."""
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    if before != "none":
        _made(svc, nm)
    if before == "off":
        assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"] and _rules(svc)[0] is False
    first = {"ssid": "shack-pc", "psk": PSK} if before == "none" else {}
    if where == "the call":
        monkeypatch.setattr(svc, "_net_console_gate", lambda: nm.mute.add(silent) or (False, "not verified", []))
        res = svc.network_ap_now(apply=True, allow_console=True, **first)
        ok, said = res.ok, res.summary
    else:
        assert svc.network_ap_now(apply=True, allow_console=False, **first).ok
        nm.mute = {silent}
        out = _helper(svc)
        ok, said = out["ok"], out["error"]
    assert not ok and _rules(svc)[0] is stay
    assert ("firewall's AP rules are still on" in said) is stay


@pytest.mark.parametrize("silent", [("active",), ("profile",), ("active", "profiles", "profile")])
def test_a_start_without_an_answer_keeps_the_rules_of_the_boxs_own_access_point_and_does_not_send_to_switch_them_off(
        pc, monkeypatch, silent):
    """`lhpc-ap` comes back at the next restart, and its devices need the rules then."""
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    _home_box(nm)
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    assert svc.network_ap_now(apply=True).ok
    svc._net_cap_cache = None                                 # the helper is a process of its own
    nm.mute = set(silent)
    out = _helper(svc)
    assert _rules(svc)[0] is True and "switch them off" not in out.get("error", "")
    assert out["ok"] is False


@pytest.mark.parametrize("before", ["none", "off"])
def test_a_start_does_not_go_on_when_networkmanager_stops_to_say_what_is_on(pc, monkeypatch, before):
    """No answer is not "the access point is off": it would be started over a network that nobody named."""
    svc, nm, spawned = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    if before == "off":
        _made(svc, nm)
        assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    save, started = svc.firewall_configure, len(spawned)
    monkeypatch.setattr(svc, "firewall_configure", lambda **kw: (save(**kw), nm.mute.add("active"))[0])
    res = svc.network_ap_now(apply=True, allow_console=False, **({"ssid": "shack-pc", "psk": PSK} if before == "none" else {}))
    assert not res.ok and res.data == {"reason": "wifi-state-unread"} and len(spawned) == started


@pytest.mark.parametrize("silent, by_hand", [("active", False), ("profile", True)], ids=["no rules", "rules saved by hand"])
def test_without_lhpcs_firewall_a_start_without_an_answer_leaves_the_rules_alone_and_says_nothing(pc, monkeypatch, silent, by_hand):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "absent")
    _made(svc, nm)
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    if by_hand:
        assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    before = _rules(svc)
    assert before[0] is by_hand and svc.network_ap_now(apply=True, allow_console=False).ok
    nm.mute = {silent}
    out = _helper(svc)
    assert not out["ok"] and out["error"] and _rules(svc) == before and "firewall" not in out["error"]


RULES_ON = f"lhpc firewall --ap on --ap-interface {CARD} --ap-cidr 10.42.0.0/24"


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_before_the_firewall_is_installed_its_first_apply_is_not_offered_without_the_access_points_rules(pc, on):
    """On saves no rules while there is no firewall: its first apply would leave the devices that join without an address."""
    svc, nm, _ = pc
    _made(svc, nm)
    assert on or svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    line = svc.firewall_settings_view()["auto_line"]
    assert not _rules(svc)[0] and (RULES_ON in line) is on and "Run the apply command once" in line
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    svc._invalidate_config()
    assert RULES_ON not in svc.firewall_settings_view()["auto_line"]


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_a_save_that_leaves_the_access_point_without_the_firewalls_rules_says_what_it_means(pc, monkeypatch, on):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    _made(svc, nm)
    assert on or svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]

    def said(**kw):
        res = svc.firewall_configure(**kw)
        svc._invalidate_config()
        assert res.ok, res.summary
        return any("gets no address" in d for d in res.details) and any(RULES_ON in d for d in res.details)
    assert not said(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24")
    assert said(ap_enabled=False) is on
    assert not said(enabled=False)                      # without a firewall they get one
    assert said(enabled=True) is on
    assert said(ap_enabled=True, ap_interface=STICK, ap_cidr="10.42.0.0/24") is on
    assert said(ap_enabled=True, ap_interface=CARD, ap_cidr="10.43.0.0/24") is on
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")                  # its next start moves it there
    svc._invalidate_config()
    assert not said(ap_enabled=True, ap_interface=CARD, ap_cidr="10.43.0.0/24")


@pytest.mark.parametrize("case", ["a Wi-Fi card", "no Wi-Fi card", "an answer without a network"])
def test_rules_that_are_off_are_not_kept_quiet_about_while_networkmanager_does_not_answer(pc, case):
    svc, nm, _ = pc
    _made(svc, nm)
    assert RULES_ON in svc.firewall_settings_view()["auto_line"]                        # it answers
    nm._answer = lambda args: (0 if case == "an answer without a network" else 8, "")
    if case == "no Wi-Fi card":
        svc._system.fs.dirs["/sys/class/net"] = ["enp3s0"]
    _fresh(svc)
    svc._net_cap_cache = None
    res = svc.firewall_configure(ap_enabled=False)
    saved = " ".join(res.details)
    svc._invalidate_config()
    told = case == "a Wi-Fi card"
    assert res.ok
    for said in (saved, svc.firewall_settings_view()["auto_line"]):
        assert ("does not say whether the access point is on" in said, RULES_ON in said) == (told, told)
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    svc._invalidate_config()
    assert "does not say" not in svc.firewall_settings_view()["auto_line"]


def test_the_firewall_rules_stay_saved_when_the_start_waits_for_their_apply(pc, monkeypatch):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: False)
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    res = _on(svc)
    assert res.data["reason"] == "ap-rules-not-live" and _rules(svc) == (True, CARD, "10.42.0.0/24") and list(nm.profiles) == [HOME]


@pytest.mark.parametrize("name", ["lhpc-ap", "lhpc-hotspot"])
@pytest.mark.parametrize("on, starts_itself, rules", [(HOTSPOT, "no", True), (HOME, "yes", True), (HOME, "no", False)],
                         ids=["on and running", "on, the box on another Wi-Fi", "off"])
def test_the_recommended_firewall_settings_follow_the_access_points_switch(pc, name, on, starts_itself, rules):
    svc, nm, _ = pc
    _made(svc, nm)
    rules = rules or name == "lhpc-ap"                  # switched off, it comes back at the next restart
    nm.profiles[HOTSPOT].update({"connection.id": name, "connection.autoconnect": starts_itself})
    nm.on, svc._net_cap_cache = on, None
    for saved in (not rules, rules):
        assert svc.firewall_configure(ap_enabled=saved, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
        assert svc.firewall_configure(recommended=True).ok
        assert _rules(svc) == (rules, CARD, "10.42.0.0/24")


@pytest.mark.parametrize("card, cidr, subnet, kept", [
    (CARD, "10.77.0.0/24", "10.77.0.0/24", "10.77.0.0/24"), (CARD, "10.77.0.0/24", "10.42.0.0/24", "10.42.0.0/24"),
    (CARD, "10.55.0.0/24", "10.77.0.0/24", "10.42.0.0/24"), ("wlan1", "10.42.0.0/24", "10.42.0.0/24", "10.42.0.0/24")],
    ids=["the new subnet, for its next start", "a subnet nothing uses", "neither this one nor the new one", "another card"])
@pytest.mark.parametrize("on", [HOTSPOT, HOME], ids=["running", "waiting"])
def test_the_recommended_firewall_settings_keep_only_rules_that_the_access_point_needs(pc, on, card, cidr, subnet, kept):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.profiles[HOTSPOT][AUTO], svc._net_cap_cache = on, "yes", None
    config.set_network(svc._paths, ap_cidr=subnet)
    svc._invalidate_config()
    assert svc.firewall_configure(ap_enabled=True, ap_interface=card, ap_cidr=cidr).ok
    assert svc.firewall_configure(recommended=True).ok
    assert _rules(svc) == (True, CARD, kept)                            # nobody on CARD gets an address by wlan1's rules


@pytest.mark.parametrize("saved", [True, False], ids=["saved on", "saved off"])
@pytest.mark.parametrize("silent", ["active", "profiles", "settings"])
def test_without_an_answer_from_networkmanager_the_access_point_rules_stay_as_saved(pc, monkeypatch, silent, saved):
    svc, nm, _ = pc
    _made(svc, nm)
    assert svc.firewall_configure(ap_enabled=saved, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    svc._net_cap_cache, answer = None, nm._answer
    kind = {"active": lambda a: "--active" in a, "profiles": lambda a: a[-2:] == ["connection", "show"],
            "settings": lambda a: a[0] == "-g" and a[2:4] == ["connection", "show"]}[silent]
    monkeypatch.setattr(nm, "_answer", lambda args: (124, "") if kind(args) else answer(args))
    assert svc.firewall_configure(recommended=True).ok
    assert _rules(svc) == (saved, CARD, "10.42.0.0/24")


@pytest.mark.parametrize("on, card", [(HOTSPOT, CARD), (HOME, CARD)], ids=["running", "not running"])
def test_an_access_point_that_names_no_card(pc, on, card):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT].update({"connection.id": "lhpc-ap", "connection.autoconnect": "yes", "connection.interface-name": ""})
    nm.on, svc._net_cap_cache = on, None
    assert ap_network.switched_on(svc) == (card, "10.42.0.0/24")


def test_a_page_open_only_to_the_removed_access_point_goes_back_to_the_box_itself(pc, monkeypatch):
    # An empty list would mean every network.
    svc, nm, _ = pc
    _made(svc, nm)
    _shared_with(svc, "10.42.0.0/24", page=["10.42.0.0/24"])
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: types.SimpleNamespace(ok=False, summary="nginx says no"))
    assert svc.network_ap_off(remove=True, apply=True).ok
    out, cfg = _helper(svc), svc.config()
    assert out["ok"] and "nginx says no" in out["note"] and "press Apply on the Webserver page" in out["note"]
    assert (cfg.webserver.bind, cfg.webserver.remote_exposed) == ("127.0.0.1", False)
    assert cfg.stackweb["meshcom"].mode == "local"


@pytest.mark.parametrize("remove", [False, True], ids=["off", "remove"])
def test_off_and_remove_name_what_stays_open_while_the_settings_do_not_read(pc, remove):
    # The defaults let no network in and have no access point rules, so nothing seemed to be left.
    svc, nm, _ = pc
    _made(svc, nm)
    _shared_with(svc, "192.168.1.0/24", "10.42.0.0/24", page=["10.42.0.0/24"])
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    before = config.load_config(svc._paths)
    repair = settings_fixture.spoil(svc._paths.runtime_root)
    assert svc.network_ap_off(remove=remove, apply=True).ok
    out = _helper(svc)
    assert out["ok"] and nm.on != HOTSPOT and (HOTSPOT in nm.profiles) is not remove
    assert "AP rules may still be on" in out["note"] and ("10.42.0.0/24 could not be taken out" in out["note"]) is remove
    assert out["note"].count("config/local.toml cannot be read") == 1 + remove and "at line" not in out["note"]      # a page shows it
    assert out["note"].count("ompare with LHPC's own lhpc/data/defaults.toml") == 1 + remove
    repair()
    after = config.load_config(svc._paths)
    assert (after.webserver, after.stackweb, after.firewall) == (before.webserver, before.stackweb, before.firewall)


@pytest.mark.parametrize("change, done", [
    (lambda s: s.network_autojoin(HOME, False), lambda nm: nm.profiles[HOME][AUTO] == "no"),
    (lambda s: s.network_password(HOME, PSK), lambda nm: nm.did("edit") == [["connection", "edit", HOME]]),
    (lambda s: s.network_look_now(), lambda nm: nm.did("up")),
    (lambda s: s.network_ap_off(apply=True), lambda nm: nm.on != HOTSPOT)], ids=["Auto-join", "password", "Look now", "off"])
def test_the_way_to_the_box_can_be_changed_while_the_settings_do_not_read(pc, change, done):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME] |= {AUTO: "yes", FLAGS: "1", "802-11-wireless-security.key-mgmt": "wpa-psk"}
    _shared_with(svc, "192.168.1.0/24", page=[])
    settings_fixture.spoil(svc._paths.runtime_root)
    res = change(svc)
    assert res.ok, res.summary
    if svc._net_pending_path().exists():
        assert _helper(svc)["ok"]
    assert done(nm)


@pytest.mark.parametrize("how, tick, firewall, says", [
    ("syntax", False, "absent", ["cannot be read"]), ("table", True, "absent", ["cannot be read", "`lhpc doctor`", "clear the tick"]),
    ("table", False, "present", ["[firewall]"])], ids=["the file", "a table of it", "a table the firewall needs"])
def test_an_access_point_waits_while_the_settings_do_not_read(pc, monkeypatch, how, tick, firewall, says):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: firewall)
    _shared_with(svc, "192.168.1.0/24", page=[])
    assert svc.firewall_configure(mode="compatibility").ok
    settings_fixture.spoil(svc._paths.runtime_root, how)
    res = svc.network_ap_on(apply=True, ssid="shack-pc", psk=PSK, allow_console=tick)
    assert not res.ok and all(word in res.summary for word in says) and list(nm.profiles) == [HOME] and not svc._net_pending_path().exists()
    assert "ompare with " in res.summary
    assert "switch them off" not in res.summary                                 # this start saved no firewall rules


def test_remove_opens_nothing_that_was_only_saved(pc, monkeypatch):
    """An Apply would open every saved page, not only close the access point's network."""
    svc, nm, _ = pc
    _made(svc, nm)
    _console_runs_for(svc, "192.168.1.0/24", "10.42.0.0/24")
    config.save_stackweb_config(svc._paths, "meshcom", mode="lan", port=8444, access_mode="no-auth", allowed_cidrs=["0.0.0.0/0"])
    svc._invalidate_config()
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: pytest.fail("the page that was only saved opens with it"))
    assert ap_switch._close_pages(svc, "10.99.0.0/24") == []                    # let in nowhere: nothing to say
    assert svc.network_ap_off(remove=True, apply=True).ok
    out = _helper(svc)
    assert out["ok"] and "still let 10.42.0.0/24 in" in out["note"] and "Press Apply on the Webserver page" in out["note"]
    assert svc.config().webserver.allowed_cidrs == ("192.168.1.0/24",)


@pytest.mark.parametrize("on, mute", [(True, set()), (False, set()), (False, {"devices"})], ids=["on", "off", "its devices are not told"])
def test_remove_keeps_the_network_open_while_the_cable_is_in_it_too(pc, monkeypatch, on, mute):
    # Without it the console would close to the devices on the cable, for good.
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.cable = HOTSPOT if on else HOME, "10.42.0.77/24"
    _shared_with(svc, "10.42.0.0/24", page=["10.42.0.0/24"])
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: pytest.fail("nothing changed for the web pages"))
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    assert svc.network_ap_off(remove=True, apply=True).ok
    nm.mute = mute
    out, cfg = _helper(svc), svc.config()
    assert out["ok"] and "enp3s0" in out["note"] and HOTSPOT not in nm.profiles
    assert (cfg.webserver.allowed_cidrs, cfg.webserver.remote_exposed) == (("10.42.0.0/24",), True)
    assert cfg.stackweb["meshcom"].remote and not cfg.firewall.ap_enabled


@pytest.mark.parametrize("access, nets", [("no-auth", ["0.0.0.0/0"]), ("local-open-remote-auth", ["192.168.1.5/32"])],
                         ids=["a page for all", "a page for one device"])
def test_remove_applies_nothing_on_a_box_without_a_record_of_an_apply(pc, monkeypatch, access, nets):
    svc, nm, _ = pc
    _made(svc, nm)
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24", "10.42.0.0/24"])
    config.save_stackweb_config(svc._paths, "meshcom", mode="lan", port=8444, access_mode=access, allowed_cidrs=nets)
    svc._invalidate_config()
    assert not webserver.read_applied(svc._paths)
    monkeypatch.setattr(svc, "webserver_apply", lambda **kw: pytest.fail("the page that was only saved opens with it"))
    assert svc.network_ap_off(remove=True, apply=True).ok
    out = _helper(svc)
    assert out["ok"] and "10.42.0.0/24" in out["note"] and "Press Apply on the Webserver page" in out["note"]
    assert svc.config().webserver.allowed_cidrs == ("192.168.1.0/24",)


@pytest.mark.parametrize("address", ["not an address", None], ids=["odd", "no answer"])
def test_remove_deletes_nothing_when_the_network_to_close_is_not_known(pc, address):
    svc, nm, _ = pc
    _made(svc, nm)
    _shared_with(svc, "10.42.0.0/24", page=["10.42.0.0/24"])
    assert svc.network_ap_off(remove=True, apply=True).ok
    if address:
        nm.profiles[HOTSPOT]["ipv4.addresses"] = address
    else:
        nm.mute = {"profile"}
    out = _helper(svc)
    assert not out["ok"] and "was not removed" in out["error"] and HOTSPOT in nm.profiles and nm.on == HOTSPOT
    assert svc.config().webserver.allowed_cidrs == ("10.42.0.0/24",)


def test_a_failed_remove_keeps_profile_and_settings(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    _shared_with(svc, "10.42.0.0/24", page=["10.42.0.0/24"])
    assert svc.network_ap_off(remove=True, apply=True).ok
    nm.stuck = True
    out = _helper(svc)
    assert not out["ok"] and "could not be removed" in out["error"] and HOTSPOT in nm.profiles
    assert svc.config().webserver.allowed_cidrs == ("10.42.0.0/24",)


def test_the_boxs_own_access_point_goes_off_but_is_never_removed(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.id"] = "lhpc-ap"
    svc._net_cap_cache = None
    svc._net_view_invalidate()
    nm.profiles[HOME]["connection.autoconnect"] = "no"
    svc._net_view_invalidate()
    assert "until you restart it" in _loses_the_box(svc)                    # no network joins by itself
    nm.cable = "192.168.7.2/24"
    _console(svc, "192.168.7.0/24")
    refused = svc.network_ap_off(remove=True, apply=True)
    assert not refused.ok and "cannot be removed" in refused.summary
    asked = "\n".join(svc.network_ap_off().details)
    assert "on again after a restart" in asked
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"] and nm.on != HOTSPOT


def _without_login(svc, console, page_access):
    """The console and one stack page, open to 192.168.1.0/24 with these access modes. Returns the page's id and name."""
    radios_fixture.write(svc._paths.runtime_root)
    page = next(p for p in svc.web_pages() if p.page_id.startswith("meshcom"))
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24"],
                                 access_mode=console)
    config.save_stackweb_config(svc._paths, page.page_id, mode="lan", port=8444, access_mode=page_access,
                                allowed_cidrs=["192.168.1.0/24"])
    svc._invalidate_config()
    return page.page_id, page.label


def _question(c, sent, to="/network/ap"):
    """The page that asks before the access point goes on, and its form's fields: {name: value or, for a tick, on or off}."""
    asked = htmlq.parse(c.post(to, data=sent).get_data(as_text=True))
    form = asked.within(asked.find("form", action=to)[0])
    return asked, {e["name"]: e.has_attr("checked") if e["type"] == "checkbox" else e["value"] for e in form.find("input") if e["name"]}


@pytest.mark.parametrize("console, page_access, names", [
    ("local-open-remote-auth", "auth-everywhere", None), ("local-open-remote-auth", "no-auth", "PAGE"),
    ("no-auth", "auth-everywhere", "the console"), ("no-auth", "no-auth", "the console, PAGE")])
@pytest.mark.parametrize("tick", [True, False])
def test_the_access_point_opens_what_has_no_login_only_with_the_tick_beside_its_name(pc, web, csrf, monkeypatch, console,
                                                                                    page_access, names, tick):
    """From the question to the access point that runs. The tick is on at first; with something open without a login it
    stands in a red box, under the names."""
    svc, *_ = pc
    page, label = _without_login(svc, console, page_access)
    monkeypatch.setattr(svc, "webserver_apply", lambda: types.SimpleNamespace(ok=True, summary="", next_commands=[], data={}))
    monkeypatch.setattr(svc, "_net_console_gate", lambda: (True, "", []))
    c = web(service_factory=lambda: svc)
    asked, fields = _question(c, {"_csrf": csrf(c)})
    red = asked.by_id("without-login")
    assert (red is not None) is (names is not None) and fields["allow_console"] is True
    assert len(asked.find("input", name="allow_console")) == 1
    if names:
        assert f"everybody on this access point could open {names.replace('PAGE', label)}." in red.text
        assert [e["name"] for e in asked.within(red).find("input", type="checkbox")] == ["allow_console"]
    sent = {k: v for k, v in {**fields, "ssid": "shack-pc", "psk": PSK, "allow_console": "1"}.items() if tick or k != "allow_console"}
    assert c.post("/network/ap", data=sent).status_code in (302, 303)
    out = _helper(svc)
    svc._invalidate_config()
    saved = svc.config()
    assert out["ok"] and out["console"] == ("applied" if tick else "off")
    assert ["10.42.0.0/24" in x.allowed_cidrs for x in (saved.webserver, saved.stackweb[page])] == [tick, tick]
    assert out.get("without_login", []) == (names.replace("PAGE", label).split(", ") if tick and names else [])


@pytest.mark.parametrize("tick", [True, False])
def test_the_first_on_opens_what_has_no_login_only_with_the_tick_beside_its_name(pc, web, csrf, monkeypatch, tick):
    svc, nm, spawned = pc
    page, label = _without_login(svc, "no-auth", "no-auth")
    monkeypatch.setattr(svc, "webserver_apply", lambda: types.SimpleNamespace(ok=True, summary="", next_commands=[], data={}))
    monkeypatch.setattr(svc, "_net_console_gate", lambda: (True, "", []))
    c = web(service_factory=lambda: svc)
    asked, fields = _question(c, {"_csrf": csrf(c)}, "/network/ap-on")
    assert f"everybody on this access point could open the console, {label}." in asked.by_id("without-login").text
    sent = {k: v for k, v in {**fields, "ssid": "shack-pc", "psk": PSK, "allow_console": "1"}.items() if tick or k != "allow_console"}
    assert c.post("/network/ap-on", data=sent).status_code in (302, 303)
    assert nm.on != HOTSPOT and nm.profiles[HOTSPOT][AUTO] == "yes" and len(spawned) == tick
    if tick:
        assert _helper(svc)["without_login"] == ["the console", label]
    svc._invalidate_config()
    saved = svc.config()
    assert ["10.42.0.0/24" in x.allowed_cidrs for x in (saved.webserver, saved.stackweb[page])] == [tick, tick]


@pytest.mark.parametrize("typed", [True, False])
def test_a_refused_access_point_asks_again_with_the_tick_as_it_was_set(pc, web, csrf, typed):
    """The password is too short."""
    svc, *_ = pc
    _without_login(svc, "no-auth", "no-auth")
    c = web(service_factory=lambda: svc)
    sent = {"_csrf": csrf(c), "confirmed": "yes", "ssid": "shack-pc", "psk": "short", "without_login": "console",
            **({"allow_console": "1"} if typed else {})}
    asked, fields = _question(c, sent)
    assert asked.by_id("network-refused") is not None and asked.by_id("without-login") is not None
    assert fields["allow_console"] is typed


@pytest.mark.parametrize("access", ["local-open-remote-auth", "no-auth"])
def test_a_refused_access_point_greys_a_tick_that_cannot_be_followed_any_more(pc, web, csrf, access):
    """Web server settings were saved in another tab after the question: the page shows the tick off, and goes on without it."""
    svc, nm, _ = pc
    _without_login(svc, access, "auth-everywhere")
    nginx_fixture.runs_saved(svc)
    c = web(service_factory=lambda: svc)
    config.save_webserver_config(svc._paths, allowed_cidrs=["10.0.0.0/8"])
    svc._invalidate_config()
    sent = {"_csrf": csrf(c), "confirmed": "yes", "ssid": "shack-pc", "psk": PSK, "without_login": "console"}
    asked, fields = _question(c, {**sent, "allow_console": "1"})
    [tick] = asked.find("input", name="allow_console")
    said = asked.by_id("network-refused").text
    assert "clear the tick" in said and ".." not in said
    assert tick.has_attr("disabled") and fields["allow_console"] is False and HOTSPOT not in nm.profiles
    c.post("/network/ap", data=sent)
    assert HOTSPOT in nm.profiles


@pytest.mark.parametrize("to, sent, limits", [
    ("/network/ap-on", {}, ("8", "63", True)), ("/network/connect", {"ssid": "Club"}, (None, None, False)),
    ("/network/password", {"uuid": HOME}, ("8", "64", True))])
def test_a_wifi_password_is_typed_hidden_with_an_eye_to_show_it(pc, web, csrf, to, sent, limits):
    svc, *_ = pc
    c = web(service_factory=lambda: svc)
    asked, _fields = _question(c, {"_csrf": csrf(c), **sent}, to)
    form = asked.within(asked.find("form", action=to)[0])
    [psk] = form.find("input", name="psk")
    assert psk["type"] == "password" and (psk["minlength"], psk["maxlength"], psk.has_attr("required")) == limits
    assert [f for f in asked.find("label") if f["for"] == psk["id"]]
    [eye] = form.find("button", **{"data-reveal": psk["id"]})
    assert eye["type"] == "button" and eye.has_attr("hidden") and eye["aria-label"] == "Show the password"


def test_the_access_point_asks_again_when_more_has_no_login_than_its_question_named(pc, monkeypatch):
    """A page lost its login after the question: nothing is made before the page is named too."""
    svc, nm, _ = pc
    page, label = _without_login(svc, "no-auth", "no-auth")
    nginx_fixture.runs_saved(svc)
    res = _on(svc, allow_console=True, without_login=["console"])
    assert not res.ok and label in res.summary and HOTSPOT not in nm.profiles
    assert _on(svc, allow_console=True, without_login=["console", page]).ok and HOTSPOT in nm.profiles


@pytest.mark.parametrize("tick", [True, False])
def test_the_tick_waits_for_an_apply_and_nothing_is_made_before(pc, tick):
    """Other web server settings are saved and not applied: opening the console would apply them too."""
    svc, nm, _ = pc
    nginx_fixture.console_open(svc, "192.168.1.0/24")
    config.save_webserver_config(svc._paths, allowed_cidrs=["192.168.1.0/24", "10.0.0.0/8"])
    svc._invalidate_config()
    nm.calls.clear()
    res = _on(svc, allow_console=tick)
    assert res.ok is not tick and ("Press Apply" in res.summary and "clear the tick" in res.summary) is tick
    assert bool(nm.did("add")) is not tick and (HOTSPOT in nm.profiles) is not tick


def test_the_question_before_a_join_on_a_pc_says_what_is_open_without_a_login_once(pc, web, csrf):
    svc, *_ = pc
    _, label = _without_login(svc, "local-open-remote-auth", "no-auth")
    c = web(service_factory=lambda: svc)
    asked = htmlq.parse(c.post("/network/connect", data={"_csrf": csrf(c), "ssid": "Club", "allow_console": "1"}).get_data(as_text=True))
    red = asked.by_id("without-login").text
    assert "everybody" in red and label in red and "at the box itself" in red and "SSH" not in red
    assert "client certificate" not in asked.text


@pytest.mark.parametrize("fault", ["", "fails", "no address"])
def test_a_join_on_a_pc_is_kept_only_when_it_worked(pc, monkeypatch, fault):
    svc, nm, _ = pc
    monkeypatch.setattr(service_network, "time", ap_network.time)          # the wait for an address, on the box's clock
    nm.ups = [fault or "ok"]
    asked = "\n".join(svc.network_connect(ssid="Club").details)
    assert "leaves the Wi-Fi 'HomeWiFi'" in asked and "own AP" not in asked and "AP goes DOWN" not in asked
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok
    assert nm.profiles[HOTSPOT]["connection.autoconnect"] == "no"          # it would start before the helper has the password
    out = _helper(svc)
    assert out["ok"] is not bool(fault) and "own AP" not in out.get("error", "")
    assert not fault or out["error"].endswith("; the box is back on HomeWiFi")
    assert [p["connection.autoconnect"] for u, p in nm.profiles.items() if u != HOME] == ([] if fault else ["yes"])
    assert nm.profiles[HOME]["connection.autoconnect"] == "yes" and PSK not in json.dumps(nm.calls)


def test_only_a_ticked_new_network_is_stored_as_one_that_hides_its_name(pc):
    svc, nm, _ = pc
    assert svc.network_connect(uuid=HOME, hidden=True, allow_console=False, apply=True).ok and _helper(svc)["ok"]
    assert "802-11-wireless.hidden" not in json.dumps(nm.calls), "a stored network keeps what it has"
    for hidden, stored, psk, key in ((True, "yes", PSK, "wpa-psk"), (True, "yes", "", None), (False, None, PSK, "wpa-psk")):
        assert svc.network_connect(ssid="Club", psk=psk, hidden=hidden, allow_console=False, apply=True).ok and _helper(svc)["ok"]
        assert nm.profiles[HOTSPOT].get("802-11-wireless.hidden") == stored
        assert nm.profiles[HOTSPOT].get("802-11-wireless-security.key-mgmt") == key
        assert svc.network_forget(HOTSPOT).ok


@pytest.mark.parametrize("ran, saved", [("192.168.1.0/24", "10.64.0.0/16"), ("10.64.0.0/16", "192.168.1.0/24"), (None, "192.168.1.0/24"),
                                        ("192.168.1.0/24", None)],
                         ids=["closed, not applied", "opened, not applied", "never applied", "back to the box, not applied"])
def test_a_join_without_the_tick_does_not_call_saved_settings_live(pc, web, ran, saved):
    svc, _nm, _ = pc
    radios_fixture.write(svc._paths.runtime_root)

    def save(net):
        config.save_stackweb_config(svc._paths, "graywolf@r1", port=8451, access_mode="no-auth",
                                    **({"mode": "lan", "allowed_cidrs": [net]} if net else {"mode": "local"}))
        config.save_webserver_config(svc._paths, **({"bind": "0.0.0.0", "remote_exposed": True, "allowed_cidrs": [net]} if net else
                                                    {"bind": "127.0.0.1", "remote_exposed": False}))
        svc._invalidate_config()
    if ran:
        save(ran)
        nginx_fixture.runs_saved(svc)
    save(saved)
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok and _helper(svc)["ok"]
    client = web(service_factory=lambda: svc)

    def says():
        svc._net_view_invalidate()
        page = htmlq.parse(client.get("/stacks?open=network").get_data(as_text=True))
        return page.by_id("network-outcome").text
    text = says()
    assert "What is open there now is not known" in text and "Press Apply on the Webserver page" in text, text
    assert not any(w in text for w in ("Already open", "Open there before", "did not open itself", "without a login"))
    settings_fixture.spoil(svc._paths.runtime_root)
    assert "is not known: the settings cannot be read." in (text := says()) and "Press Apply" not in text, text


def test_a_join_without_the_tick_while_an_apply_waits_for_the_firewall(pc):
    """Saved for the joined network, and that Apply waits: nginx still runs the old settings."""
    svc, _nm, _ = pc
    radios_fixture.write(svc._paths.runtime_root)
    nginx_fixture.console_open(svc, "10.64.0.0/16")
    config.save_webserver_config(svc._paths, allowed_cidrs=["192.168.1.0/24"])
    svc._invalidate_config()
    cfg = svc.config()
    assert svc._ws_apply_pending_set(svc._ws_policy(svc._stack_web_proxies(cfg), cfg))
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok
    out = _helper(svc)
    assert out["ok"] and out.get("unsure") and not out.get("already")


def test_a_box_that_never_opened_anything_says_so_plainly(pc, web):
    svc, _nm, _ = pc
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok
    out = _helper(svc)
    assert out["ok"] and out["already"] is False and out["open"] == "" and "unsure" not in out


@pytest.mark.parametrize("console, page, says, never", [
    ("192.168.1.0/24", ("local-open-remote-auth", "10.64.0.0/16"), ("there before", "LHPC"), ("did not open", "Graywolf")),
    ("10.64.0.0/16", ("no-auth", "192.168.1.0/24"), ("without a login: Graywolf APRS @r1",), ("did not open",)),
    ("192.168.1.0/24", ("no-auth", "192.168.1.0/24"), ("without a login: Graywolf APRS @r1",), ("did not open",)),
    ("10.64.0.0/16", ("local-open-remote-auth", "10.64.0.0/16"), ("did not open",), ("without a login", "there before", "Graywolf")),
], ids=["the console", "a page without a login", "both", "nothing"])
def test_a_join_without_the_tick_says_what_was_open_there_before(pc, web, console, page, says, never):
    svc, _nm, _ = pc
    radios_fixture.write(svc._paths.runtime_root)
    config.save_stackweb_config(svc._paths, "graywolf@r1", port=8451, mode="lan", access_mode=page[0], allowed_cidrs=[page[1]])
    _console_runs_for(svc, console)
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok and _helper(svc)["ok"]
    svc._net_view_invalidate()
    page = htmlq.parse(web(service_factory=lambda: svc).get("/stacks?open=network").get_data(as_text=True))
    box = page.by_id("network-outcome")
    text = " ".join(box.text.split())
    assert all(x in text for x in says) and not any(x in text for x in never), text


@pytest.mark.parametrize("was_on", [HOME, ""], ids=["from HomeWiFi", "from nothing"])
@pytest.mark.parametrize("fault", ["fails", "later", "no address"])
def test_a_failed_join_names_the_network_it_could_not_remove(pc, monkeypatch, fault, was_on):
    svc, nm, _ = pc
    nm.on = was_on
    monkeypatch.setattr(service_network, "time", ap_network.time)
    nm.ups = [fault]
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok
    nm.stuck = True
    out = _helper(svc)
    assert not out["ok"] and ("no IPv4 address" if fault == "no address" else "activation failed") in out["error"]
    assert "could not be removed: forget it" in out["error"]


@pytest.mark.parametrize("case, does, says", [
    ("no address", "", ["back on its access point"]), ("it does not come", "down", ["could not be started again", ap_switch.BACK]),
    ("cannot end it", "down", ["could not be started again", "could not leave that network"]),
    ("a new one", "delete", ["back on its access point"]), ("not told", "", ["back on its access point"]),
    ("off by now", "", ["back on its access point"]), ("on another by then", "", ["back on its access point"]),
    ("at the last moment", "", None), ("while it is asked", "", None), ("after another one", "", None)])
def test_a_stored_network_without_an_ipv4_address_gives_the_card_back_to_the_access_point(pc, monkeypatch, case, does, says):
    """NetworkManager calls a network with IPv6 alone connected; LHPC opens to IPv4 networks only. `says`: None = the join worked."""
    svc, nm, _ = pc
    _home_box(nm)
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    nm.profiles[HOTSPOT][AUTO] = "no" if case == "off by now" else "yes"
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, apply=True).ok
    if case == "a new one":
        pending = svc._net_pending_path()
        pending.write_text(json.dumps({**json.loads(pending.read_text()), "made": True}))
    clock, real = ap_network.time, nm.run
    monkeypatch.setattr(service_network, "time", clock)
    nm.ups, late = ["no address"], clock.monotonic() + svc.NET_HELPER_BUDGET_S

    def run(argv, timeout=None, **kw):
        if case in ("it does not come", "cannot end it") and argv[1:4] == ["connection", "up", HOTSPOT]:
            return nm._res(4, "")
        if argv[0] == "ip" and len(nm.did("up")) == 1 and not nm.did("down"):
            if case == "not told":
                return nm._res(8, "")
            nm.address = case == "after another one" or case in ("at the last moment", "while it is asked") and clock.monotonic() >= late
            if case == "while it is asked" and not nm.address:      # this answer comes after the deadline
                clock.sleep(late - clock.monotonic())
            nm.where[CARD] = HOME if case == "on another by then" else nm.on if case == "after another one" else CLUB
        if argv[-1] == "--active" and case == "after another one":
            nm.where[CARD] = CLUB if clock.monotonic() >= late - 60 else HOME
        nm.stuck = case == "cannot end it" and argv[1:3] == ["connection", "down"]
        return real(argv, timeout=timeout, **kw)
    svc._system.runner.run = run
    out = _helper(svc)
    assert nm.did("down", "delete") == ([["connection", does, CLUB]] if does else [])
    assert nm.on == (CLUB if case == "cannot end it" or says is None else HOTSPOT) and out["ok"] is (says is None)
    if says is not None:
        assert all(part in out["error"] for part in ["no IPv4 address", *says]), out["error"]
        assert out["error"].endswith(says[-1]), out["error"]


@pytest.mark.parametrize("fault, says", [("fails", "activation failed"), ("moves", "no IPv4 address"), ("later", "")],
                         ids=["the join fails", "the card changes hands", "joined after a wait"])
def test_a_join_counts_only_on_the_card_it_was_asked_for(two, monkeypatch, fault, says):
    """Club is asked for on the stick, and NetworkManager puts it on the first card and another network on the stick."""
    svc, nm, _ = two
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes"}
    nm.where = {CARD: HOME, STICK: ""}
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, card=STICK, apply=True).ok
    real = nm.run

    def run(argv, timeout=None, **kw):
        if argv[1:3] == ["connection", "up"] and fault != "later":
            nm.where = {CARD: CLUB, STICK: HOME}
            return nm._res(4 if fault == "fails" else 0, "")
        return real(argv, timeout=timeout, **kw)
    svc._system.runner.run = run
    monkeypatch.setattr(service_network, "time", ap_network.time)          # the wait for an address, on the box's clock
    nm.ups = ["later"] if fault == "later" else nm.ups
    out = _helper(svc)
    assert out["ok"] is (fault == "later") and says in out.get("error", "")


@pytest.mark.parametrize("made", [True, False], ids=["first start", "start again"])
@pytest.mark.parametrize("auto, ups, on, says", [
    ("no", ["no address", "ok"], HOME, "; the box is back on HomeWiFi"),
    ("no", ["fails", "ok"], HOME, "; the box is back on HomeWiFi"), ("no", ["fails", "fails"], "", "; HomeWiFi could not be joined again"),
    ("no", ["fails", "no address"], HOME, "; the box is back on HomeWiFi, without an IPv4 address"),
    ("yes", ["fails"], HOME, "; the box is back on HomeWiFi"), ("no, but Club", ["fails", "ok"], HOME, "; the box is back on HomeWiFi")],
    ids=["no address", "no Auto-join", "it is gone", "it gives no address", "Auto-join", "another one has Auto-join"])
def test_a_failed_start_of_the_access_point_does_not_leave_the_box_without_its_wifi(pc, made, auto, ups, on, says):
    """NetworkManager ends the Wi-Fi for the start, and joins it again by itself only with Auto-join."""
    svc, nm, _ = pc
    if not made:
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO] = "no"
    if auto == "no, but Club":
        auto, nm.profiles[CLUB] = "no", {"connection.id": "Club", AUTO: "yes"}
    nm.profiles[HOME][AUTO], nm.on, nm.ups = auto, HOME, list(ups)
    _fresh(svc)
    assert (_on(svc) if made else svc.network_ap_now(apply=True, allow_console=False)).ok
    out = _helper(svc)
    assert not out["ok"] and nm.on == on and len([c for c in nm.did("up") if HOME in c]) == (auto == "no")
    assert out["error"].endswith(says)


def test_a_failed_start_of_the_boxs_own_access_point_after_off_goes_back_to_the_wifi(pc):
    """Off lasts until the restart, so NetworkManager starts neither of the two by itself."""
    svc, nm, _ = pc
    _home_box(nm)
    ap_fallback.disarm(svc, HOTSPOT, home=True)
    nm.on, nm.ups = HOME, ["fails", "ok"]
    _fresh(svc)
    assert svc.network_ap_now(apply=True).ok
    out = _helper(svc)
    assert not out["ok"] and nm.on == HOME and out["error"].endswith("; the box is back on HomeWiFi")
    nm.restart()
    assert nm.profiles[HOTSPOT][AUTO] == "yes", "the box's own access point starts again after a restart"


@pytest.mark.parametrize("came_from, ups, on, says", [
    (HOTSPOT, ["fails", "ok"], HOTSPOT, "back on 10.42.0.1/24"), (HOME, ["fails", "ok"], HOME, "; the box is back on HomeWiFi"),
    (HOME, ["fails", "fails"], HOTSPOT, "; HomeWiFi could not be joined again")], ids=["the access point", "HomeWiFi", "that fails too"])
def test_a_failed_start_on_a_new_subnet_goes_back_to_what_the_box_was_on(pc, monkeypatch, came_from, ups, on, says):
    """Not to the access point on its old subnet, for which the firewall has no rules any more, when the box was on a Wi-Fi."""
    svc, nm, _ = pc
    _home_box(nm)
    nm.on, nm.ups = came_from, list(ups)
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    monkeypatch.setattr(ap_network, "firewall_refusal", lambda svc: None)
    monkeypatch.setattr(ap_network, "console_refusal", lambda svc, change="": None)
    _fresh(svc)
    assert svc.network_ap_now(apply=True).ok
    out = _helper(svc)
    assert not out["ok"] and nm.on == on and out["error"].endswith(says) and nm.profiles[HOTSPOT]["ipv4.addresses"] == "10.42.0.1/24"


@pytest.mark.parametrize("question", [0, 1], ids=["which Wi-Fi is on", "what is on its card"])
@pytest.mark.parametrize("made", [True, False], ids=["first start", "start again"])
def test_nothing_is_started_while_networkmanager_does_not_say_what_the_start_would_end(pc, monkeypatch, made, question):
    svc, nm, _ = pc
    if not made:
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO], nm.on = "no", HOME
    assert (_on(svc) if made else svc.network_ap_now(apply=True, allow_console=False)).ok
    run, silent = svc._system.runner.run, []
    monkeypatch.setattr(ap_network, "_refusal_now", lambda *_a: silent.extend([False] * question + [True, True]))      # they ask it, too
    svc._system.runner.run = lambda argv, timeout=None, **kw: (
        nm._res(8, "") if argv[-1] == "--active" and silent and silent.pop(0) else run(argv, timeout, **kw))
    out = _helper(svc)
    assert not out["ok"] and "did not say which Wi-Fi is on" in out["error"] and not silent
    assert nm.on == HOME and nm.did("up") == [] and (HOTSPOT in nm.profiles) is not made


@pytest.mark.parametrize("waits", [False, True], ids=["", "the access point waits"])
@pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
@pytest.mark.parametrize("auto, ups, on, says", [
    ("no", ["fails"], HOME, "; the box is back on HomeWiFi"), ("no", ["no address"], HOME, "; the box is back on HomeWiFi"),
    ("no", ["fails"] * 3, "", "; HomeWiFi could not be joined again — "), ("no", ["no address", "fails", "fails"], "", "; HomeWiFi could not be joined again — "),
    ("yes", ["fails"], HOME, "; the box is back on HomeWiFi")],
    ids=["no Auto-join", "no address", "it is gone", "no address, and it is gone", "Auto-join"])
def test_a_failed_join_does_not_leave_the_box_without_the_wifi_it_was_on(pc, monkeypatch, stored, auto, ups, on, says, waits):
    """NetworkManager joins that one again by itself only with Auto-join, and an access point that is switched on before it."""
    svc, nm, _ = pc
    if waits:
        _made(svc, nm)
        nm.on, on, says = HOME, on or HOTSPOT, says + ap_switch.BACK * says.endswith("— ")
    monkeypatch.setattr(service_network, "time", ap_network.time)
    nm.profiles[HOME][AUTO], nm.ups, nm.lingers = auto, list(ups), True
    if stored:
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), apply=True).ok
    out = _helper(svc)
    assert not out["ok"] and nm.on == on and out["error"].endswith(says + ap_switch.KNOWN * says.endswith("— ")) and nm.profiles[HOME][AUTO] == auto


def test_a_second_join_of_the_network_the_box_is_on_does_not_end_it(pc, monkeypatch):
    """Without an address for now, but there is nothing else to go back to."""
    svc, nm, _ = pc
    monkeypatch.setattr(service_network, "time", ap_network.time)
    nm.ups = ["no address"]
    assert svc.network_connect(uuid=HOME, apply=True).ok
    assert "no IPv4 address" in (said := _helper(svc)["error"]) and "back on" not in said and nm.on == HOME and nm.did("down") == [] and len(nm.did("up")) == 1


def _breaks_off(*_a, **_kw):
    raise RuntimeError("nginx said no")


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
@pytest.mark.parametrize("came_from, opens, before, stays", [
    ("the access point", "yes", "10.42.0.0/24", True), ("the access point", "fails", "10.42.0.0/24", False),
    ("the access point", "refused", "10.42.0.0/24", False), ("the access point", "fails", "192.168.0.0/16", True),
    ("HomeWiFi", "yes", "10.42.0.0/24", True), ("HomeWiFi", "fails", "10.42.0.0/24", False), ("HomeWiFi", "refused", "10.42.0.0/24", False),
    ("HomeWiFi", "waits", "10.42.0.0/24", False), ("HomeWiFi", "an install runs", "10.42.0.0/24", False), ("nothing", "fails", "10.42.0.0/24", True),
    ("nothing, the access point waits", "fails", "10.42.0.0/24", False), ("HomeWiFi, the access point waits", "yes", "10.42.0.0/24", True), ("HomeWiFi, the access point waits", "fails", "10.42.0.0/24", False),
    ("HomeWiFi", "breaks off", "10.42.0.0/24", False), ("HomeWiFi, the access point waits", "breaks off", "10.42.0.0/24", False),
    ("the access point", "breaks off", "10.42.0.0/24", False), ("nothing", "breaks off", "10.42.0.0/24", True),
    ("nothing", "the Apply breaks off", "10.42.0.0/24", True), ("HomeWiFi", "the Apply breaks off", "10.42.0.0/24", False)])
def test_a_ticked_join_counts_only_when_lhpc_is_open_there(pc, monkeypatch, came_from, opens, before, stays, stored):
    """Else a box without a screen would be on a network where nobody can open LHPC, and join it again after each restart."""
    svc, nm, _ = pc
    if "access point" in came_from:
        _made(svc, nm)
    if came_from != "the access point":
        nm.profiles[HOME][AUTO], nm.on = "no", HOME if "HomeWiFi" in came_from else ""       # only LHPC joins it again
    nginx_fixture.console_open(svc, before)
    if stored:
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), allow_console=True, apply=True).ok
    seen, no = [], "nginx said no"
    monkeypatch.setattr(svc, "webserver_apply", lambda: seen.append((nm.on, nm.profiles[nm.on][AUTO])) or ActionResult(
        opens == "yes", no, next_commands=["sudo bash firewall-apply.sh"] if opens == "waits" else []))
    if opens in ("refused", "an install runs"):             # the install began after the join's own look at the lock
        monkeypatch.setattr(open_network, "let_in", lambda *_a: seen.append((nm.on, nm.profiles[nm.on][AUTO])) or (
            "refused" if opens == "refused" else "error", no))
    if opens == "the Apply breaks off":
        monkeypatch.setattr(svc, "webserver_apply", lambda: seen.append((nm.on, nm.profiles[nm.on][AUTO])) or _breaks_off())
    if opens == "breaks off":                               # after the Apply worked
        monkeypatch.setattr(svc, "webserver_apply", lambda: seen.append((nm.on, nm.profiles[nm.on][AUTO])) or ActionResult(True, "applied"))
        monkeypatch.setattr(open_network, "came_of", _breaks_off)
    out = _helper(svc)
    [(joined, auto)] = seen
    assert auto == "no", "a power cut before LHPC is open there: the box does not join it by itself"
    assert (out["ok"], nm.on == joined) == (stays, stays) and nm.profiles.get(joined, {}).get(AUTO) == ("yes" if stays else "no" if stored else None)
    says = {"the access point": "; the box is back on its access point", "nothing, the access point waits": f" — {ap_switch.BACK}"}
    assert stays or ("Not all could be opened to that network: " in out["error"] and no in out["error"] and out["error"].endswith(says.get(came_from, "; the box is back on HomeWiFi")))
    assert stays or nm.on == (HOTSPOT if came_from in says else HOME)


def test_a_join_without_the_tick_stays_when_the_look_at_the_firewall_breaks_off(pc, monkeypatch):
    svc, nm, _ = pc
    nginx_fixture.console_open(svc, "192.168.0.0/16")
    _fresh(svc)
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok
    monkeypatch.setattr(svc, "_fw_integration_state", _breaks_off)
    out = _helper(svc)
    assert out["ok"] and out["already"] and nm.on != HOME and "cannot confirm" in out.get("kept_out", "")


@pytest.mark.parametrize("ups, waits, on, says", [
    (["ok"], False, HOME, "; the box is back on HomeWiFi"),
    (["ok", "fails"], True, CLUB, "; HomeWiFi could not be joined again — the box could not leave that network"),
    (["ok", "fails"], False, CLUB, "; HomeWiFi could not be joined again — the box stays on that network")],
    ids=["HomeWiFi takes the card", "HomeWiFi is gone", "HomeWiFi is gone, no access point"])
def test_a_network_that_does_not_end_does_not_keep_the_box_when_lhpc_is_not_open_there(pc, monkeypatch, ups, waits, on, says):
    svc, nm, _ = pc
    if waits:
        _made(svc, nm)
        nm.on = HOME
    nm.profiles[HOME][AUTO], nm.profiles[CLUB] = "no", {"connection.id": "Club", AUTO: "no"}
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, allow_console=True, apply=True).ok
    real, nm.ups = nm._answer, list(ups)

    def answer(args):
        if args[:3] == ["connection", "up", HOME] and nm.ups == ["fails"]:              # it is out of range, Club stays on the card
            return 4, ""
        return (4, "") if args[:2] == ["connection", "down"] else real(args)
    monkeypatch.setattr(nm, "_answer", answer)
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    assert not out["ok"] and nm.on == on and "nginx said no" in out["error"] and out["error"].endswith(says)


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
@pytest.mark.parametrize("again", [True, False], ids=["it comes back", "it is gone too"])
@pytest.mark.parametrize("breaks", [False, True], ids=["the Apply fails", "the Apply breaks off"])
def test_a_box_whose_old_wifi_is_gone_goes_back_into_the_network_it_joined(pc, monkeypatch, stored, again, breaks):
    """LHPC is not open there, but without an access point the box would be on nothing: the try for HomeWiFi has ended it."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.ups = "no", ["ok", "fails", "ok" if again else "fails"]
    if stored:
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), allow_console=True, apply=True).ok
    monkeypatch.setattr(svc, "webserver_apply", _breaks_off if breaks else lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    says = "the box stays on that network" if again else ap_switch.KNOWN
    assert not out["ok"] and out["error"].endswith(f"; HomeWiFi could not be joined again — {says}")
    assert nm.profiles.get(nm.on, {}).get("connection.id") == ("Club" if again else None)
    assert ("Club" in {p["connection.id"] for p in nm.profiles.values()}) is (again or stored)


@pytest.mark.parametrize("gone", [True, False], ids=["HomeWiFi is gone", "HomeWiFi is back"])
def test_a_join_goes_back_in_the_same_way_when_one_answer_is_missing(pc, monkeypatch, gone):
    """LHPC is not open in the new network; NetworkManager does not answer the first question after the try for HomeWiFi."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.ups = "no", ["ok", "fails"] if gone else []
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=True, apply=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    real, join_again, missing = nm._answer, ap_network.join_again, []
    monkeypatch.setattr(ap_network, "join_again", lambda *a: (join_again(*a), missing.append(1))[0])
    monkeypatch.setattr(nm, "_answer", lambda args: (8, "") if args[-1] == "--active" and missing and missing.pop() else real(args))
    out = _helper(svc)
    assert not out["ok"] and out["error"].endswith("the box stays on that network" if gone else "; the box is back on HomeWiFi")
    assert nm.profiles[nm.on]["connection.id"] == ("Club" if gone else "HomeWiFi")
    assert ("Club" in {p["connection.id"] for p in nm.profiles.values()}) is gone


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
def test_a_box_whose_old_wifi_is_gone_stays_in_a_network_with_ipv6_alone(pc, stored):
    """LHPC reads IPv4 only, so the join fails; but over IPv6 SSH reaches the box, and on nothing it does not."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.ups = "no", ["no address", "fails", "no address"]
    if stored:
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), apply=True).ok
    out = _helper(svc)
    assert not out["ok"] and all(part in out["error"] for part in ("no IPv4 address", "HomeWiFi could not be joined again", "stays on that network"))
    assert nm.profiles[nm.on]["connection.id"] == "Club"


NO_SECRETS = ("Warning: password for '802-11-wireless-security.psk' not given in 'passwd-file' and nmcli cannot ask without '--ask' option.\n"
              "Error: Connection activation failed: Secrets were required, but not provided")


@pytest.mark.parametrize("stored", [False, True], ids=["new", "stored"])
@pytest.mark.parametrize("rc, err, on, state, says", [
    (124, "", "Club", "50 (connecting (configuring))", "wrong or missing password"),
    (124, "", "Club", "60 (connecting (need authentication))", "wrong or missing password"),
    (124, "", "", "30 (disconnected)", "45 seconds"),
    (124, "", "Club", "120 (connection failed)", "45 seconds"),
    (124, "", "Club", "40 (connecting (prepare))", "45 seconds"),
    (124, "", "HomeWiFi", "100 (connected)", "45 seconds"),
    (124, "", "HomeWiFi", "50 (connecting (configuring))", "45 seconds"),
    (124, "", "HomeWiFi", "70 (connecting (getting IP configuration))", "45 seconds"),
    (4, NO_SECRETS, "", "30 (disconnected)", "wrong or missing password"),
    (124, "", "Club", "70 (connecting (getting IP configuration))", "not finished in time"),
    (124, "", "Club", "90 (connecting (starting secondary connections))", "not finished in time"),
    (124, "", "Club", None, "45 seconds"),
    (4, "", "", "30 (disconnected)", "gave no reason"),
    (124, "Warning: something", "Club", "50 (connecting (configuring))", "wrong or missing password"),
    (4, "Error: Connection activation failed: The Wi-Fi network could not be found", "", "30 (disconnected)", "could not be found")],
    ids=["tried on and on", "asked again", "it has given up", "it gives up now", "it has just begun", "it is on another one",
         "it tries another one", "another one gets its address", "stored, wrong", "no address", "its VPN hangs", "it does not tell", "no words",
         "words, but cut off", "its own words"])
def test_a_join_that_does_not_come_says_why(pc, stored, rc, err, on, state, says):
    svc, nm, _ = pc
    club, run, tried = CLUB if stored else HOTSPOT, nm.run, []
    nm.profiles |= {CLUB: {"connection.id": "Club", AUTO: "no"}} if stored else {}
    _fresh(svc)
    assert (svc.network_connect(uuid=CLUB, apply=True) if stored else svc.network_connect(ssid="Club", psk=PSK, apply=True)).ok

    def up(argv, timeout=None, **kw):
        if argv[1:4] != ["connection", "up", club] or tried:
            return run(argv, timeout, **kw)
        tried.append(argv)
        nm.on, nm.state, nm.mute = {"Club": club, "HomeWiFi": HOME, "": ""}[on], state, set() if state else {"devices"}
        return CommandResult(returncode=rc, stdout="", stderr=err)
    svc._system.runner.run = up
    out = _helper(svc)
    assert not out["ok"] and says in out["error"] and "nmcli" not in out["error"]


ASKS, VPN = "70 (connecting (getting IP configuration))", "90 (connecting (starting secondary connections))"
CHECKS, PASSWORD = "80 (connecting (checking IP connectivity))", "60 (connecting (need authentication))"


@pytest.mark.parametrize("state, ready, gives_up, joined", [
    ("100 (connected)", 0, None, "new, stored"), (CHECKS, 1, None, "new, stored"), (CHECKS, None, 4, ""),
    (VPN, 1, None, "new, stored"), (VPN, None, 4, ""), (VPN, None, None, ""), (ASKS, 1, None, "new, stored"),
    (ASKS, 29, None, "new, stored"), (ASKS, 31, None, ""), (ASKS, None, 4, ""), (ASKS, None, None, ""),
    ("50 (connecting (configuring))", 2, None, "stored"), (PASSWORD, 2, None, "stored")],
    ids=["it is in", "checked for 1 s", "its checks fail", "VPN after 1 s", "its VPN fails", "its VPN hangs",
         "address after 1 s", "address after 29 s", "address after 31 s", "NetworkManager gives up", "never an address", "not let in yet", "asked for the password"])
@pytest.mark.parametrize("stored", ["new", "stored"])
@pytest.mark.parametrize("home", [True, False], ids=["from HomeWiFi", "from nothing"])
def test_a_join_that_is_cut_off_counts_once_the_box_is_connected(pc, monkeypatch, home, stored, state, ready, gives_up, joined):
    """Counted from the end of nmcli's 45 seconds. A new network that has not let the box in is not waited for: that can be a wrong password."""
    svc, nm, _ = pc
    clock, run, cut, joined, stored = ap_network.time, nm.run, [], stored in joined, stored == "stored"
    club = CLUB if stored else HOTSPOT
    nm.profiles[HOME][AUTO], nm.on = "no", HOME if home else ""
    nm.profiles |= {CLUB: {"connection.id": "Club", AUTO: "no"}} if stored else {}
    nginx_fixture.console_open(svc, "10.9.0.0/24")
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), allow_console=True, apply=True).ok

    def late(argv, timeout=None, **kw):
        if argv[1:4] == ["connection", "up", club]:
            cut.append(clock.monotonic())
            nm.on, nm.address, nm.state = club, state[:2] in ("80", "90"), state
            return CommandResult(returncode=124, stdout="", stderr="", timed_out=True)
        since = clock.monotonic() - cut[0] if cut and nm.on == club else -1
        if ready is not None and since >= ready:
            nm.address, nm.state = True, "100 (connected)"
        elif gives_up is not None and since >= gives_up:
            nm.on, nm.state = "", "30 (disconnected)"
        return run(argv, timeout, **kw)
    svc._system.runner.run = late
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(True, "applied"))
    out = _helper(svc)
    assert out["ok"] is joined and len(cut) == 1 and (club in nm.profiles) is (joined or stored)
    assert nm.on == (club if joined else HOME if home else club if stored and not gives_up else "")
    net = "192.168.9.0/24" if stored else "192.168.1.0/24"
    assert (out["console"] == "applied") is joined and (net in svc.config().webserver.allowed_cidrs) is joined


def test_a_join_counts_with_its_address_when_networkmanager_does_not_tell_the_state(pc, monkeypatch):
    svc, nm, _ = pc
    real = nm._answer
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok
    monkeypatch.setattr(nm, "_answer", lambda args: (4, "") if args[-2:] == ["device", "show"] and nm.on == HOTSPOT else real(args))
    assert _helper(svc)["ok"] and nm.on == HOTSPOT


@pytest.mark.parametrize("state, then, joined", [(VPN, "100 (connected)", True), (VPN, "30 (disconnected)", False), (VPN, VPN, False),
                                                 (ASKS, "30 (disconnected)", False), ("110 (deactivating)", "30 (disconnected)", False)],
                         ids=["it gets through", "its VPN fails", "its VPN hangs", "its IPv6 fails", "it is on its way out"])
def test_the_address_of_a_second_try_counts_only_once_that_one_is_connected(pc, monkeypatch, state, then, joined):
    """Club is connected with IPv6 alone, then NetworkManager joins it anew: there it has its IPv4 address, but is not connected yet."""
    svc, nm, _ = pc
    clock, run, cut = ap_network.time, nm.run, []
    nm.profiles[HOME][AUTO], nm.on, nm.profiles[CLUB] = "no", HOME, {"connection.id": "Club", AUTO: "no"}
    nginx_fixture.console_open(svc, "10.9.0.0/24")
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, allow_console=True, apply=True).ok

    def late(argv, timeout=None, **kw):
        if argv[1:4] == ["connection", "up", CLUB]:
            cut.append(clock.monotonic())
            nm.on, nm.address, nm.state = CLUB, False, ASKS
            return CommandResult(returncode=124, stdout="", stderr="", timed_out=True)
        if cut and nm.on == CLUB:
            since = clock.monotonic() - cut[0]
            nm.address, nm.state = since >= 6, ASKS if since < 2 else "100 (connected)" if since < 6 else state if since < 10 else then
            nm.on = "" if nm.state[:2] == "30" else CLUB
        return run(argv, timeout, **kw)
    svc._system.runner.run = late
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(True, "applied"))
    out = _helper(svc)
    assert out["ok"] is joined and len(cut) == 1 and nm.on == (CLUB if joined else HOME) and (joined or "not finished" in out["error"])
    assert (out["console"] == "applied") is joined and ("192.168.9.0/24" in svc.config().webserver.allowed_cidrs) is joined


@pytest.mark.parametrize("what", ["join", "start"])
def test_the_file_with_the_password_is_gone_right_after_the_try(pc, what):
    svc, nm, _ = pc
    assert (_on(svc) if what == "start" else svc.network_connect(ssid="Club", psk=PSK, apply=True)).ok
    run, files, later = nm.run, [], []

    def look(argv, timeout=None, **kw):
        later.extend(os.path.exists(f) for f in files)
        files.extend(argv[-1:] if "passwd-file" in argv else [])
        return run(argv, timeout, **kw)
    svc._system.runner.run = look
    assert _helper(svc)["ok"] and len(files) == 1 and later and not any(later)


@pytest.mark.parametrize("code, says", [(124, "45 seconds"), (4, "gave no reason")], ids=["cut off", "no words"])
def test_a_start_that_fails_without_a_word_says_what_is_known(pc, monkeypatch, code, says):
    svc, nm, _ = pc
    assert _on(svc).ok
    monkeypatch.setattr(nm, "_res", lambda rc, out: CommandResult(returncode=rc and code, stdout=out, stderr=""))
    nm.ups = ["fails"]
    out = _helper(svc)
    assert not out["ok"] and says in out["error"]


@pytest.mark.parametrize("before", ["IPv6 alone", "an IPv4 address, too"])
@pytest.mark.parametrize("what", ["join, stored", "join, new", "start"])
def test_the_old_wifi_with_ipv6_alone_is_a_way_back(pc, monkeypatch, what, before):
    """HomeWiFi gives no IPv4 address any more, or never did: the box is back on it, and what has just failed is not tried again."""
    svc, nm, _ = pc
    router, stored = nm._address, what == "join, stored"
    nm.profiles[HOME][AUTO], nm.ups = "no", ["ok" if what == "start" else "fails"]
    nm.profiles |= {CLUB: {"connection.id": "Club", AUTO: "no"}} if stored else {}
    monkeypatch.setattr(nm, "_address", lambda uuid: "" if uuid == HOME and (before == "IPv6 alone" or nm.did("up")) else router(uuid))
    nginx_fixture.console_open(svc, "10.9.0.0/24")
    _fresh(svc)
    assert (_on(svc, allow_console=True) if what == "start" else svc.network_connect(uuid=CLUB, apply=True) if stored else
            svc.network_connect(ssid="Club", psk=PSK, apply=True)).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    assert not out["ok"] and nm.on == HOME and [c[2] for c in nm.did("up")] == [CLUB if stored else HOTSPOT, HOME]
    assert "back on HomeWiFi" in out["error"] and "without an IPv4" in out["error"]


@pytest.mark.parametrize("before", ["an IPv4 address", "IPv6 alone"])
def test_the_old_wifi_that_is_still_joining_is_not_called_back(pc, monkeypatch, before):
    """What it had before does not matter: it is given up after the wait, and the network of the join is tried once more."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.ups, real = "no", ["fails"], nm._answer
    nm.address = before == "an IPv4 address"
    _fresh(svc)
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok

    def answer(args):
        if args[:3] == ["connection", "up", HOME]:
            nm.on, nm.address, nm.state = HOME, False, "70 (connecting)"
            return 0, ""
        return real(args)
    monkeypatch.setattr(nm, "_answer", answer)
    out = _helper(svc)
    assert not out["ok"] and "could not be joined again" in out["error"]
    assert nm.on == HOTSPOT and [c[2] for c in nm.did("up")] == [HOTSPOT, HOME, HOTSPOT]


@pytest.mark.parametrize("fails", [False, True], ids=["it gets through", "NetworkManager ends it"])
@pytest.mark.parametrize("state", [ASKS, CHECKS, VPN, ""], ids=["asks for IPv6", "checked", "waits for its VPN", "ends right after its address is read"])
@pytest.mark.parametrize("what", ["join, new", "join, stored", "start", "by itself"])
def test_the_old_wifi_is_back_only_when_networkmanager_is_done_with_it(pc, monkeypatch, what, state, fails):
    """It has its IPv4 address again, but NetworkManager can still end it: the box must not end on nothing. LHPC calls it back, or
    NetworkManager itself has it on the card right after the failed join."""
    svc, nm, _ = pc
    clock, run, back, stored = ap_network.time, nm.run, [], what == "join, stored"
    nm.profiles[HOME][AUTO], nm.on, nm.ups = "no", HOME, ["ok" if what == "start" else "fails"]
    nm.profiles |= {CLUB: {"connection.id": "Club", AUTO: "no"}} if stored else {}
    nginx_fixture.console_open(svc, "10.9.0.0/24")
    _fresh(svc)
    assert (_on(svc, allow_console=True) if what == "start" else
            svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), apply=True)).ok

    def late(argv, timeout=None, **kw):
        if argv[1:4] == ["connection", "up", HOTSPOT if what == "by itself" else HOME] and not back:
            tried = run(argv, timeout, **kw)
            back.append(clock.monotonic())
            nm.on, nm.address, nm.state = HOME, True, state or VPN
            return tried if what == "by itself" else CommandResult(returncode=124, stdout="", stderr="")
        if back and nm.on == HOME and (clock.monotonic() >= back[0] + 4 or (not state and argv[-2:] == ["device", "show"])):
            nm.on, nm.state = ("", "30 (disconnected)") if fails else (HOME, "100 (connected)")
        return run(argv, timeout, **kw)
    svc._system.runner.run = late
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    clock.sleep(5.0)                                # what comes after the helper's end counts, too
    svc._nm_active()
    assert not out["ok"] and len(back) == 1 and ("back on HomeWiFi" in out["error"]) is not fails
    assert nm.on == (HOME if not fails else CLUB if stored else HOTSPOT)


@pytest.mark.parametrize("on, state, ready, again", [(HOME, VPN, None, "fails"), (HOME, CHECKS, None, "fails"), (HOME, ASKS, None, "fails"),
                                                     (HOME, "", None, "fails"), (CLUB, VPN, 40, "ok"), (HOME, "110 (deactivating)", None, "ok")],
                         ids=["HomeWiFi, for good", "HomeWiFi, checked for good", "HomeWiFi, asks for IPv6 for good", "HomeWiFi, no answer",
                              "another one, for 40 s", "HomeWiFi, on its way out"])
def test_a_network_that_waits_long_for_its_vpn_is_not_left_for_the_one_that_failed(pc, on, state, ready, again):
    """After a failed join the old Wi-Fi, or one that NetworkManager chose, has its address, and nothing ends it. One that NetworkManager is
    just ending is left."""
    svc, nm, _ = pc
    clock, run, back = ap_network.time, nm.run, []
    nm.profiles[HOME][AUTO], nm.on, nm.ups = "no", HOME, ["fails", again]
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes" if on == CLUB else "no"}
    _fresh(svc)
    assert svc.network_connect(ssid="Cafe", psk=PSK, apply=True).ok

    def late(argv, timeout=None, **kw):
        if argv[1:4] == ["connection", "up", HOME]:
            back.append(clock.monotonic())
            nm.on, nm.address, nm.state = on, True, state
            return CommandResult(returncode=124, stdout="", stderr="")
        if ready and back and clock.monotonic() >= back[0] + ready:
            nm.state = "100 (connected)"
        return run(argv, timeout, **kw)
    svc._system.runner.run = late
    out = _helper(svc)
    left = state[:3] == "110"
    assert not out["ok"] and ("back on HomeWiFi" in out["error"]) is (on == HOME and not left)
    assert nm.on == (HOTSPOT if left else on) and len(back) == 1 and [c[2] for c in nm.did("up")] == [HOTSPOT] * (1 + left)


@pytest.mark.parametrize("fails", [False, True], ids=["it gets through", "NetworkManager ends it"])
@pytest.mark.parametrize("state", [CHECKS, VPN], ids=["checked", "waits for its VPN"])
def test_after_a_failed_start_the_words_wait_until_networkmanager_is_done_with_the_old_wifi(pc, state, fails):
    """NetworkManager is on its way back to HomeWiFi by itself when LHPC looks: it has its address, but its last checks still run."""
    svc, nm, _ = pc
    clock, run, back = ap_network.time, nm.run, []
    nm.on, nm.ups = HOME, ["fails"]
    _fresh(svc)
    assert _on(svc).ok

    def late(argv, timeout=None, **kw):
        if argv[1:4] == ["connection", "up", HOTSPOT] and not back:
            tried = run(argv, timeout, **kw)
            back.append(clock.monotonic())
            nm.on, nm.address, nm.state = HOME, True, state
            return tried
        if back and nm.on == HOME and clock.monotonic() >= back[0] + 1:
            nm.on, nm.state = ("", "30 (disconnected)") if fails else (HOME, "100 (connected)")
        return run(argv, timeout, **kw)
    svc._system.runner.run = late
    out = _helper(svc)
    assert not out["ok"] and len(back) == 1 and ("back on HomeWiFi" in out["error"]) is not fails, out["error"]


@pytest.mark.parametrize("how", ["no address", "hangs"], ids=["IPv6 alone", "still joining"])
def test_a_network_without_an_address_that_the_box_never_left_is_not_joined_again(pc, monkeypatch, how):
    """HomeWiFi's profile is gone: the try for it does not touch the card."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.ups, real = "no", [how], nm._answer
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, apply=True).ok
    nm.address = False
    monkeypatch.setattr(nm, "_answer", lambda args: (10, "") if args[:3] == ["connection", "up", HOME] else real(args))
    out = _helper(svc)
    assert not out["ok"] and nm.on == CLUB and [c[2] for c in nm.did("up")] == [CLUB, HOME]


@pytest.mark.parametrize("again", [True, False], ids=["it comes back", "it is gone"])
@pytest.mark.parametrize("own", [False, True], ids=["no access point", "its access point is off"])
def test_a_failed_second_join_that_ended_the_network_tries_it_once_more(pc, own, again):
    """HomeWiFi has no Auto-join and NetworkManager ends it for the join: without another try the box would be on nothing."""
    svc, nm, _ = pc
    if own:
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO] = "no"
    nm.profiles[HOME][AUTO], nm.on = "no", HOME
    _fresh(svc)
    assert svc.network_connect(uuid=HOME, apply=True).ok
    nm.ups = ["fails", "ok" if again else "fails"]
    out = _helper(svc)
    assert not out["ok"] and out["error"].startswith("activation failed") and len(nm.did("up")) == 2 and HOME in nm.profiles
    assert nm.on == (HOME if again else "") and out["error"].endswith(ap_switch.KNOWN) is not again


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
def test_a_failed_join_from_nothing_is_not_tried_again(pc, stored):
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.on, nm.ups = "no", "", ["fails"]
    if stored:
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), apply=True).ok
    out = _helper(svc)
    assert not out["ok"] and out["error"].endswith(f" — {ap_switch.KNOWN}") and len(nm.did("up")) == 1 and nm.on == ""


@pytest.mark.parametrize("late", ["at once", "a moment later", "a moment later, two answers are missing"])
@pytest.mark.parametrize("waits", [True, False], ids=["the access point waits", "no access point"])
def test_a_network_that_starts_by_itself_does_not_come_back_before_the_access_point(pc, monkeypatch, waits, late):
    """LHPC is not open in Club, and HomeWiFi is gone: NetworkManager chooses then, seconds `late` or in the same instant, and Club has
    Auto-join. Without an access point the box stays there: ended by hand, Club would not start again before a restart."""
    svc, nm, _ = pc
    if waits:
        _made(svc, nm)
        nm.on = HOME
    nm.profiles[HOME][AUTO], nm.profiles[CLUB] = "no", {"connection.id": "Club", AUTO: "yes"}
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, allow_console=True, apply=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    real, ended, clock = nm._answer, [], ap_fallback.time

    def answer(args):
        if args[:3] == ["connection", "up", HOME]:
            nm.on = "" if late != "at once" else nm._by_itself(CARD)
            ended.append(clock.monotonic())
            return 4, ""
        if ended and not nm.on and clock.monotonic() >= ended[0] + 5:            # only waiting brings it
            nm.on = nm._by_itself(CARD)
        if ended and len(ended) < 3 and "missing" in late and args[-1] == "--active":
            ended.append(0)
            return 8, ""
        return real(args)
    monkeypatch.setattr(nm, "_answer", answer)
    out = _helper(svc)
    nm.on = nm.on or nm._by_itself(CARD)                    # what comes after the helper has ended
    assert not out["ok"] and "HomeWiFi could not be joined again" in out["error"] and nm.on == (HOTSPOT if waits else CLUB)


@pytest.mark.parametrize("case, waits, on, says", [
    ("silent", True, "the access point", ap_switch.BACK), ("silent", False, "Club", "the box stays on that network"),
    ("another network comes", False, "Other", ap_switch.KNOWN)])
def test_a_way_back_that_does_not_work_is_not_called_one(pc, monkeypatch, case, waits, on, says):
    """NetworkManager does not say what is on by then: the network is ended all the same for an access point that waits. Or
    another network is on the card instead of HomeWiFi."""
    svc, nm, _ = pc
    other = "44444444-4444-4444-8444-444444444444"
    if waits:
        _made(svc, nm)
        nm.on = HOME
    nm.profiles[HOME][AUTO], nm.profiles[CLUB] = "no", {"connection.id": "Club", AUTO: "no"}
    nm.profiles[other] = {"connection.id": "Other", AUTO: "no", "ipv4.addresses": "192.168.7.5/24"}
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(uuid=CLUB, allow_console=True, apply=True).ok
    real = nm._answer

    def answer(args):
        if args[:3] != ["connection", "up", HOME]:
            return real(args)
        if case == "silent":
            nm.mute.add("active")
            return 4, ""
        nm.on, nm.address = other, True
        return 0, ""
    monkeypatch.setattr(nm, "_answer", answer)
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    assert not out["ok"] and out["error"].endswith(f"; HomeWiFi could not be joined again — {says}")
    assert nm.on == {"the access point": HOTSPOT, "Club": CLUB, "Other": other}[on] and [c[2] for c in nm.did("up")] == [CLUB, HOME]


OTHER = "44444444-4444-4444-8444-444444444444"


@pytest.mark.parametrize("then, after", [("it gets one", 5), ("it gets one", 29), ("it is connected with IPv6 alone", 5), ("it is gone", 5),
                                         ("it stays without one", 0)])
@pytest.mark.parametrize("listed", [HOME, OTHER], ids=["HomeWiFi", "another stored one"])
@pytest.mark.parametrize("what, worked", [("start, new", HOTSPOT), ("start, stored", HOTSPOT), ("join, new", HOTSPOT), ("join, stored", CLUB)],
                         ids=["start, new", "start, stored", "join, new", "join, stored"])
def test_a_network_without_an_address_does_not_count_as_the_way_back(pc, monkeypatch, what, worked, listed, then, after):
    """LHPC is not open where the box is, and what NetworkManager lists after the try for HomeWiFi is still being joined.
    `then`: what comes of that `after` seconds; it is waited for up to 30 seconds. With IPv6 alone only the old one counts: LHPC opens to
    IPv4, and the network that worked has that."""
    svc, nm, _ = pc
    clock, tries, ends, run = ap_network.time, [], [], nm.run
    if what == "start, stored":
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO] = "no"
    nm.profiles[HOME][AUTO], nm.on = "no", HOME
    nm.profiles |= {CLUB: {"connection.id": "Club", AUTO: "no"}} if what == "join, stored" else {}
    nginx_fixture.console_open(svc, "10.9.0.0/24")
    _fresh(svc)
    assert (svc.network_connect(uuid=CLUB, allow_console=True, apply=True) if what == "join, stored" else
            svc.network_connect(ssid="Club", psk=PSK, allow_console=True, apply=True) if what == "join, new" else
            _on(svc, allow_console=True) if what == "start, new" else svc.network_ap_now(apply=True, allow_console=True)).ok
    nm.profiles[OTHER] = {"connection.id": "Other", AUTO: "no", "ipv4.addresses": "192.168.7.5/24"}

    def later(argv, timeout=None, **kw):
        if argv[1:4] == ["connection", "up", HOME]:
            nm.on, nm.address, nm.state = listed, False, "70 (connecting)"
            tries.append(clock.monotonic())
            return nm._res(4, "")
        if tries and argv[1:3] == ["connection", "up"]:
            ends.append(clock.monotonic() - tries[0])
        elif tries and nm.on == listed and then != "it stays without one" and clock.monotonic() >= tries[0] + after:
            nm.on, nm.address = "" if then == "it is gone" else listed, then == "it gets one"
            nm.state = "100 (connected)" if then == "it is connected with IPv6 alone" else nm.state
        return run(argv, timeout, **kw)
    svc._system.runner.run = later
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    assert not out["ok"] and len(tries) == 1 and ("back on HomeWiFi" in out["error"]) is (nm.on == HOME)
    if then == "it gets one" or (then == "it is connected with IPv6 alone" and listed == HOME):
        assert (nm.on, nm.address) == (listed, then == "it gets one") and not ends
    else:
        assert (nm.on, nm.address) == (worked, True) and len(ends) == 1 and ends[0] == pytest.approx(6 if then == "it is gone" else 30)


def test_a_failed_second_join_does_not_end_the_network_while_networkmanager_is_silent(pc, monkeypatch):
    """The box can be on it again, as before the join: an access point that waits does not count then."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME
    _fresh(svc)
    assert svc.network_connect(uuid=HOME, apply=True).ok
    real = nm._answer
    monkeypatch.setattr(nm, "_answer", lambda args: (nm.mute.add("active"), (4, ""))[1] if args[:2] == ["connection", "up"] else real(args))
    out = _helper(svc)
    assert not out["ok"] and out["error"].startswith("activation failed") and nm.on == HOME and nm.did("down") == []


def test_a_second_join_of_the_network_the_box_is_on_keeps_it_there_when_lhpc_cannot_be_opened(pc, monkeypatch):
    """It was there before, so nothing is lost; the access point that waits would cut it off."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.on = "no", HOME
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(uuid=HOME, allow_console=True, apply=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    out = _helper(svc)
    assert out["ok"] and nm.on == HOME and "nginx said no" in out["console_detail"] and nm.did("down") == []


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
def test_nothing_is_joined_while_networkmanager_does_not_say_what_the_join_would_end(pc, stored):
    """Else LHPC could not join HomeWiFi again, which has no Auto-join."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO] = "no"
    if stored:
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    assert svc.network_connect(**({"uuid": CLUB} if stored else {"ssid": "Club", "psk": PSK}), apply=True).ok
    nm.mute.add("active")
    out = _helper(svc)
    assert not out["ok"] and out["error"].startswith("Cannot join this network: NetworkManager did not say which Wi-Fi is on now")
    assert nm.on == HOME and nm.did("up") == [] and (CLUB in nm.profiles, len(nm.profiles)) == (stored, 1 + stored)
    assert not list(svc._paths.under("state").glob("network-psk-*")), "the password does not stay on the disk"


@pytest.mark.parametrize("made", [True, False], ids=["first start", "start again"])
@pytest.mark.parametrize("came_from, opens, before, stays", [
    ("HomeWiFi", "yes", "192.168.1.0/24", True), ("HomeWiFi", "fails", "192.168.1.0/24", False), ("HomeWiFi", "waits", "192.168.1.0/24", False),
    ("HomeWiFi", "breaks off", "192.168.1.0/24", False), ("nothing", "breaks off", "192.168.1.0/24", True),
    ("HomeWiFi", "the Apply breaks off", "192.168.1.0/24", False), ("nothing", "the Apply breaks off", "192.168.1.0/24", True),
    ("HomeWiFi", "fails", "10.42.0.0/24", True), ("nothing", "fails", "192.168.1.0/24", True)])
def test_a_ticked_start_of_the_access_point_counts_only_when_lhpc_is_open_to_it(pc, monkeypatch, made, came_from, opens, before, stays):
    svc, nm, _ = pc
    if not made:
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO] = "no"
    nm.profiles[HOME][AUTO], nm.on = "no", HOME if came_from == "HomeWiFi" else ""
    nginx_fixture.console_open(svc, before)
    _fresh(svc)
    assert (_on(svc, allow_console=True) if made else svc.network_ap_now(apply=True, allow_console=True)).ok
    seen = []
    monkeypatch.setattr(svc, "webserver_apply", lambda: seen.append(nm.profiles[HOTSPOT][AUTO]) or ActionResult(
        opens in ("yes", "breaks off"), "nginx said no", next_commands=["sudo bash firewall-apply.sh"] if opens == "waits" else []))
    if opens == "the Apply breaks off":
        monkeypatch.setattr(svc, "webserver_apply", lambda: seen.append(nm.profiles[HOTSPOT][AUTO]) or _breaks_off())
    if opens == "breaks off":
        monkeypatch.setattr(open_network, "came_of", _breaks_off)
    out = _helper(svc)
    assert seen == ["no"], "a power cut before LHPC is open to it: the box is on its Wi-Fi again"
    assert (out["ok"], nm.on) == ((True, HOTSPOT) if stays else (False, HOME))
    assert nm.profiles.get(HOTSPOT, {}).get(AUTO) == ("yes" if stays else None if made else "no")
    assert stays or ("Not all could be opened to the access point: " in out["error"] and "nginx said no" in out["error"] and out["error"].endswith("; the box is back on HomeWiFi"))


@pytest.mark.parametrize("made", [True, False], ids=["first start", "start again"])
@pytest.mark.parametrize("then, on", [("nothing", HOTSPOT), ("nothing, and it does not start again", ""), ("the access point", HOTSPOT),
                                      ("the access point, and it does not start again", HOTSPOT),
                                      ("the access point, without its address by now", HOTSPOT),
                                      ("nothing, and one answer is missing", HOTSPOT), ("Club", CLUB)])
def test_an_access_point_that_lhpc_is_not_open_to_stays_when_the_old_wifi_is_gone(pc, monkeypatch, made, then, on):
    """`then`: what is on the card after the try for HomeWiFi. Without another start the box would be on nothing."""
    svc, nm, _ = pc
    if not made:
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO] = "no"
    nm.profiles[HOME][AUTO], nm.on = "no", HOME
    nginx_fixture.console_open(svc, "192.168.1.0/24")
    _fresh(svc)
    assert (_on(svc, allow_console=True) if made else svc.network_ap_now(apply=True, allow_console=True)).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    nm.ups = ["ok", "fails"] if "not start" in then else []
    real, tried = nm._answer, []

    def answer(args):
        if args[:3] == ["connection", "up", HOME]:
            nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes"}
            nm.on = {"the access point": HOTSPOT, "Club": CLUB}.get(then.split(",")[0], "")
            nm.address = "without" not in then                          # listed for a moment longer; another start gives it one
            tried.append(HOME)
            return 4, ""
        if tried == [HOME] and "missing" in then and args[-1] == "--active":
            tried.append("")
            return 8, ""
        return real(args)
    monkeypatch.setattr(nm, "_answer", answer)
    if "not start" in then:
        monkeypatch.setattr(nm, "_by_itself", lambda *_a, **_kw: "")
    out = _helper(svc)
    assert not out["ok"] and "nginx said no" in out["error"] and out["error"].count("; HomeWiFi could not be joined again") == tried.count(HOME) == 1
    assert (nm.on, nm.profiles.get(HOTSPOT, {}).get(AUTO)) == (on, "yes" if on == HOTSPOT else None if made else "no")
    assert out["error"].endswith(" — the access point stays on") is (on == HOTSPOT) and nm.address


def _hesitates(svc):
    """From now on NetworkManager and `ip` leave out their first answer to every question, and answer the same one when it is asked again."""
    run, open_question = svc._system.runner.run, [None]

    def answers(argv, timeout=None, **kw):
        if argv[0] not in ("nmcli", "ip") or not argv[1].startswith("-"):
            return run(argv, timeout, **kw)
        open_question[0] = None if open_question[0] == argv else argv
        return CommandResult(returncode=8, stdout="", stderr="") if open_question[0] else run(argv, timeout, **kw)
    svc._system.runner.run = answers


@pytest.mark.parametrize("hesitates", [False, True], ids=["every answer", "each first answer is missing"])
@pytest.mark.parametrize("was, auto, on", [("", "yes", HOTSPOT), (HOME, "yes", HOTSPOT), (HOME, "no", CLUB)],
                         ids=["from nothing, the access point waits", "HomeWiFi is gone, the access point waits", "HomeWiFi is gone"])
def test_where_a_join_ends_that_lhpc_is_not_open_to_does_not_depend_on_one_missing_answer(pc, monkeypatch, was, auto, on, hesitates):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT][AUTO], nm.profiles[HOME][AUTO], nm.on = auto, "no", was
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=True, apply=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    nm.ups = ["ok", "fails"]
    if hesitates:
        _hesitates(svc)
    out = _helper(svc)
    assert not out["ok"] and "nginx said no" in out["error"] and nm.on == on and (CLUB in nm.profiles) is (on == CLUB)
    assert ("could not be joined again" in out["error"]) is bool(was)


@pytest.mark.parametrize("ap", ["no access point", "it is off"])
def test_a_box_keeps_the_network_it_has_while_networkmanager_does_not_say_whether_an_access_point_waits(pc, monkeypatch, ap):
    """Not told, also when asked again: a card that is freed for an access point that does not come would leave the box on nothing."""
    svc, nm, _ = pc
    if ap == "it is off":
        _made(svc, nm)
        nm.profiles[HOTSPOT][AUTO] = "no"
    nm.profiles[HOME][AUTO], nm.on = "no", ""
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    _fresh(svc)
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=True, apply=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: nm.mute.add("profiles") or ActionResult(False, "nginx said no"))
    assert _helper(svc) and nm.profiles[nm.on]["connection.id"] == "Club"


def test_only_the_helper_asks_again_and_no_command_is_given_twice(pc):
    svc, nm, _ = pc
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok
    nm.ups, nm.mute = ["fails"], {"active"}
    nm.calls.clear()
    assert svc._nmcli(svc._NM_ACTIVE)[0] == 8 and len(nm.calls) == 1
    _helper(svc)
    assert nm.calls.count(list(svc._NM_ACTIVE)) == 3 and nm.did("up") == []          # it asks twice, and has not left anything yet
    assert svc._nmcli(svc._NM_ACTIVE)[0] == 8 and nm.calls.count(list(svc._NM_ACTIVE)) == 4


def test_a_command_that_fails_is_given_once(pc):
    svc, nm, _ = pc
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok
    nm.ups, nm.stuck = ["fails"], True                      # HomeWiFi has Auto-join: it comes back by itself
    assert not _helper(svc)["ok"] and [len(nm.did(verb)) for verb in ("up", "delete")] == [1, 1]


def test_only_the_helper_asks_ip_again(pc):
    svc, nm, _ = pc
    asked = []
    svc._system.runner.run = lambda argv, timeout=None, **kw: asked.append(timeout) or nm._res(1, "") if argv[0] == "ip" else nm.run(argv, timeout, **kw)
    assert svc._nm_active(timeout=2.0) == {"uuid": HOME, "name": "HomeWiFi", "device": CARD, "address": "", "address_read": False}
    svc._nm_asks = 2
    assert not svc._nm_active()["address_read"] and asked == [2.0, 5.0, 5.0]


def test_a_join_from_the_access_point_takes_the_address_of_the_new_network(pc, monkeypatch):
    """For a moment after the change NetworkManager still gives the access point's address, for the card and for the new network."""
    svc, nm, _ = pc
    _made(svc, nm)
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok
    real = nm._answer
    monkeypatch.setattr(nm, "_answer", lambda args: (0, "10.42.0.1/24\n") if "IP4.ADDRESS" in args else real(args))
    out = _helper(svc)
    assert out["ok"] and (out["address"], out["cidr"]) == ("192.168.9.5/24", "192.168.9.0/24")


def test_a_box_that_is_back_on_its_wifi_is_not_taken_off_it_when_one_answer_is_missing(pc, monkeypatch):
    """LHPC is not open to the access point and HomeWiFi is back; NetworkManager does not answer the very next question."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.on = "no", HOME
    nginx_fixture.console_open(svc, "192.168.1.0/24")
    _fresh(svc)
    assert _on(svc, allow_console=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    real, join_again, missing = nm._answer, ap_network.join_again, []
    monkeypatch.setattr(ap_network, "join_again", lambda *a: (join_again(*a), missing.append(1))[0])
    monkeypatch.setattr(nm, "_answer", lambda args: (8, "") if args[-1] == "--active" and missing and missing.pop() else real(args))
    out = _helper(svc)
    assert not out["ok"] and out["error"].endswith("; the box is back on HomeWiFi") and nm.on == HOME


def test_a_stack_page_that_is_open_to_the_access_point_is_not_taken_for_lhpc(pc, monkeypatch):
    """The console listens on the box alone, and the first start with the tick cannot open it."""
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO] = "no"
    config.save_stackweb_config(svc._paths, "meshcom", mode="lan", port=8444, allowed_cidrs=["192.168.1.0/24", "10.42.0.0/24"])
    nginx_fixture.runs_saved(svc)
    _fresh(svc)
    assert _on(svc, allow_console=True).ok
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    assert not _helper(svc)["ok"] and nm.on == HOME


@pytest.fixture
def managed(pc, monkeypatch):
    """`pc` with the managed firewall, whose rules are live."""
    svc, nm, _ = pc
    for name, answer in (("_fw_integration_state", "present"), ("_fw_ap_live", True), ("_fw_applied_candidate", {}),
                         ("firewall_auto_pass", None), ("_net_console_gate", (True, "", []))):
        monkeypatch.setattr(svc, name, lambda *_a, answer=answer, **_kw: answer)
    return svc, nm


@pytest.mark.parametrize("fault", ["the start", "LHPC"])
@pytest.mark.parametrize("before", ["none", "off", "on"])
def test_the_firewalls_rules_are_as_before_when_the_box_goes_back(managed, monkeypatch, before, fault):
    """With them on, the firewall lets every address reach the console's port."""
    svc, nm = managed
    _shared_with(svc, "192.168.1.0/24", page=["192.168.1.0/24"])
    if before != "none":
        _made(svc, nm)
    if before == "off":
        assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    nm.on, nm.ups = HOME, ["fails"] if fault == "the start" else []
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(False, "nginx said no"))
    assert (_on if before == "none" else _again)(svc, allow_console=True).ok
    assert not _helper(svc)["ok"] and nm.on == HOME and _rules(svc)[0] is (before == "on")


def test_an_access_point_that_runs_on_keeps_its_rules_when_its_restart_fails(managed, monkeypatch):
    """Its switch is off, and nothing was changed yet: its devices need them."""
    svc, nm = managed
    _made(svc, nm)
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    nm.on, nm.profiles[HOTSPOT][AUTO] = HOTSPOT, "no"
    monkeypatch.setattr(ap_network, "firewall_refusal", lambda svc: None)
    _fresh(svc)
    assert svc.network_ap_now(apply=True, allow_console=False).ok
    monkeypatch.setattr(ap_network, "_start", lambda svc, uuid, approved, outcome, *_a: outcome.update(error="not stored") or False)
    assert not _helper(svc)["ok"] and nm.on == HOTSPOT and _rules(svc)[0]


@pytest.mark.parametrize("ssid", ["lhpc-ap", "lhpc-hotspot", "Club"])
def test_a_joined_wifi_with_the_name_of_an_access_points_profile_is_not_taken_for_it(pc, ssid):
    svc, nm, _ = pc
    assert svc.network_connect(ssid=ssid, psk=PSK, apply=True).ok and _helper(svc)["ok"]
    view = _fresh(svc)
    assert view["ap"] == "" and view["mode"] == "client" and ssid in " ".join(c["name"] for c in view["stored"])
    assert nm.profiles[HOTSPOT]["802-11-wireless.ssid"] == ssid and svc.network_forget(HOTSPOT).ok


def test_a_view_leaves_a_stale_record_to_the_next_operation(pc):
    """Without the lock it could remove the record that has just replaced the stale one."""
    svc, _nm, _ = pc
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok
    marker = svc._net_pending_path()
    marker.write_text(json.dumps({**json.loads(marker.read_text()), "boot_id": "boot-0"}))
    assert _fresh(svc)["pending"] is False and marker.exists()
    assert svc.network_autojoin(HOME, True).ok and not marker.exists() and not list(marker.parent.glob("network-psk-*"))


def test_the_next_join_removes_a_password_file_that_a_power_cut_left(pc):
    svc, _nm, _ = pc
    old = svc._paths.under("state", "network-psk-0123")
    old.write_text("x")
    assert svc.network_connect(ssid="Club", psk=PSK, apply=True).ok
    assert not old.exists() and len(list(old.parent.glob("network-psk-*"))) == 1


def test_an_access_point_whose_card_networkmanager_does_not_tell_is_no_sure_way_back(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.silent = HOME, HOTSPOT
    view = _fresh(svc)
    assert not (view["read"] or view["ap_auto"] or view["ap_gone"])
    assert not svc.network_autojoin(HOME, False, ask=True).ok and nm.profiles[HOME][AUTO] == "yes"


@pytest.mark.parametrize("cut, net", [("before", "10.42.0"), ("before", "10.43.0"), ("during", "10.42.0"), ("during", "10.43.0"),
                                      ("going back", "10.43.0"), ("", "10.42.0"), ("", "10.43.0")])
def test_a_power_cut_during_a_start_on_the_other_card_leaves_the_access_points_switch_on(two, cut, net):
    """The disk keeps the old card and address until the start has ended: a stored address would take the move and "off" with
    it. `net`: the set subnet, the old one or a new one; "going back": to the old one, after a start on the new one failed."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where = CARD, {CARD: HOTSPOT if cut == "going back" else HOME, STICK: ""}
    config.set_network(svc._paths, ap_cidr=f"{net}.0/24")
    svc._invalidate_config()
    _fresh(svc)
    assert svc.network_ap_now(apply=True, allow_console=False, card=STICK).ok
    answer, nm.ups = nm._answer, ["fails"] if cut == "going back" else []

    def power_goes(args):
        if args[:2] == ["connection", "up"] and not nm.ups:
            raise KeyboardInterrupt
        return answer(args)
    if cut in ("during", "going back"):
        nm._answer = power_goes
        with pytest.raises(KeyboardInterrupt):
            _helper(svc)
    assert cut or _helper(svc)["ok"]
    nm.restart()
    ap = nm.profiles[HOTSPOT]
    assert (ap[AUTO], ap["connection.interface-name"], ap["ipv4.addresses"]) == (
        ("yes", CARD, "10.42.0.1/24") if cut else ("yes", STICK, f"{net}.1/24"))


def test_a_failed_start_on_the_other_card_leaves_the_disk_as_it_was(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT] |= {"connection.interface-name": CARD, AUTO: "no"}
    nm.where, nm.ups = {CARD: HOME, STICK: ""}, ["fails"]
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    svc._invalidate_config()
    _fresh(svc)
    assert svc.network_ap_now(apply=True, allow_console=False, card=STICK).ok and not _helper(svc)["ok"]
    nm.restart()
    ap = nm.profiles[HOTSPOT]
    assert (ap[AUTO], ap["connection.interface-name"], ap["ipv4.addresses"]) == ("no", CARD, "10.42.0.1/24")


@pytest.mark.parametrize("way", ["now", "stand by"])
@pytest.mark.parametrize("card", ["", CARD, STICK], ids=["no card", "another card", "the picked card"])
def test_nothing_of_a_start_reaches_the_disk_before_the_access_point_is_on(two, way, card):
    """The power goes at every command in turn, and one read of the profile fails: the disk has the old card, address and switch
    or, from the last command on, all of the new ones."""
    svc, nm, _ = two
    _made(svc, nm)
    old, new = {"connection.interface-name": card, "ipv4.addresses": "10.42.0.1/24", AUTO: "yes"}, {
        "connection.interface-name": STICK, "ipv4.addresses": "10.43.0.1/24", AUTO: "yes"}
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    svc._invalidate_config()
    answer, seen = nm._answer, []

    def on_the_disk(args):
        said = answer(args)
        disk = nm.profiles[HOTSPOT] | nm.kept.get(HOTSPOT, {})
        seen.append(({name: disk[name] for name in old}, way == "stand by" or nm.where[STICK] == HOTSPOT))
        return said
    nm.profiles[HOTSPOT] |= old
    nm.where, nm._answer = {CARD: HOME, STICK: ""}, on_the_disk
    _fresh(svc)
    assert (svc.network_ap_now if way == "now" else svc.network_ap_on)(apply=True, allow_console=False, card=STICK).ok
    if way == "now":
        assert _helper(svc)["ok"]
    assert seen[0][0] == old and seen[-1][0] == new and all(disk == old or disk == new and on for disk, on in seen)


def test_nothing_is_started_when_the_helper_cannot_read_the_profile(two):
    """`was` names no card: a card that could not be read looked the same, and the move counted for none."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where = "", {CARD: HOME, STICK: ""}
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    svc._invalidate_config()
    _fresh(svc)
    assert _again(svc, card=STICK).ok
    answer, silent = nm._answer, [True, True]
    nm._answer = lambda args: (8, "") if args[:2] == ["-g", "connection.interface-name,ipv4.method,ipv4.addresses"] and (
        silent and silent.pop()) else answer(args)
    ups = nm.did("up")
    out = _helper(svc)
    assert not out["ok"] and "could not be read" in out["error"] and nm.did("up") == ups
    for _ in ("in this boot", "after a restart"):
        ap = nm.profiles[HOTSPOT]
        assert (ap[AUTO], ap["connection.interface-name"], ap["ipv4.addresses"]) == ("yes", "", "10.42.0.1/24")
        nm.restart()


def test_a_way_back_that_is_cut_short_leaves_the_access_points_switch_on(two):
    """NetworkManager goes silent, or the power goes, right after the first command of the way back to the old card."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where, nm.ups = CARD, {CARD: HOME, STICK: ""}, ["fails"]
    _fresh(svc)
    assert svc.network_ap_now(apply=True, allow_console=False, card=STICK).ok
    answer, begun = nm._answer, []

    def cut_short(args):
        if begun:
            return 8, ""
        begun.extend(args[:2] == ["connection", "modify"] and CARD in args and [args] or [])
        return answer(args)
    nm._answer = cut_short
    assert not _helper(svc)["ok"] and begun
    nm.restart()
    assert (nm.profiles[HOTSPOT][AUTO], nm.profiles[HOTSPOT]["connection.interface-name"]) == ("yes", CARD)


def test_a_running_access_point_whose_restart_fails_is_not_started_a_third_time(pc):
    """The new subnet, then the way back to the old one: with one more start the helper could take longer than its record lives."""
    svc, nm, _ = pc
    _made(svc, nm)
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")
    svc._invalidate_config()
    nm.profiles[HOME][AUTO], nm.ups = "no", ["fails"] * 3
    _fresh(svc)
    assert svc.network_ap_now(apply=True, allow_console=False).ok
    assert "failed too" in _helper(svc)["error"] and len(nm.did("up")) == 2


@pytest.mark.parametrize("change, says", [("the cable is pulled", "only connection"), ("nothing", "")])
def test_a_yes_to_forget_counts_for_the_warnings_that_were_shown(pc, change, says):
    svc, nm, _ = pc
    nm.on, nm.cable = HOME, "192.168.7.2/24"
    _console(svc, "192.168.7.0/24")
    _fresh(svc)
    shown = ap_switch.warnings(svc.network_forget(HOME, ask=True).details)
    assert "the box uses this network now" in shown and "only connection" not in shown
    nm.cable = "" if says else nm.cable
    res = svc.network_forget(HOME, warned=shown)
    assert res.ok and bool(res.data.get("ask")) is bool(says) and (HOME in nm.profiles) is bool(says)
    if says:
        assert says in ap_switch.warnings(res.details)
        assert svc.network_forget(HOME, warned=ap_switch.warnings(res.details)).ok and HOME not in nm.profiles


@pytest.mark.parametrize("asks", ["forget", "reboot"])
def test_a_yes_does_not_count_when_the_way_back_that_was_named_is_gone(pc, asks):
    """On HomeWiFi without Auto-join; Club has it and is named as the way back, until its Auto-join goes off too."""
    svc, nm, _ = pc
    nm.on, nm.profiles[HOME][AUTO] = HOME, "no"
    nm.profiles[CLUB] = {**nm.profiles[HOME], "connection.id": "Club", AUTO: "yes"}
    _console(svc, "192.168.7.0/24")

    def question():
        _fresh(svc)
        return (svc.network_forget(HOME, ask=True) if asks == "forget" else svc.power_action("reboot")).details
    shown = ap_switch.warnings(question())
    assert "Club is in range" in shown and not ap_switch.warns_anew(question(), shown)
    nm.profiles[CLUB][AUTO] = "no"
    assert ap_switch.warns_anew(question(), shown)
    assert asks == "reboot" or (svc.network_forget(HOME, warned=shown).data.get("ask") and HOME in nm.profiles)


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
@pytest.mark.parametrize("change, switch, on, warns", [
    ({}, "yes", HOTSPOT, True), ({}, "no", HOTSPOT, True), ({AUTO: "no"}, "yes", HOTSPOT, False), ({}, "yes", HOME, False),
    ({"connection.permissions": "user:anna:"}, "yes", HOTSPOT, False)],
    ids=["Auto-join", "switched off while it runs", "no Auto-join", "joined already", "only with a login"])
def test_reboot_on_the_access_point_names_the_network_that_takes_its_place(pc, home, change, switch, on, warns):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.profiles[HOME] |= {AUTO: "yes", **change}
    nm.profiles[HOTSPOT][AUTO], nm.on = switch, on
    _fresh(svc)
    asked = svc.power_action("reboot")
    says = ("may join HomeWiFi instead of starting the access point", "console answers there only if its settings let")
    assert bool(_red(asked)) is warns and [part in _red(asked) for part in says] == [warns] * 2
    assert ("If none is in range, the access point does not start after the restart: its switch is off" in _red(asked)) is (
        switch == "no" and not home)                                # the box's own `lhpc-ap` is on again after a restart
    assert any("Wi-Fi AP" in line and ("re-join" in line) is not warns for line in asked.details)


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "lhpc-hotspot"])
def test_reboot_says_that_a_running_access_point_with_its_switch_off_does_not_come_back(pc, home):
    """No network joins by itself. The box's own `lhpc-ap` is on again after a restart, also after Off."""
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.profiles[HOTSPOT][AUTO], nm.on = "no", "no", HOTSPOT
    _fresh(svc)
    asked = svc.power_action("reboot")
    assert ("its switch is off" in _red(asked)) is not home and any("re-join" in line for line in asked.details) is home


def test_reboot_names_the_network_whose_namesake_waits_for_a_login(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[CLUB] = {"connection.id": "HomeWiFi", AUTO: "yes", "connection.permissions": "user:anna:"}
    _fresh(svc)
    assert "may join HomeWiFi instead of starting the access point" in _red(svc.power_action("reboot"))


def test_reboot_names_no_network_that_the_other_card_joins(two):
    """With a card for each, both run after the restart; a network bound to the access point's card takes its place."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.where = "yes", {CARD: HOTSPOT, STICK: ""}
    nm.profiles[HOTSPOT]["connection.interface-name"] = CARD
    for card, warns in (("", False), (STICK, False), (CARD, True)):
        nm.profiles[HOME]["connection.interface-name"] = card
        _fresh(svc)
        assert any("[warn]" in line and "HomeWiFi" in line for line in svc.power_action("reboot").details) is warns, card


def test_a_cable_pulled_while_the_reboot_question_stands_brings_its_warning(pc):
    """The yes comes within the seconds for which the panel keeps its view of the network."""
    svc, nm, _ = pc
    nm.on, nm.profiles[HOME][AUTO], nm.cable = HOME, "no", "192.168.7.2/24"
    _fresh(svc)
    shown = ap_switch.warnings(svc.power_action("reboot").details)
    nm.cable = ""
    assert not shown and ap_switch.warns_anew(svc.power_action("reboot").details, shown)


@pytest.mark.parametrize("stuck", [False, True])
def test_a_join_that_cannot_start_removes_the_network_it_stored(pc, monkeypatch, stuck):
    svc, nm, _ = pc
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda *a, **kw: setattr(nm, "stuck", stuck))
    res = svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True)
    assert not res.ok and ("could not be removed" in res.summary) is stuck
    assert (list(nm.profiles) == [HOME]) is not stuck and nm.on == HOME


def test_a_join_that_worked_says_when_it_will_not_come_back_by_itself(pc):
    svc, nm, _ = pc
    assert svc.network_connect(ssid="Club", psk=PSK, allow_console=False, apply=True).ok
    nm.stuck = True
    out = _helper(svc)
    assert out["ok"] and nm.on == HOTSPOT and "join this network again" in out["note"]


def test_a_stored_network_that_does_not_answer_is_kept(pc):
    svc, nm, _ = pc
    nm.ups = ["fails"]
    assert svc.network_connect(uuid=HOME, allow_console=False, apply=True).ok
    assert not _helper(svc)["ok"] and nm.profiles[HOME]["connection.autoconnect"] == "yes"


def test_forget_asks_for_the_network_in_use_and_not_for_one_beside_it(pc):
    svc, nm, _ = pc
    asked = svc.network_forget(HOME, ask=True)
    assert asked.data["ask"] and "only connection" in "\n".join(asked.details) and HOME in nm.profiles
    _made(svc, nm)
    assert svc.network_forget(HOTSPOT, ask=True).ok is False                # the access point has its own button
    assert svc.network_forget(HOME, ask=True).ok and list(nm.profiles) == [HOTSPOT]


@pytest.mark.parametrize("cable, lets_in, says", [
    ("192.168.7.2/24", ("192.168.1.0/24",), True), ("192.168.7.2/24", ("192.168.1.0/24", "192.168.7.0/24"), False),
    ("192.168.7.2/24", ("10.64.0.0/16",), False), ("", ("192.168.1.0/24",), False)],
    ids=["the cable is not let in", "the cable is let in", "the console was closed there too", "no other connection"])
def test_forget_says_when_the_console_is_out_of_reach_afterwards(pc, cable, lets_in, says):
    svc, nm, _ = pc
    nm.cable = cable
    _console_runs_for(svc, *lets_in)
    svc._net_view_invalidate()
    red = [line for line in svc.network_forget(HOME, ask=True).details if "[warn]" in line]
    assert any("the console does not let 192.168.7.0/24 in" in line and "Allowed CIDRs" in line for line in red) is says
    assert any("only connection" in line for line in red) is (not cable)


@pytest.mark.parametrize("console, page, says", [
    (["192.168.1.0/24"], ["192.168.1.7/32"], True), (["192.168.1.7/32"], ["192.168.1.0/24"], True),
    (["192.168.1.7/32"], ["192.168.1.7/32"], False)], ids=["the console", "a stack page", "only a device"])
def test_forget_says_that_the_allowed_cidrs_keep_the_networks_addresses(pc, console, page, says):
    """In the answer, and before it in the question: the network in use may be the way to this page."""
    svc, nm, _ = pc
    _shared_with(svc, *console, page=page)
    asked, done = svc.network_forget(HOME, ask=True), svc.network_forget(HOME)
    assert asked.data["ask"] and done.ok and HOME not in nm.profiles
    assert ["Allowed CIDRs" in text for text in ("\n".join(asked.details), done.summary)] == [says, says]
    assert svc.config().webserver.allowed_cidrs == tuple(console)


@pytest.mark.parametrize("may, ok", [("yes", True), ("", True), ("auth", False), ("no", False)])
def test_a_scan_that_networkmanager_refuses_is_not_called_a_success(pc, may, ok):
    """nmcli ends ok then, too, and prints the list of an earlier scan."""
    svc, nm, _ = pc
    nm.may_scan = may
    res = svc.network_scan()
    assert res.ok is ok and ("found 2 network(s)" in res.summary, "CHANGELOG" in res.summary) == (ok, not ok)
    assert "Club" in [r["ssid"] for r in svc.network_view()["scan"]], "the old list is of use, too"


def test_a_scan_on_a_pc_leaves_out_its_own_access_point(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    assert "limited while this box runs its own AP" in svc.network_scan().summary
    nm.may_scan = "auth"
    assert "How to fix" in svc.network_scan().summary, "the box may not scan, also when it is back on a network"
    nm.on, nm.may_scan = HOME, "yes"
    assert svc.network_scan().ok and [r["ssid"] for r in svc.network_view()["scan"]] == ["Club"]


def test_the_minute_watch_ends_a_joined_networks_console_step_on_a_box_without_an_access_point(pc, monkeypatch):
    svc, _, _ = pc
    assert svc._network_watch_tick() == (False, "no access point on this box")
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.7.0/24"])
    svc._net_outcome_path().write_text(json.dumps({"ok": True, "op": "connect", "cidr": "192.168.7.0/24", "console": "pending", "firewall_cmd": "sudo x"}))
    monkeypatch.setattr(svc, "_fw_nginx_decision", lambda: None)
    monkeypatch.setattr(svc, "webserver_apply", lambda automatic=False, wait=True: types.SimpleNamespace(ok=True, data={}, summary=""))
    assert svc._network_watch_tick()[0]
    assert json.loads(svc._net_outcome_path().read_text())["console"] == "applied"


# --- two Wi-Fi cards: the access point on one, a network on the other ---

@pytest.fixture
def two(pc):
    """The PC with a second Wi-Fi card, a USB stick without a network."""
    svc, nm, spawned = pc
    svc._system.fs.dirs["/sys/class/net"].append(STICK)
    svc._system.fs.files[f"/sys/class/net/{STICK}/phy80211"] = ""
    nm.where[STICK] = ""
    return svc, nm, spawned


def _home_box(nm):
    """A box with its own `lhpc-ap`, which is on, on the first card."""
    nm.profiles[HOTSPOT] = {"connection.id": "lhpc-ap", "connection.autoconnect": "yes", "802-11-wireless.ssid": "shack-pc",
                            "connection.interface-name": CARD, "ipv4.addresses": "10.42.0.1/24"}
    nm.profiles[HOME]["connection.autoconnect"] = "no"
    nm.where[CARD] = HOTSPOT


def _fresh(svc):
    svc._net_view_invalidate()
    return svc.network_view()


def test_the_access_point_takes_the_free_card_and_the_network_stays(two):
    svc, nm, _ = two
    assert [c["device"] for c in _fresh(svc)["join_cards"]] == [STICK, CARD]
    plan = svc.network_ap_now().data
    assert plan["cards"] == [{"device": STICK, "label": "free"}, {"device": CARD, "label": "connected to HomeWiFi"}]
    assert plan["cuts"] == {"card": CARD, "network": "HomeWiFi", "joins": True} and not _fresh(svc)["cuts"]
    assert _on(svc).ok and _helper(svc)["ok"]
    assert nm.where == {CARD: HOME, STICK: HOTSPOT}
    view = _fresh(svc)
    assert (view["mode"], view["active"]["name"], view["card"]) == ("ap", "lhpc-hotspot", STICK)
    assert [c["active"] for c in view["stored"]] == [True]
    _console(svc, "10.42.0.0/24")
    assert "does not let 192.168.1.0/24 in" in _loses_the_box(svc)
    _console(svc, "192.168.1.0/24")
    svc._net_view_invalidate()
    assert _loses_the_box(svc) == "", "the other card's network keeps the box reachable"
    assert "usual Wi-Fi" not in "\n".join(svc.network_ap_off().details)


def test_a_picked_card_moves_the_access_point_that_is_there(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.where = {CARD: HOME, STICK: ""}
    assert _again(svc, card=CARD).ok and _helper(svc)["ok"]
    assert nm.where[CARD] == HOTSPOT and nm.profiles[HOTSPOT]["connection.interface-name"] == CARD


@pytest.mark.parametrize("fault", ["firewall", "helper", "activation"])
def test_a_start_that_fails_puts_the_access_point_back_on_its_card(two, monkeypatch, fault):
    svc, nm, _ = two
    _made(svc, nm)
    nm.where = {CARD: HOME, STICK: ""}
    if fault == "firewall":
        monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    elif fault == "helper":
        monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda *a, **kw: None)
    else:
        nm.ups = ["fails"]
    res = _again(svc, card=CARD)
    assert res.ok is (fault == "activation")
    if res.ok:
        assert nm.profiles[HOTSPOT]["connection.interface-name"] == CARD and not _helper(svc)["ok"]
    assert nm.profiles[HOTSPOT]["connection.interface-name"] == STICK and nm.where == {CARD: HOME, STICK: HOTSPOT}      # on again, its card is free


def test_an_access_point_that_names_no_card_takes_the_picked_one(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where = "", {CARD: HOME, STICK: ""}
    assert _again(svc, card=STICK).ok and _helper(svc)["ok"] and nm.where == {CARD: HOME, STICK: HOTSPOT}


@pytest.mark.parametrize("fails", ["the start", "the hand-over", "the helper's check"])
@pytest.mark.parametrize("names", [CARD, "", STICK], ids=["another card", "no card", "the picked card"])
@pytest.mark.parametrize("on", ["yes", "no"])
def test_a_start_that_fails_leaves_the_access_points_card_and_switch_as_they_were(two, monkeypatch, on, names, fails):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT] |= {"connection.interface-name": names, AUTO: on}
    nm.where = {CARD: HOME, STICK: ""}
    if fails == "the hand-over":
        monkeypatch.setattr(svc, "_net_hand_over", lambda *_a, **_k: "the disk is full")
        assert not _again(svc, card=STICK).ok
    else:
        nm.ups = ["fails"]
        assert _again(svc, card=STICK).ok
        if fails == "the helper's check":
            monkeypatch.setattr(ap_network, "_refusal_now", lambda *_a: ActionResult(False, "the firewall is not finished"))
        assert not _helper(svc)["ok"] and bool(nm.did("up")) is (fails == "the start")
    assert (nm.profiles[HOTSPOT][AUTO], nm.profiles[HOTSPOT]["connection.interface-name"]) == (on, names)
    assert nm.kept == {}                                                   # on the disk too


def test_a_start_changes_nothing_while_the_access_points_profile_cannot_be_read(two):
    svc, nm, spawned = two
    _made(svc, nm)
    nm.where, before = {CARD: HOME, STICK: ""}, dict(nm.profiles[HOTSPOT])
    nm.mute = {"profile"}
    res = _again(svc, card=STICK)
    assert not res.ok and "its profile could not be read" in res.summary
    assert nm.profiles[HOTSPOT] == before and len(spawned) == 1


def test_an_access_point_whose_card_was_unplugged_takes_the_one_that_is_left(two):
    svc, nm, _ = two
    _made(svc, nm)
    svc._system.fs.dirs["/sys/class/net"].remove(STICK)
    del nm.where[STICK]
    assert _again(svc).ok and _helper(svc)["ok"]
    assert nm.where == {CARD: HOTSPOT}


def test_a_card_that_is_not_there_is_refused_for_both(two):
    svc, nm, spawned = two
    assert "no Wi-Fi card" in _on(svc, card="wlan9").summary
    for apply in (False, True):
        res = svc.network_connect(ssid="Club", card="wlan9", apply=apply)
        assert not res.ok and "wlan9" in res.summary
    assert not nm.did("add", "modify") and not spawned


@pytest.mark.parametrize("home", [False, True], ids=["PC", "own access point"])
def test_a_join_takes_the_card_without_the_access_point(two, home):
    svc, nm, _ = two
    if home:
        _home_box(nm)
    else:
        assert _on(svc, card=CARD).ok and _helper(svc)["ok"]
    assert [c["device"] for c in _fresh(svc)["join_cards"]] == [STICK, CARD]
    plan = svc.network_connect(uuid=HOME, allow_console=False)
    text = "\n".join(plan.details)
    assert (plan.data["own_ap"], plan.data["card"]) == (False, STICK) and "goes off" not in text and "goes DOWN" not in text
    assert "goes down" not in svc.network_connect(uuid=HOME, allow_console=False, apply=True).summary
    assert _helper(svc)["address"] == "192.168.1.40/24"
    assert nm.where == {CARD: HOTSPOT, STICK: HOME}


@pytest.mark.parametrize("home", [False, True], ids=["PC", "own access point"])
def test_a_join_on_the_access_points_card_says_it_goes_off(two, home):
    svc, nm, _ = two
    if home:
        _home_box(nm)
    else:
        assert _on(svc, card=CARD).ok and _helper(svc)["ok"]
    plan = svc.network_connect(ssid="Club", card=CARD)
    assert plan.data["own_ap"] is home
    assert ("goes DOWN" if home else "the access point goes off") in plan.details[0]


def test_a_stored_network_stays_on_the_card_it_is_bound_to(two):
    svc, nm, _ = two
    nm.profiles[HOME]["connection.interface-name"] = CARD
    assert _on(svc, card=CARD).ok and _helper(svc)["ok"]
    assert svc.network_connect(uuid=HOME, card=STICK).data["card"] == CARD


def test_a_network_whose_card_changed_after_the_question_is_not_joined(two):
    svc, nm, spawned = two
    _home_box(nm)
    asked = svc.network_connect(uuid=HOME, allow_console=False)
    assert (asked.data["own_ap"], asked.data["card"]) == (False, STICK)
    nm.profiles[HOME]["connection.interface-name"] = CARD                      # joining there ends the access point
    res = svc.network_connect(uuid=HOME, card=asked.data["card"], allow_console=False, apply=True)
    assert not res.ok and f"on the Wi-Fi card {CARD} now" in res.summary and not spawned


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "the panel's own"])
def test_a_join_on_the_other_card_does_not_speak_of_the_access_point_coming_back(two, home):
    svc, nm, _ = two
    _home_box(nm)
    if not home:
        nm.profiles[HOTSPOT]["connection.id"] = "lhpc-hotspot"
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    for nm.where[STICK] in (CLUB, ""):
        _fresh(svc)
        assert "  [fails] the box's own access point is not touched" in svc.network_connect(uuid=HOME, card=STICK).details
    nm.ups = ["fails"]
    assert svc.network_connect(uuid=HOME, allow_console=False, apply=True).ok
    assert "own access point is not touched" in _helper(svc)["error"] and nm.where == {CARD: HOTSPOT, STICK: ""}


def test_the_scan_asks_the_card_without_the_access_point(two):
    svc, nm, _ = two
    _home_box(nm)
    assert svc.network_scan().ok
    assert [c for c in nm.calls if "wifi" in c and "list" in c][0][-4:] == ["ifname", STICK, "--rescan", "yes"]


@pytest.mark.parametrize("bound, ups", [("", []), (STICK, []), (CARD, [CARD])], ids=["any card", "the other", "the access point's"])
def test_a_look_takes_the_access_point_down_only_for_a_network_on_its_card(two, bound, ups):
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[HOME] |= {"connection.interface-name": bound, AUTO: "yes"}
    nm.iw = NOBODY
    assert svc.network_look_now().ok is bool(ups)
    svc._safe_unlink(svc._net_pending_path())
    nm.calls.clear()
    assert svc._network_watch_tick()[0]
    assert nm.did("up") == [["connection", "up", HOME, "ifname", c] for c in ups]


@pytest.mark.parametrize("bound", [STICK, CARD], ids=["the other card", "its card"])
def test_starting_the_access_point_leaves_auto_join_as_it_is(two, bound):
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[HOME] |= {"connection.interface-name": bound, AUTO: "yes"}
    nm.where = {CARD: "", STICK: ""} | {bound: HOME}
    assert ("leaves the Wi-Fi" in "\n".join(svc.network_ap_now().details)) is (bound == CARD)
    assert svc.network_ap_now(apply=True).ok and _helper(svc)["ok"] and nm.profiles[HOME][AUTO] == "yes"


@pytest.mark.parametrize("silent", [HOTSPOT, HOME], ids=["the access point's card", "the network's card"])
def test_a_card_networkmanager_does_not_tell_is_never_guessed(two, silent):
    """The access point runs on the stick, a network joins by itself: with the wrong guess the first card loses its network."""
    svc, nm, spawned = two
    _home_box(nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where = STICK, {CARD: "", STICK: HOTSPOT}
    nm.profiles[HOME] |= {"connection.interface-name": STICK, AUTO: "yes"}
    nm.silent, nm.iw = silent, NOBODY
    svc._net_view_invalidate()
    nm.calls.clear()
    worked, says = svc._network_watch_tick()
    assert worked and "does not describe the networks" in says and "does not describe them" in svc.network_look_now().summary
    assert [c["name"] for c in _fresh(svc)["looks"]] == ["HomeWiFi"]           # not known: the page does not say "none"
    for apply in (False, True):
        res = svc.network_connect(uuid=HOME, allow_console=False, apply=apply)
        assert not res.ok and "does not say which Wi-Fi card" in res.summary
    assert not nm.did("up", "add") and not spawned
    nm.silent = ""
    svc._net_view_invalidate()
    assert svc.network_look_now().ok and _helper(svc)["ok"] and nm.did("up")[0][-1] == STICK


def test_with_one_card_a_failed_answer_leaves_no_doubt_which_it_is(pc):
    svc, nm, _ = pc
    _home_box(nm)
    nm.silent = HOTSPOT
    assert _fresh(svc)["card"] == net_devices.wifi_card(svc) == CARD


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "the panel's own"])
def test_forget_names_the_access_point_only_for_a_network_on_its_card(two, home):
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[HOTSPOT]["connection.id"] = "lhpc-ap" if home else "lhpc-hotspot"
    nm.where[STICK] = HOME
    assert svc.network_forget(HOME, ask=True).data["ask"]
    asked = "\n".join(svc.network_forget(HOME, ask=True).details)
    assert "the connection ends" in asked and "own AP" not in asked
    nm.where = {CARD: HOME, STICK: ""}
    assert "own AP" in "\n".join(svc.network_forget(HOME, ask=True).details)


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "the panel's own"])
@pytest.mark.parametrize("switch", ["on", "off"])
def test_the_boxs_own_access_point_is_promised_as_the_way_back_only_while_its_switch_is_on(pc, switch, home):
    """After Off nothing starts it before the next restart: Forget, the question before a join and a failed join say so."""
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    if switch == "off":
        assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    nm.profiles[HOME]["connection.autoconnect"], nm.where = "yes", {CARD: HOME}
    svc._net_view_invalidate()
    forget = "\n".join(svc.network_forget(HOME, ask=True).details)
    assert ("own AP" in forget, "only connection" in forget) == (switch == "on", switch == "off")
    plan = svc.network_connect(ssid="Club")
    asked = "\n".join(plan.details)
    assert "leaves the Wi-Fi 'HomeWiFi'" in asked and "AP goes DOWN" not in asked and plan.data["own_ap"] is False
    assert ("own AP" in asked, "goes back to a Wi-Fi it knows" in asked) == (switch == "on", switch == "off")
    nm.ups = ["fails", "fails"]
    assert "AP goes down" not in svc.network_connect(uuid=HOME, apply=True).summary
    error = _helper(svc)["error"]
    assert ("own AP" in error, "goes back to a Wi-Fi it knows" in error) == (switch == "on", switch == "off")


@pytest.mark.parametrize("auto", ["yes", "no"], ids=["joins by itself", "Auto-join off"])
def test_another_known_network_is_named_before_the_boxs_own_access_point(pc, auto):
    """NetworkManager ranks it higher, so the operator would look for an access point that does not come."""
    svc, nm, _ = pc
    _home_box(nm)
    nm.profiles[CLUB], nm.on = {"connection.id": "Club", AUTO: auto}, HOME
    _fresh(svc)
    forget = svc.network_forget(HOME, ask=True).details
    assert any("own AP" in line for line in forget)
    assert any("if Club is in range, the box joins it by itself instead" in line for line in forget) is (auto == "yes")


@pytest.mark.parametrize("home", [True, False], ids=["lhpc-ap", "the panel's own"])
@pytest.mark.parametrize("on", [HOME, HOTSPOT], ids=["on another network", "on its own AP"])
def test_a_join_that_fails_promises_a_known_network_before_the_own_access_point(pc, on, home):
    svc, nm, _ = pc
    _home_box(nm) if home else _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.on = "yes", on
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "no"}
    _fresh(svc)
    asked = "\n".join(svc.network_connect(ssid="Club").details)
    to = "'HomeWiFi'" if on == HOME else "its AP" if home else "its access point"
    assert f"the box goes back to {to}; if that fails, {ap_switch.BACK}" in asked
    nm.ups = ["fails", "fails"]
    if on == HOME:
        nm.profiles[HOME][AUTO] = "no"
    assert svc.network_connect(uuid=CLUB, apply=True).ok
    assert _helper(svc)["error"].endswith(f"could not be {'joined' if on == HOME else 'started'} again — {ap_switch.BACK}")


@pytest.mark.parametrize("auto, cable, warns", [("no", "", True), ("yes", "", False), ("no", "192.168.7.2/24", False)],
                         ids=["Auto-join off", "Auto-join on", "a cable too"])
def test_a_wifi_that_does_not_come_back_by_itself_is_named_before_its_last_help_goes(pc, auto, cable, warns):
    """On such a Wi-Fi the waiting access point is the only way back after a restart: Off, Remove, and Reboot without it."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.on, nm.cable = auto, HOME, cable
    _fresh(svc)
    for asked in (svc.network_ap_off(), svc.network_ap_off(remove=True)):
        assert asked.data["runs"] is False and bool(asked.data.get("warns")) is warns
        assert any("[warn]" in line and "does not join HomeWiFi by itself" in line for line in asked.details) is warns

    def reboot():
        asked = svc.power_action("reboot")
        assert asked.ok and "Reboot this box?" in asked.summary
        return any("[warn]" in line and "HomeWiFi" in line for line in asked.details)
    assert not reboot()                                                     # the access point starts then
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    _fresh(svc)
    assert reboot() is warns


def _red(res):
    assert res.ok, res.summary
    return " ".join(line for line in res.details if "[warn]" in line)


@pytest.mark.parametrize("off", [False, True], ids=["reboot", "off, then reboot"])
@pytest.mark.parametrize("there", [True, False], ids=["the stick is in", "the stick is out"])
def test_the_boxs_own_access_point_is_no_way_back_without_its_card(two, there, off):
    """`lhpc-ap` is bound to the USB stick; the box is on a Wi-Fi without Auto-join on the other card."""
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[HOTSPOT]["connection.interface-name"] = STICK
    nm.where = {CARD: HOME, STICK: ""}
    if not there:
        svc._system.fs.dirs["/sys/class/net"].remove(STICK)
        del nm.where[STICK]
    assert _fresh(svc)["ap_gone"] is not there
    if off:
        asked = svc.network_ap_off()
        assert bool(asked.data["warns"]) is not there and "it is on again after a restart" in " ".join(asked.details)
        assert svc.network_ap_off(apply=True, warned=asked.data["warns"]).ok and _helper(svc)["ok"]
        _fresh(svc)
    assert ("does not join HomeWiFi by itself" in _red(svc.power_action("reboot"))) is not there


@pytest.mark.parametrize("there", [True, False], ids=["the stick is in", "the stick is out"])
def test_off_and_the_page_say_when_the_boxs_own_access_point_is_on_again(two, web, there):
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[HOTSPOT]["connection.interface-name"] = STICK
    nm.where = {CARD: HOME, STICK: ""}
    if not there:
        svc._system.fs.dirs["/sys/class/net"].remove(STICK)
        del nm.where[STICK]
    _fresh(svc)
    said = " ".join(svc.network_ap_off().details)
    assert "it is on again after a restart" in said and "firewall's AP rules" not in said
    assert ("if its Wi-Fi card can be used then" in said) is not there
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    _fresh(svc)
    page = " ".join(htmlq.parse(web(service_factory=lambda: svc).get("/stacks").get_data(as_text=True)).text.split())
    assert "On again after the next restart" in page and ("next restart if its Wi-Fi card can be used then" in page) is not there
    takes = "no network with Auto-join takes " + ("its Wi-Fi card" if there else "it")       # on the other card it runs beside it
    assert all(takes in text for text in (said, page))


@pytest.mark.parametrize("auto, active, says", [("yes", False, "unless Club is in range"), ("yes", True, ""),
                                                ("no", False, "cannot be reached without a cable")],
                         ids=["known, not joined", "joined on the other card", "not by itself"])
def test_a_known_network_that_is_not_joined_is_a_way_back_only_in_range(two, auto, active, says):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOME][AUTO], nm.profiles[CLUB] = "no", {"connection.id": "Club", AUTO: auto}
    nm.where = {CARD: HOME, STICK: CLUB if active else ""}
    _fresh(svc)
    asked = svc.network_ap_off()
    assert (bool(asked.data["warns"]), says in _red(asked)) == (bool(says), True)
    assert _red(svc.power_action("reboot")) == ""                            # the access point starts then
    assert svc.network_ap_off(apply=True, warned=asked.data["warns"]).ok and _helper(svc)["ok"]
    _fresh(svc)
    warned = _red(svc.power_action("reboot"))
    assert (bool(warned), says in warned, "unless" in warned) == (bool(says), True, "unless" in says)


@pytest.mark.parametrize("cable, warns", [("", True), ("192.168.7.2/24", False)], ids=["Wi-Fi only", "a cable too"])
@pytest.mark.parametrize("mute", [set(), {"details"}], ids=["answers", "details left out"])
def test_reboot_on_a_box_without_an_access_point_names_the_wifi_only_without_a_cable(pc, cable, warns, mute):
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.on, nm.cable, nm.mute = "no", HOME, cable, mute
    _fresh(svc)
    assert any("[warn]" in line for line in svc.power_action("reboot").details) is warns


def test_off_names_a_wifi_on_the_other_card_that_does_not_come_back_by_itself(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOME][AUTO] = "no"
    _fresh(svc)
    assert nm.where == {CARD: HOME, STICK: HOTSPOT}
    assert any("[warn]" in line and "does not join HomeWiFi by itself" in line for line in svc.network_ap_off().details)


@pytest.mark.parametrize("auto, club, joined, cable, waits, warns", [
    ("no", "no", "Field", "", False, True), ("yes", "no", "Field", "", False, False), ("no", "yes", "Field", "", False, False),
    ("no", "yes", "Club", "", False, True), ("no", "no", "Field", "192.168.7.2/24", False, False), ("no", "no", "Field", "", True, False),
], ids=["none joins by itself", "the one in use does", "a third one does", "only the one that fails does", "a cable is in",
        "the access point waits"])
def test_a_join_warns_when_its_failure_leaves_no_connection(pc, auto, club, joined, cable, waits, warns):
    svc, nm, _ = pc
    if waits:
        _made(svc, nm)
        nm.on = HOME
    nm.profiles[HOME][AUTO], nm.profiles[CLUB], nm.cable = auto, {"connection.id": "Club", AUTO: club}, cable
    assert _fresh(svc)["ap_auto"] is waits
    asked = "\n".join(svc.network_connect(ssid=joined).details)
    assert ("cannot go back to 'HomeWiFi', this box has no connection" in asked, "  [fails] " in asked) == (warns, not warns)
    assert ("no connection" in asked) is warns, "with a cable in it has one"
    assert (ap_switch.BACK in asked) is waits


@pytest.mark.parametrize("auto, mute, join, sure", [("yes", {"details"}, "Field", False), ("no", {"details"}, "Field", True), ("no", set(), "Field", True),
                                                    ("yes", {"details"}, "HomeWiFi", True)],
                         ids=["Auto-join on, not described", "off, not described", "off, described", "the one to join, not described"])
def test_a_join_says_that_no_other_network_is_joined_only_when_that_is_known(pc, auto, mute, join, sure):
    svc, nm, _ = pc
    nm.profiles[HOME][AUTO], nm.on, nm.mute = auto, HOME, mute
    _fresh(svc)
    [said] = [line for line in svc.network_connect(**({"ssid": join} if join == "Field" else {"uuid": HOME})).details if "if the join fails" in line or "[fails]" in line]
    assert said.startswith("  [warn]") and ("it joins no other network by itself" in said, "which NetworkManager does not tell" in said) == (sure, not sure)


def test_the_boxs_own_access_point_is_back_after_a_restart_so_off_asks_nothing(pc):
    svc, nm, _ = pc
    _home_box(nm)                                          # HomeWiFi without Auto-join
    nm.on = HOME
    assert _fresh(svc)["ap_auto"]
    asked = svc.network_ap_off()
    assert asked.ok and asked.data["runs"] is False and not asked.data["warns"] and "by itself: once" not in " ".join(asked.details)


def test_a_failed_start_leaves_lhpc_ap_on_its_card_and_switched_on(pc):
    """It is the way in after a restart, and the start moved nothing of it."""
    svc, nm, _ = pc
    _home_box(nm)
    nm.on, nm.ups = HOME, ["fails"]
    _fresh(svc)
    assert svc.network_ap_now(apply=True).ok and not _helper(svc)["ok"]
    assert (nm.profiles[HOTSPOT]["connection.interface-name"], nm.profiles[HOTSPOT][AUTO]) == (CARD, "yes")


def test_an_access_point_whose_profile_names_no_card_waits(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.on = "", HOME
    view = _fresh(svc)
    assert (view["ap_auto"], view["ap_gone"]) == (True, False)


def test_a_switched_off_access_point_can_be_removed_with_only_a_cable(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.cable = "", "192.168.1.9/24"
    assert not _fresh(svc)["active"]
    asked = svc.network_ap_off(remove=True)
    assert asked.ok and "password are deleted" in "\n".join(asked.details) and HOTSPOT in nm.profiles
    assert svc.network_ap_off(remove=True, apply=True).ok and _helper(svc)["ok"] and HOTSPOT not in nm.profiles


def test_forget_warns_of_the_only_connection_only_when_it_is_one(two):
    svc, nm, _ = two
    nm.where = {CARD: "", STICK: HOME}
    assert "only connection" in "\n".join(svc.network_forget(HOME, ask=True).details)
    nm.cable = "192.168.1.9/24"
    svc._net_view_invalidate()
    assert "only connection" not in "\n".join(svc.network_forget(HOME, ask=True).details)


@pytest.mark.parametrize("club, cable, says", [("no", "", True), ("yes", "", False), ("no", "192.168.7.2/24", False)],
                         ids=["without Auto-join", "with Auto-join", "a cable too"])
def test_forget_of_the_network_in_use_says_when_the_one_on_the_other_card_would_not_come_back(two, club, cable, says):
    svc, nm, _ = two
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: club}
    nm.where, nm.cable = {CARD: HOME, STICK: CLUB}, cable
    _fresh(svc)
    asked = svc.network_forget(HOME, ask=True)
    assert any("[warn]" in line and "does not join Club by itself" in line for line in asked.details) is says
    assert asked.data["ask"] and "only connection" not in "\n".join(asked.details)


def test_an_access_point_that_runs_on_the_other_card_is_not_another_connection(two):
    """`lhpc-ap` made by hand can name no card, and NetworkManager then picks one."""
    svc, nm, _ = two
    _home_box(nm)
    ap = nm.where[CARD]
    nm.profiles[ap]["connection.interface-name"] = ""
    nm.where = {CARD: "", STICK: ap}
    assert "only way to this box" in _loses_the_box(svc)
    asked = "\n".join(svc.network_ap_off().details)
    assert "cannot be reached over a network" in asked and "stays connected" not in asked


@pytest.mark.parametrize("order", [(CARD, STICK), (STICK, CARD)], ids=["its card last", "its card first"])
def test_an_access_point_that_names_no_card_keeps_the_one_it_runs_on(two, order):
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[HOTSPOT]["connection.interface-name"] = ""
    nm.where = {c: {CARD: "", STICK: HOTSPOT}[c] for c in order}
    assert _fresh(svc)["card"] == STICK and _fresh(svc)["join_cards"][0]["device"] == CARD
    asked = svc.network_connect(uuid=HOME, card=STICK)
    assert asked.data["own_ap"] and "goes DOWN" in asked.details[0]
    assert svc.network_connect(uuid=HOME, card=CARD, allow_console=False, apply=True).ok and _helper(svc)["ok"]
    assert nm.where == {CARD: HOME, STICK: HOTSPOT}
    _subnet(svc, "10.43.0.0/24")
    assert svc.network_ap_now(apply=True).ok and _helper(svc)["ok"] and nm.where == {CARD: HOME, STICK: HOTSPOT}


def test_a_join_never_picks_the_access_points_card_by_itself(two):
    svc, nm, _ = two
    _home_box(nm)
    nm.where[STICK] = HOME
    cards = _fresh(svc)["join_cards"]
    assert cards == [{"device": STICK, "label": "connected to HomeWiFi"}, {"device": CARD, "label": "has the access point"}]
    plan = svc.network_connect(ssid="Club")
    text = "\n".join(plan.details)
    assert (plan.data["own_ap"], plan.data["card"]) == (False, STICK) and "not touched" in text and "by itself" not in text
    assert "'Club'" in plan.summary and STICK in plan.summary


@pytest.mark.parametrize("stick", [{"state": "10 (unmanaged)"}, {"can_ap": "no"}], ids=["unmanaged", "cannot be one"])
def test_a_card_that_cannot_be_an_access_point_is_not_offered_for_one(two, stick):
    svc, nm, _ = two
    nm.stick = stick
    plan = svc.network_ap_now().data
    assert [c["device"] for c in plan["cards"]] == [CARD] and _fresh(svc)["card"] == CARD


def test_a_second_card_that_is_not_managed_changes_nothing(two):
    svc, nm, _ = two
    _home_box(nm)
    nm.stick = {"state": "10 (unmanaged)"}
    assert [c["device"] for c in _fresh(svc)["join_cards"]] == [CARD]
    assert svc.network_connect(ssid="Club").data["own_ap"]
    nm.iw, nm.profiles[HOME][AUTO] = NOBODY, "yes"
    nm.calls.clear()
    assert svc._network_watch_tick()[0] and [c[4] for c in nm.did("up")] == [CARD]


@pytest.mark.parametrize("order", [(CARD, STICK), (STICK, CARD)], ids=["its card first", "the other first"])
def test_the_question_warns_of_the_network_on_its_card_whatever_is_listed_first(two, order):
    svc, nm, _ = two
    _home_box(nm)
    nm.profiles[CLUB] = {"connection.id": "Club", "connection.autoconnect": "no", "connection.interface-name": STICK}
    nm.where = {c: {CARD: HOME, STICK: CLUB}[c] for c in order}
    assert "leaves the Wi-Fi" in "\n".join(svc.network_ap_now().details)


# --- `lhpc network` ---

@pytest.fixture
def cli(pc, monkeypatch, capsys):
    """run(*args, answer="") -> (exit code, what it printed) of `lhpc network` on the PC; `answer`: to its question."""
    svc, nm, _ = pc
    monkeypatch.setattr(cli_main, "ControllerService", lambda: svc)

    def run(*args, answer=""):
        monkeypatch.setattr("builtins.input", lambda _prompt: answer)
        svc._net_view_invalidate()
        rc = cli_main.main(["network", *args])
        return rc, capsys.readouterr().out
    monkeypatch.delenv("SSH_CONNECTION", raising=False)

    def terminal(*passwords):
        """Both ends are a terminal; `passwords`: what is typed there, one per prompt."""
        typed = iter(passwords)
        monkeypatch.setattr("sys.stdin", types.SimpleNamespace(isatty=lambda: True))
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
        monkeypatch.setattr("getpass.getpass", lambda _prompt: next(typed))
    return types.SimpleNamespace(run=run, svc=svc, nm=nm, terminal=terminal, asked=lambda: svc._net_pending_path().exists())


def test_off_in_the_terminal_asks_again_when_the_cable_goes_while_its_question_stands(cli, monkeypatch):
    _made(cli.svc, cli.nm)
    cli.nm.profiles[HOME][AUTO], cli.nm.cable = "no", "192.168.7.2/24"
    _console(cli.svc, "192.168.7.0/24")
    monkeypatch.setenv("SSH_CONNECTION", "10.42.0.9 50000 10.42.0.1 22")               # over the access point: it asks
    said = []

    def answer(question):
        said.append(question)
        cli.nm.cable = ""
        return len(said) == 1
    monkeypatch.setattr("lhpc.adapters.cli.main._confirm", answer)
    rc, out = cli.run("--ap", "off")
    assert (rc, len(said), cli.asked()) == (1, 2, False) and "the only way to this box" in out


def test_off_in_the_terminal_goes_on_with_yes_whatever_it_warns_of(cli):
    _made(cli.svc, cli.nm)
    cli.nm.profiles[HOME][AUTO] = "no"
    rc, out = cli.run("--ap", "off", "--yes")
    assert rc == 0 and "the only way to this box" in out and cli.asked()


def test_yes_in_the_terminal_is_a_yes_to_a_new_warning_too(cli, monkeypatch):
    _made(cli.svc, cli.nm)
    cli.nm.profiles[HOME][AUTO], cli.nm.cable = "no", "192.168.7.2/24"
    _console(cli.svc, "192.168.7.0/24")
    _fresh(cli.svc)

    def pulled(*_args):                                     # looked at between the question and the switch
        cli.nm.cable = ""
        return ""
    monkeypatch.setattr("lhpc.adapters.cli.main._ends_ssh", pulled)
    rc, out = cli.run("--ap", "off", "--yes")
    assert rc == 0 and cli.asked()


def test_the_command_shows_devices_access_point_and_the_last_failure(cli):
    cli.nm.cable = "192.168.7.2/24"
    rc, out = cli.run()
    rows = [line.split() for line in out.splitlines()]
    assert rc == 0 and ["Cable", "enp3s0", "192.168.7.2/24"] in rows and ["Wi-Fi", CARD, "HomeWiFi", "192.168.1.40/24"] in rows
    assert "off, not set up yet" in out and "sudo" not in out and "failed" not in out
    _made(cli.svc, cli.nm)
    out = cli.run()[1]
    assert "Access point: on · name shack-pc · 10.42.0.1/24" in out and "failed" not in out
    assert ["Wi-Fi", CARD, "used", "by", "the", "access", "point"] in [line.split() for line in out.splitlines()]
    assert cli.nm.did("add", "modify", "up", "down", "delete") == []
    cli.nm.on, cli.nm.ups = HOME, ["fails"]
    assert cli.svc.network_ap_now(apply=True, allow_console=False).ok
    assert "A change is running" in cli.run()[1]
    _helper(cli.svc)
    out = cli.run()[1]
    assert "Access point: on · name shack-pc · waiting" in out and "The last change failed: " in out
    outcome = json.loads(cli.svc._net_outcome_path().read_text())
    cli.svc._net_outcome_path().write_text(json.dumps({k: v for k, v in outcome.items() if k != "ok"}))
    rc, out = cli.run()                                                         # a record that does not say how it ended
    assert rc == 0 and "Access point: on · name shack-pc · waiting" in out and "last change" not in out


def test_the_command_says_what_stands_in_the_way(cli):
    cli.nm.can_ap = "no"
    assert "not possible: the Wi-Fi card cannot be an access point" in cli.run()[1]
    rc, out = cli.run("--ap", "on")
    assert rc == 1 and "on: the Wi-Fi card cannot be an access point" in out and "Network panel" not in out
    rc, out = cli.run("--ap", "off")
    assert rc == 1 and "ERR   network controls are not available on this box" in out
    cli.nm.can_ap, cli.nm.allowed, cli.svc._net_auth_cache = "yes", "auth", None
    assert "49-lhpc-network.rules" in cli.run()[1]
    for switch in ("on", "off"):
        rc, out = cli.run("--ap", switch, "--yes")
        assert rc == 1 and "49-lhpc-network.rules" in out and not cli.asked()


def test_the_command_says_that_the_card_of_a_switched_on_access_point_is_not_there(cli):
    _put(cli, runs=False)
    cli.nm.profiles[HOTSPOT]["connection.interface-name"] = "wlan9"
    rc, out = cli.run()
    assert rc == 0 and "on · name shack-pc, but its Wi-Fi card is not there" in out


def test_the_command_says_a_running_access_point_is_on_whatever_its_card_reports(cli):
    _made(cli.svc, cli.nm)
    cli.nm.can_ap = "no"
    rc, out = cli.run("--ap", "on")
    assert rc == 0 and "on already" in out


def _put(cli, *, made=True, on=True, runs=True, cable="192.168.7.2/24", joins="yes", can_ap="yes", allowed="yes"):
    """The box of a `network_actions.STATES` row."""
    if made:
        _made(cli.svc, cli.nm)
    if made and not runs:
        cli.nm.on = HOME
    if made and not on:
        cli.nm.profiles[HOTSPOT][AUTO] = "no"
    _console(cli.svc, "192.168.7.0/24")
    cli.nm.cable, cli.nm.can_ap, cli.nm.allowed = cable, can_ap, allowed
    cli.nm.profiles[HOME]["connection.autoconnect"], cli.svc._net_auth_cache = joins, None


@pytest.mark.parametrize("state, action, answer, words", network_actions.ACTIONS)
def test_the_command_answers_as_the_table_says(cli, state, action, answer, words):
    _put(cli, **network_actions.STATES[state])
    args = ("--look",) if action == "look" else ("--ap", action)
    rc, out = cli.run(*args, answer="n")
    assert words in out and cli.asked() is (answer == network_actions.GOES)
    assert rc == (0 if answer in (network_actions.GOES, network_actions.DONE) else 1)
    if answer == network_actions.ASKS:
        assert "Nothing was switched" in out
        rc, out = cli.run(*args, answer="y")
        assert rc == 0 and cli.asked()
    if cli.asked():
        assert _helper(cli.svc)["ok"] and (cli.nm.on == HOTSPOT) is (action == "start")
        assert (HOTSPOT in cli.nm.profiles) is (action != "remove")


def test_the_command_does_not_set_up_an_access_point_without_a_terminal(cli):
    rc, out = cli.run("--ap", "on", "--yes")
    assert rc == 1 and "Switch it on in the Network panel or in a terminal the first time" in out and not cli.asked()


@pytest.mark.parametrize("open_to, note", [(("192.168.7.0/24",), True), (("10.42.0.0/24",), False)], ids=["closed", "open"])
@pytest.mark.parametrize("action", ["on", "start"])
def test_the_first_switch_on_asks_for_name_and_password_and_says_that_the_console_stays_closed(cli, action, open_to, note):
    cli.nm.cable = "192.168.7.2/24"
    _console(cli.svc, *open_to)
    cli.terminal("correct horse", "correct horse")
    rc, out = cli.run("--ap", action, answer="shack")
    assert rc == 0 and "correct horse" not in out and ("the console stays closed" in out) is note
    assert cli.asked() is (action == "start") and (action == "on" or _helper(cli.svc)["ok"])
    assert cli.nm.on == (HOTSPOT if action == "start" else HOME) and cli.nm.profiles[HOTSPOT][AUTO] == "yes"
    assert cli.nm.profiles[HOTSPOT]["802-11-wireless.ssid"] == "shack" and "correct horse" in cli.nm.secrets[HOTSPOT]


@pytest.mark.parametrize("typed, name, words", [
    (("correct horse", "correct hors"), "shack", "differ"), (("short", "short"), "shack", "8 to 63"),
    (("correct horse", "correct horse"), "x" * 33, "1 to 32 bytes")])
def test_a_first_switch_on_with_a_wrong_name_or_password_changes_nothing(cli, typed, name, words):
    cli.terminal(*typed)
    rc, out = cli.run("--ap", "start", "--yes", answer=name)
    assert rc == 1 and words in out and not cli.asked()


@pytest.mark.parametrize("server, asks", [
    ("192.168.1.40", True), ("192.168.7.2", False), ("fe80::1%" + CARD, True), ("fe80::1%enp3s0", False),
    ("2001:db8::40", True), ("2001:db8::7", False)],
    ids=["the Wi-Fi", "the cable", "the Wi-Fi's zone", "the cable's zone", "the Wi-Fi's IPv6", "the cable's IPv6"])
def test_a_switch_that_ends_the_ssh_session_asks_first(cli, monkeypatch, tmp_path, server, asks):
    _put(cli, runs=False)
    (tmp_path / "if_inet6").write_text(f"20010db8{'0' * 22}40 03 40 00 00 {CARD:>8}\n20010db8{'0' * 23}7 02 40 00 00   enp3s0\n")
    monkeypatch.setattr(cli_main, "_IF_INET6", str(tmp_path / "if_inet6"))
    monkeypatch.setenv("SSH_CONNECTION", f"192.0.2.5 50000 {server} 22")
    rc, out = cli.run("--ap", "start", answer="n")
    assert ("ends the SSH session you are in" in out, rc, cli.asked()) == (asks, int(asks), not asks)
    if asks:
        rc, out = cli.run("--ap", "start", "--yes")
        assert rc == 0 and "ends the SSH session you are in" in out and cli.asked()


@pytest.mark.parametrize("action", ["off", "remove"])
def test_switching_off_the_access_point_the_ssh_session_came_in_on_asks_first(cli, monkeypatch, action):
    _put(cli)
    monkeypatch.setenv("SSH_CONNECTION", "10.42.0.20 50000 10.42.0.1 22")
    rc, out = cli.run("--ap", action, answer="n")
    assert rc == 1 and "ends the SSH session you are in" in out and "only way" not in out and not cli.asked()
    monkeypatch.setenv("SSH_CONNECTION", "192.168.7.9 50000 192.168.7.2 22")
    assert cli.run("--ap", action)[0] == 0 and cli.asked()


@pytest.mark.parametrize("args", [("--look",), ("--ap", "off"), ("--ap", "remove"), ("--ap", "start")], ids=" ".join)
@pytest.mark.parametrize("server, table, asks", [
    ("203.0.113.9", "none", True), ("2001:db8::99", "none", True), ("2001:db8::99", "if_inet6", True), ("192.168.7.2", "none", False), ("", "none", False)],
    ids=["not known", "IPv6, no table", "IPv6, not in the table", "the cable", "no session"])
def test_a_session_over_an_address_that_no_device_is_known_for_is_asked_about(cli, monkeypatch, tmp_path, args, server, table, asks):
    _put(cli, runs="start" not in args)
    (tmp_path / "if_inet6").write_text(f"20010db8{'0' * 23}7 02 40 00 00   enp3s0\n")
    monkeypatch.setattr(cli_main, "_IF_INET6", str(tmp_path / table))
    monkeypatch.setenv("SSH_CONNECTION", server and f"192.0.2.5 50000 {server} 22")
    rc, out = cli.run(*args, answer="n")
    assert ("this may end the SSH session you are in" in out, rc, cli.asked()) == (asks, int(asks), not asks)
    if asks:
        assert cli.run(*args, "--yes")[0] == 0 and cli.asked()


@pytest.mark.parametrize("args", [("--ap", "off"), ("--ap", "remove"), ("--look",)], ids=" ".join)
@pytest.mark.parametrize("silent", ["once", "always"])
def test_the_command_ends_no_ssh_session_unasked_when_networkmanager_does_not_say_what_is_on(cli, monkeypatch, args, silent):
    _put(cli)
    monkeypatch.setenv("SSH_CONNECTION", "10.42.0.20 50000 10.42.0.1 22")
    run = cli.nm.run

    def answers(argv, *a, **kw):
        res = run(argv, *a, **kw)
        if silent == "once" and argv[-1] == "--active":
            cli.nm.mute = set()
        return res
    monkeypatch.setattr(cli.svc._system.runner, "run", answers)
    cli.nm.mute = {"active"}
    rc, out = cli.run(*args, answer="n")
    assert rc == 1 and not cli.asked() and ("ends the SSH session you are in" in out or "did not say which Wi-Fi is on" in out)


def test_switching_on_the_access_point_that_runs_ends_no_ssh_session(cli, monkeypatch):
    _put(cli, on=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.42.0.20 50000 10.42.0.1 22")
    rc, out = cli.run("--ap", "on", answer="n")
    assert rc == 0 and "SSH session" not in out and cli.nm.profiles[HOTSPOT][AUTO] == "yes" and cli.nm.on == HOTSPOT


@pytest.mark.parametrize("server, asks", [("10.42.0.1", True), ("192.168.7.2", False)], ids=["the access point", "the cable"])
def test_a_look_asks_only_in_an_ssh_session_over_the_access_point(cli, monkeypatch, server, asks):
    _put(cli)
    monkeypatch.setenv("SSH_CONNECTION", f"192.0.2.5 50000 {server} 22")
    rc, out = cli.run("--look", answer="n")
    assert ("ends the SSH session you are in" in out, rc, cli.asked()) == (asks, int(asks), not asks)
    if asks:
        rc, out = cli.run("--look", "--yes")
        assert rc == 0 and "ends the SSH session you are in" in out and "Looking for HomeWiFi" in out and cli.asked()


def test_a_look_on_a_joined_wifi_ends_no_ssh_session(cli, monkeypatch):
    _put(cli, runs=False)                                                       # the session came in on the Wi-Fi the box is on
    monkeypatch.setenv("SSH_CONNECTION", "192.168.1.9 50000 192.168.1.40 22")
    rc, out = cli.run("--look", answer="n")
    assert rc == 1 and "looks by itself" in out and "SSH session" not in out and not cli.asked()


def test_removing_an_access_point_that_is_off_ends_no_ssh_session(cli, monkeypatch):
    _put(cli, runs=False)                                                       # the session came in on the card it would use
    monkeypatch.setenv("SSH_CONNECTION", "192.168.1.9 50000 192.168.1.40 22")
    rc, out = cli.run("--ap", "remove", answer="n")
    assert rc == 0 and "SSH session" not in out and cli.asked()


@pytest.mark.parametrize("cable, joins", [("192.168.7.2/24", "yes"), ("", "yes"), ("", "no")])
def test_the_command_switches_on_and_asks_only_when_it_cuts_the_only_connection(cli, cable, joins):
    _made(cli.svc, cli.nm)
    cli.nm.on, cli.nm.cable, cli.nm.profiles[HOME]["connection.autoconnect"] = HOME, cable, joins
    if not cable:
        rc, out = cli.run("--ap", "start")
        assert rc == 1 and "cuts HomeWiFi, the only connection" in out and "--yes" in out and not cli.asked()
        assert ("does not connect again by itself" in out) is (joins == "no")
    rc, out = cli.run("--ap", "start", *([] if cable else ["--yes"]))
    assert rc == 0 and ("only connection" in out) == (not cable) and _helper(cli.svc)["console"] == "off" and cli.nm.on == HOTSPOT
    rc, out = cli.run("--ap", "start")
    assert rc == 0 and "runs already" in out and not cli.asked()


@pytest.mark.parametrize("lets_in, asks", [((), True), (("192.168.1.0/24",), True), (("192.168.1.0/24", "192.168.7.0/24"), False),
                                              (("192.168.1.9/32",), True), (("192.168.1.0/24", "192.168.7.9/32"), False)],
                         ids=["no network", "only the Wi-Fi", "the cable too", "one device on the Wi-Fi", "one on the cable too"])
def test_the_command_asks_before_the_only_network_the_console_lets_in_ends(cli, lets_in, asks):
    _made(cli.svc, cli.nm)
    cli.nm.on, cli.nm.cable = HOME, "192.168.7.2/24"
    _console(cli.svc, *lets_in)
    rc, out = cli.run("--ap", "start")
    asks = asks and bool(lets_in)                                               # nothing is lost where nothing was open
    assert (rc, "this cuts HomeWiFi, the only network the console lets in" in out, cli.asked()) == (int(asks), asks, not asks)


@pytest.mark.parametrize("own", [True, False], ids=["lhpc-ap", "the panel's own"])
@pytest.mark.parametrize("act, wifi", [("start", HOME), ("on", ""), ("on", HOME)], ids=["start", "on, its card is free", "on, it waits"])
def test_the_command_asks_when_the_cable_has_the_access_points_range(cli, own, act, wifi):
    """A laptop that shares its internet over a cable gives 10.42.0.0/24 too: the box may answer on neither side then."""
    _home_box(cli.nm) if own else _made(cli.svc, cli.nm)
    cli.nm.on, cli.nm.cable, cli.nm.profiles[HOTSPOT][AUTO] = wifi, "10.42.0.7/24", "yes" if act == "start" else "no"
    _console(cli.svc, "192.168.1.0/24", "10.42.0.0/24")
    rc, out = cli.run("--ap", act)
    assert "address range 10.42.0.0/24 too" in out and (rc, cli.asked(), cli.nm.on) == (1, False, wifi)
    rc, _out = cli.run("--ap", act, "--yes")
    assert (rc, cli.asked(), _fresh(cli.svc)["ap_auto"]) == (0, act == "start", True)


@pytest.mark.parametrize("lets_in, asks", [(("192.168.1.0/24",), True), (("192.168.1.0/24", "192.168.7.0/24"), False)],
                         ids=["only the Wi-Fi", "the cable too"])
def test_the_command_asks_on_a_box_with_its_own_access_point_too(cli, lets_in, asks):
    _home_box(cli.nm)
    cli.nm.on, cli.nm.cable = HOME, "192.168.7.2/24"
    _console(cli.svc, *lets_in)
    rc, out = cli.run("--ap", "start")
    assert (rc, "the only network the console lets in" in out, cli.asked()) == (int(asks), asks, not asks)


@pytest.mark.parametrize("mute", ["active", "devices"])
@pytest.mark.parametrize("yes", [(), ("--yes",)], ids=["asks", "--yes"])
def test_the_command_starts_nothing_while_networkmanager_does_not_say_what_is_on(cli, mute, yes):
    _made(cli.svc, cli.nm)
    cli.nm.on, cli.nm.mute = HOME, {mute}
    rc, out = cli.run("--ap", "start", *yes)
    assert rc == 1 and "did not say which Wi-Fi is on now. Try again in a minute" in out and cli.nm.on == HOME


def _pull_the_stick(cli):
    cli.svc._system.fs.dirs["/sys/class/net"].remove(STICK)
    del cli.nm.where[STICK]


@pytest.mark.parametrize("act, pulled, asks", [("start", True, True), ("start", False, False), ("on", True, False)],
                         ids=["start, the stick is pulled", "start", "on, the stick is pulled"])
def test_the_command_asks_about_the_card_that_is_there_after_the_password(two, cli, monkeypatch, act, pulled, asks):
    """The free USB card is pulled while the first access point's password is typed: the start would take the SSH session's card."""
    cli.terminal("correct horse", "correct horse")
    typed = getpass.getpass
    monkeypatch.setattr("getpass.getpass", lambda p: (_pull_the_stick(cli) if pulled and STICK in cli.nm.where else None, typed(p))[1])
    monkeypatch.setenv("SSH_CONNECTION", "192.168.1.9 50000 192.168.1.40 22")
    rc, out = cli.run("--ap", act, answer="shack")
    assert ("ends the SSH session" in out, "cuts HomeWiFi" in out, rc) == (asks, asks, int(asks))
    assert (cli.asked(), HOTSPOT in cli.nm.profiles) == (act == "start" and not asks, not asks)


def test_the_command_starts_on_no_other_card_than_the_one_it_asked_about(two, cli, monkeypatch):
    _made(cli.svc, cli.nm)
    cli.nm.where = {CARD: HOME, STICK: ""}
    monkeypatch.setenv("SSH_CONNECTION", "10.9.9.9 50000 10.9.9.1 22")                # over an address nobody knows: it asks
    monkeypatch.setattr(cli_main, "_confirm", lambda _question: _pull_the_stick(cli) or True)
    rc, out = cli.run("--ap", "start")
    assert (rc, cli.asked(), cli.nm.where) == (1, False, {CARD: HOME}), out


def test_the_command_starts_on_the_free_card_without_a_question(two, cli):
    _made(cli.svc, cli.nm)
    cli.nm.on, cli.nm.cable, cli.nm.where[STICK] = HOME, "192.168.7.2/24", ""
    _console(cli.svc, "192.168.1.0/24")
    rc, out = cli.run("--ap", "start")
    assert (rc, "HomeWiFi" in out, cli.asked()) == (0, False, True)


@pytest.mark.parametrize("own", [True, False], ids=["lhpc-ap", "the panel's own"])
@pytest.mark.parametrize("cable, lets_in, leaves, last", [
    ("192.168.7.2/24", ("192.168.1.0/24", "192.168.7.0/24"), True, False), ("192.168.7.2/24", ("192.168.1.0/24",), True, True),
    ("", ("192.168.1.0/24",), False, False)], ids=["the cable is let in", "the cable is not let in", "no cable"])
def test_the_page_before_start_it_now_says_that_the_box_leaves_its_wifi(pc, web, csrf, own, cable, lets_in, leaves, last):
    """With a cable the box stays reachable, but not over the Wi-Fi this page may have come in on."""
    svc, nm, _ = pc
    _home_box(nm) if own else _made(svc, nm)
    nm.on, nm.cable = HOME, cable
    _console_runs_for(svc, *lets_in)
    svc._net_view_invalidate()
    c = web(service_factory=lambda: svc)
    page, _sent = _question(c, {"_csrf": csrf(c)}, "/network/ap")
    red = [" ".join(d.text.split()) for d in page.find("div", class_="depnote-bad")]
    assert any("this box leaves the Wi-Fi" in d for d in red) is (leaves or own)
    assert any("this cuts HomeWiFi, the only network the console lets in" in d for d in red) is last
    assert any("this cuts HomeWiFi, the only connection" in d for d in red) is (not cable)


@pytest.mark.parametrize("own, path", [(True, "/network/ap"), (False, "/network/ap"), (False, "/network/ap-on")],
                         ids=["start of lhpc-ap", "start of the panel's own", "the first On"])
def test_the_question_before_the_access_point_says_that_its_devices_reach_the_boxs_networks(pc, web, csrf, own, path):
    svc, nm, _ = pc
    if own:
        _home_box(nm)
        nm.on = HOME
    svc._net_view_invalidate()
    c = web(service_factory=lambda: svc)
    page, _sent = _question(c, {"_csrf": csrf(c)}, path)
    assert any("also reach the networks this box is in" in " ".join(p.text.split()) for p in page.find("p", class_="muted"))


def test_the_page_before_start_it_now_names_the_card_that_leaves_its_wifi(two):
    svc, nm, _ = two
    nm.cable = "192.168.7.2/24"
    _console(svc, "192.168.1.0/24")
    svc._net_view_invalidate()
    says = "\n".join(svc.network_ap_now().details)
    assert f"on the Wi-Fi card {CARD} this box leaves the Wi-Fi 'HomeWiFi'" in says and f"on the Wi-Fi card {CARD} this cuts HomeWiFi" in says
    free = svc.network_ap_now(card=STICK)                 # what the command uses: it offers no choice
    assert "HomeWiFi" not in "\n".join(free.details) and not free.data["warns"]
    assert "leaves" not in "\n".join(svc.network_ap_on().details) and not svc.network_ap_on().data["warns"]


@pytest.mark.parametrize("joins, cable", [("yes", ""), ("no", ""), ("yes", "192.168.7.2/24")],
                         ids=["a stored Wi-Fi", "nothing else", "a cable"])
def test_the_command_switches_off_and_asks_only_when_nothing_else_is_connected(cli, joins, cable):
    _made(cli.svc, cli.nm)
    cli.nm.profiles[HOME]["connection.autoconnect"], cli.nm.cable = joins, cable
    _console(cli.svc, "192.168.7.0/24")
    if not cable:                                                               # the stored one can be out of range
        for answer in ("", "n"):
            rc, out = cli.run("--ap", "off", answer=answer)
            assert rc == 1 and "the only way to this box" in out and not cli.asked()
    rc, out = cli.run("--ap", "off", answer="" if cable else "y")
    assert rc == 0 and "are cut off" in out and _helper(cli.svc)["ok"] and cli.nm.on != HOTSPOT
    rc, out = cli.run("--ap", "off")
    assert rc == 0 and "off already" in out and not cli.asked()


def test_the_command_switches_off_without_the_question(cli):
    _made(cli.svc, cli.nm)
    rc, out = cli.run("--ap", "off", "--yes")
    assert rc == 0 and "the only way to this box" in out and cli.asked()


def test_the_command_asks_before_only_a_network_is_left_that_the_console_does_not_let_in(cli):
    _made(cli.svc, cli.nm)
    cli.nm.cable = "192.168.7.2/24"
    _console(cli.svc, "10.42.0.0/24")
    rc, out = cli.run("--ap", "off", answer="n")
    assert rc == 1 and "does not let 192.168.7.0/24 in" in out and not cli.asked()


def test_the_command_has_nothing_to_switch_off_on_a_box_without_an_access_point(cli):
    rc, out = cli.run("--ap", "off")
    assert rc == 1 and "ERR" in out and not cli.asked()


def test_the_command_restarts_a_running_access_point_only_for_a_new_subnet(cli):
    _home_box(cli.nm)
    assert "runs already" in cli.run("--ap", "start")[1] and not cli.asked()
    config.set_network(cli.svc._paths, ap_cidr="10.43.0.0/24")
    rc, out = cli.run("--ap", "start")
    assert rc == 0 and "10.43.0.1" in out and "only way" not in out and "also reach the networks" not in out and cli.asked()


def test_the_command_asks_before_a_restart_onto_the_range_of_the_cable(cli):
    _home_box(cli.nm)
    config.set_network(cli.svc._paths, ap_cidr="10.43.0.0/24")
    cli.nm.cable = "10.43.0.7/24"
    _console(cli.svc, "10.42.0.0/24", "10.43.0.0/24")
    rc, out = cli.run("--ap", "start")
    assert "address range 10.43.0.0/24 too" in out and (rc, cli.asked()) == (1, False)


# --- the switch: on lets NetworkManager start the access point by itself ---

def _switch(svc, **over):
    return svc.network_ap_on(apply=True, **{"ssid": "", "psk": "", **over})


def _next_boot(svc, nm, monkeypatch):
    nm.restart()
    monkeypatch.setattr(lcmod, "current_boot_id", lambda: "boot-2")


def test_on_cuts_nothing_and_leaves_the_start_to_networkmanager(pc):
    svc, nm, spawned = pc
    asked = svc.network_ap_on()
    assert asked.ok and asked.data["make"] and asked.data["cuts"] == {} and "stays connected" in asked.details[0]
    res = _switch(svc, ssid="shack-pc", psk=PSK)
    assert res.ok and "when no network with Auto-join can be joined" in res.summary
    made = nm.profiles[HOTSPOT]
    assert (nm.on, made[AUTO], made[RANK], made["ipv4.addresses"]) == (HOME, "yes", "-999", "10.42.0.1/24")
    assert f"psk {PSK}\nsave persistent" in nm.secrets[HOTSPOT] and PSK not in json.dumps([nm.calls, res.summary])
    assert nm.did("up", "down") == [] and spawned == [] and not ap_network.unfinished(svc).exists()


def test_on_starts_at_once_on_a_card_without_a_network(pc):
    svc, nm, _ = pc
    nm.on = ""
    assert _switch(svc, ssid="shack-pc", psk=PSK).ok and nm.on == HOTSPOT and nm.did("up") == []


def test_on_stores_the_set_subnets_address_for_the_next_start(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.profiles[HOTSPOT][AUTO] = HOME, "no"
    _subnet(svc, "10.43.0.0/24")
    assert _switch(svc).ok and nm.profiles[HOTSPOT]["ipv4.addresses"] == "10.43.0.1/24"


@pytest.mark.parametrize("fault", ["the firewall", "the password", "its settings"])
@pytest.mark.parametrize("there", [False, True], ids=["new", "there already"])
def test_a_refused_on_leaves_it_off(two, monkeypatch, there, fault):
    svc, nm, _ = two
    if there:
        _made(svc, nm)
        nm.where = {CARD: HOME, STICK: ""}
        nm.profiles[HOTSPOT] |= {AUTO: "no", "connection.interface-name": CARD}
    if fault == "the firewall":
        monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    else:
        broken, answer = {"the password": "edit", "its settings": "modify"}[fault], nm._answer
        monkeypatch.setattr(nm, "_answer", lambda args: (4, "") if args[:2] == ["connection", broken] and AUTO in args + [AUTO] * (
            broken == "edit") else answer(args))
    res = _switch(svc, card=STICK, **({} if there else {"ssid": "shack-pc", "psk": PSK}))
    if there and fault == "the password":                                  # one that is there already has it
        assert res.ok
        return
    assert not res.ok
    assert nm.profiles.get(HOTSPOT, {AUTO: "no", "connection.interface-name": CARD}).items() >= {
        AUTO: "no", "connection.interface-name": CARD}.items()
    assert (HOTSPOT in nm.profiles) is there and nm.where[CARD] == HOME


@pytest.mark.parametrize("without_login", [["console"], []])
def test_on_opens_the_console_through_the_helper(pc, monkeypatch, without_login):
    svc, nm, _ = pc
    opened = []
    monkeypatch.setattr(svc, "_network_extend_console", lambda cidr, ip="", extra_dns=(), without_login=False, **kw:
                        opened.append((cidr, ip, without_login)) or ("applied", "", ""))
    assert _switch(svc, ssid="shack-pc", psk=PSK, allow_console=True, without_login=without_login).ok
    assert opened == []                                                                         # nginx may restart for it
    out = _helper(svc)
    assert (out["ok"], out["op"], out["console"]) == (True, "console", "applied") and opened == [("10.42.0.0/24", "10.42.0.1", without_login)]
    assert nm.on == HOME and nm.did("up") == []


def test_on_stays_on_when_the_opening_breaks_off_and_the_result_says_why(pc, monkeypatch):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "_network_extend_console", _breaks_off)
    assert _switch(svc, ssid="shack-pc", psk=PSK, allow_console=True).ok
    out = _helper(svc)
    assert (out["ok"], out["op"], out["console"]) == (True, "console", "error") and "nginx said no" in out["console_detail"]
    assert nm.on == HOME and nm.profiles[HOTSPOT][AUTO] == "yes"


def test_a_console_that_no_helper_opens_is_said_and_the_switch_stays_on(pc, monkeypatch):
    svc, nm, _ = pc
    monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda *a, **kw: None)
    res = _switch(svc, ssid="shack-pc", psk=PSK, allow_console=True)
    assert res.ok and "The console was not opened" in res.summary and nm.profiles[HOTSPOT][AUTO] == "yes"


@pytest.mark.parametrize("stick, bound, joins, rank", [
    (None, "", "yes", "-999"), (None, CARD, "yes", "-999"), (None, "", "no", "999"), (None, STICK, "yes", "999"),
    ({}, "", "yes", "999"), ({}, CARD, "yes", "-999"), ({}, STICK, "yes", "999"), ({}, CARD, "no", "999"),
    ({"state": "10 (unmanaged)"}, "", "yes", "-999")], ids=[
    "one card", "bound to it", "joined by hand", "its stick is pulled out", "a card for each", "two cards, both on one", "on the stick",
    "two cards, joined by hand", "a stick that is not managed"])
def test_the_access_point_gives_way_only_to_a_network_that_needs_its_card(pc, stick, bound, joins, rank):
    svc, nm, _ = pc
    _made(svc, nm)
    if stick is not None:
        svc._system.fs.dirs["/sys/class/net"].append(STICK)
        svc._system.fs.files[f"/sys/class/net/{STICK}/phy80211"] = ""
        nm.where[STICK], nm.stick = "", stick
    nm.profiles[HOTSPOT][RANK] = "0"
    nm.profiles[HOME] |= {"connection.interface-name": bound, AUTO: joins}
    assert svc._network_watch_tick()[0] and nm.profiles[HOTSPOT][RANK] == rank
    assert [c[2:] for c in nm.did("modify")] == [[HOTSPOT, RANK, rank]] and nm.profiles[HOME][AUTO] == joins
    nm.calls.clear()
    assert svc._network_watch_tick()[0] and nm.did("modify") == [], "nothing is written while nothing changed"


def test_the_rank_is_not_lowered_for_a_card_that_comes_late_after_a_restart(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT] |= {RANK: "-999", "connection.interface-name": CARD}
    nm.where, nm.iw = {CARD: HOTSPOT, STICK: ""}, NOBODY
    svc._paths.under("state", "network-look.json").unlink()                # nobody was on it, and no look yet
    assert _minute(svc, nm, 10) == [] and nm.profiles[HOTSPOT][RANK] == "999", "a card for each: at once"
    nm.stick = {"state": "10 (unmanaged)"}
    assert _minute(svc, nm, 20) == [] and nm.profiles[HOTSPOT][RANK] == "999"
    assert _minute(svc, nm, 91) == [HOME] and nm.profiles[HOTSPOT][RANK] == "-999", "it did not come: the network needs the card"


def test_the_rank_stays_while_networkmanager_does_not_say_who_needs_the_card(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT][RANK], nm.silent = "0", HOME
    assert svc._network_watch_tick()[0] and nm.did("modify") == []
    nm.profiles[HOTSPOT][AUTO] = "no"
    assert _switch(svc).ok and nm.profiles[HOTSPOT][RANK] == "-999", "switched on now: never in the way of a network"
    assert ap_network.ap_fallback.needs_ap_card(svc, []) is None, "no list of the networks is no answer either"


def test_a_start_that_cannot_stay_on_says_so(pc, monkeypatch):
    svc, nm, _ = pc
    assert _on(svc).ok
    monkeypatch.setattr(ap_network.ap_fallback, "arm", lambda svc, uuid, address: "NetworkManager did not store it")
    out = _helper(svc)
    assert out["ok"] and "does not start by itself: NetworkManager did not store it" in out["note"]


def test_off_while_it_waits_cuts_nothing_and_its_firewall_rules_follow_the_switch(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    asked = svc.network_ap_off()
    assert asked.data["runs"] is False and not asked.data.get("done") and "cut off" not in "\n".join(asked.details)
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    assert nm.did("down") == [] and nm.profiles[HOTSPOT][AUTO] == "no" and nm.on == HOME
    assert not svc.config().firewall.ap_enabled
    assert svc._network_watch_tick()[0] and nm.profiles[HOTSPOT][AUTO] == "no"
    assert svc.network_ap_off(apply=True).data["done"]
    svc._safe_unlink(svc._net_pending_path())
    monkeypatch.setattr(svc, "_fw_integration_present", lambda: True)
    assert _switch(svc).ok and svc.config().firewall.ap_enabled and nm.on == HOME       # before NetworkManager may start it


@pytest.mark.parametrize("state, home, rules, address, later", [
    ("waits", False, "", "10.43.0.1/24", "10.43.0.1/24"), ("waits", True, "", "10.43.0.1/24", "10.43.0.1/24"),
    ("off", True, "", "10.43.0.1/24", "10.43.0.1/24"), ("off", False, "", "10.42.0.1/24", "10.42.0.1/24"),
    ("waits", False, "10.42.0.0/24", "10.42.0.1/24", "10.43.0.1/24"), ("waits", False, "192.168.50.0/24", "10.42.0.1/24", "10.42.0.1/24"),
    ("runs", False, "", "10.43.0.1/24", "10.43.0.1/24"), ("runs", True, "", "10.43.0.1/24", "10.43.0.1/24"),
    ("runs", True, "10.42.0.0/24", "10.42.0.1/24", "10.43.0.1/24"), ("runs", False, "192.168.50.0/24", "10.42.0.1/24", "10.42.0.1/24")],
    ids=["waits", "the box's own waits", "the box's own is back after a restart", "off", "waits, rules not live yet",
         "waits, rules for another subnet", "runs", "the box's own runs", "the box's own runs, rules not live yet",
         "runs, rules for another subnet"])
def test_a_new_subnet_reaches_an_access_point_that_networkmanager_starts_by_itself(pc, monkeypatch, state, home, rules, address, later):
    svc, nm, _ = pc
    _made(svc, nm)
    if home:
        _home_box(nm)
        svc._net_cap_cache = None
    nm.on, nm.profiles[HOTSPOT][AUTO] = HOTSPOT if state == "runs" else HOME, "no" if state == "off" else "yes"
    live = [rules]
    if rules:
        assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr=rules).ok
        monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
        monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: cidr in live)
    res = svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM)
    assert res.ok and nm.profiles[HOTSPOT]["ipv4.addresses"] == address
    if state == "runs":                                     # it keeps its own until it is started again, however it ends
        assert "stays on 10.42.0.0/24 until you restart" in res.summary and svc.network_view()["ap_restart"] and nm.did("up") == []
        nm.on = HOME
    else:
        assert ("at its next start" if address == "10.43.0.1/24" else "rules for it are live" if rules else
                "switch the access point on") in res.summary
    live[:] = [svc.config().firewall.ap_cidr]               # the firewall is applied: the minute watch brings the subnet
    assert nm.on == HOME and svc._network_watch_tick()[0] and nm.profiles[HOTSPOT]["ipv4.addresses"] == later
    nm.calls.clear()
    assert svc._network_watch_tick()[0] and nm.did("modify") == []                          # nothing is written again each minute


@pytest.mark.parametrize("state", ["runs", "waits", "off"])
@pytest.mark.parametrize("home", [False, True], ids=["the panel's", "the box's own"])
def test_an_access_point_never_starts_by_itself_where_the_console_does_not_answer(pc, home, state):
    svc, nm, _ = pc
    _made(svc, nm)
    if home:
        _home_box(nm)
        svc._net_cap_cache = None
    nm.on, nm.profiles[HOTSPOT][AUTO] = HOTSPOT if state == "runs" else HOME, "no" if state == "off" else "yes"
    _console_runs_for(svc, "10.42.0.0/24", "192.168.1.0/24")
    res = svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM)
    assert not res.ok and "add 10.43.0.0/24 to its Allowed CIDRs and keep 10.42.0.0/24" in res.summary
    if state == "off":
        nm.on = HOME
        assert _switch(svc).ok
    assert svc._network_watch_tick()[0] and ap_network.console_open_to(svc, nm.profiles[HOTSPOT]["ipv4.addresses"])
    _console_runs_for(svc, "10.42.0.0/24", "10.43.0.0/24", "192.168.1.0/24")
    assert svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM).ok


def test_the_minute_watch_leaves_a_subnet_that_the_console_does_not_answer_on(pc, monkeypatch):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on = HOME
    _console_runs_for(svc, "10.42.0.0/24")
    config.set_network(svc._paths, ap_cidr="10.43.0.0/24")                                   # as by hand, past the panel
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.43.0.0/24").ok
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: True)
    assert svc._network_watch_tick()[0] and nm.profiles[HOTSPOT]["ipv4.addresses"] == "10.42.0.1/24"
    _console_runs_for(svc, "10.42.0.0/24", "10.43.0.0/24")
    assert svc._network_watch_tick()[0] and nm.profiles[HOTSPOT]["ipv4.addresses"] == "10.43.0.1/24"


def test_the_minute_watch_leaves_an_address_set_by_hand_where_no_firewall_waits(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.profiles[HOTSPOT]["ipv4.addresses"] = HOME, "192.168.50.1/24"
    assert svc._network_watch_tick()[0] and nm.profiles[HOTSPOT]["ipv4.addresses"] == "192.168.50.1/24"


def test_a_bad_stored_subnet_does_not_stop_the_look(pc, monkeypatch):
    svc, nm, _ = pc
    _away(svc, nm, "ok")
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    (svc._paths.runtime_root / "config" / "local.toml").write_text('[network]\nap_cidr = "8.8.8.0/24"\n', encoding="utf-8")
    svc._invalidate_config()
    svc._system.fs.files["/proc/uptime"] = "701 0.0\n"
    assert "network.ap_cidr" in svc._network_watch_tick()[1] and nm.on == HOME


@pytest.mark.parametrize("starts", [True, False], ids=["it starts meanwhile", "it keeps waiting"])
def test_off_ends_an_access_point_that_starts_by_itself_just_before_auto_start_is_off(pc, monkeypatch, starts):
    svc, nm, _ = pc
    _made(svc, nm)
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    nm.on, nm.profiles[HOTSPOT][AUTO], svc._net_cap_cache = HOME, "yes", None
    assert svc.network_ap_off(apply=True).ok
    answer = nm._answer

    def meanwhile(args):
        if starts and args[:2] == ["connection", "modify"] and args[-2:] == [AUTO, "no"]:
            nm.on = HOTSPOT
        return answer(args)
    monkeypatch.setattr(nm, "_answer", meanwhile)
    assert _helper(svc)["ok"] and nm.on == HOME and _rules(svc)[0] is False and len(nm.did("down")) == starts


def test_off_takes_the_firewall_rules_of_a_new_subnet_that_waits_for_a_restart(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    assert "until you restart" in svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM).summary
    assert svc.config().firewall.ap_cidr == "10.43.0.0/24" and svc.network_view()["ap_restart"]
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"] and not svc.config().firewall.ap_enabled


@pytest.mark.parametrize("saved_meanwhile", [False, True])
@pytest.mark.parametrize("runs", [True, False], ids=["running", "waiting"])
def test_the_boxs_own_access_point_is_off_until_the_next_restart(pc, monkeypatch, runs, saved_meanwhile):
    svc, nm, _ = pc
    _home_box(nm)
    nm.profiles[HOTSPOT][AUTO] = "yes"
    nm.on = HOTSPOT if runs else HOME
    assert svc.firewall_configure(ap_enabled=True, ap_interface=CARD, ap_cidr="10.42.0.0/24").ok
    assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
    assert nm.profiles[HOTSPOT][AUTO] == "no" and nm.on != HOTSPOT and svc.config().firewall.ap_enabled
    if saved_meanwhile:                                                    # writes the whole profile to the disk, "no" too
        nm.run(["nmcli", "connection", "modify", HOTSPOT, "ipv4.addresses", "10.43.0.1/24"])
    again = ControllerService(system=svc._system, paths=svc._paths)        # LHPC restarts, by an update for example
    assert again._network_watch_tick()[0] and nm.profiles[HOTSPOT][AUTO] == "no"
    _next_boot(svc, nm, monkeypatch)
    assert nm.profiles[HOTSPOT][AUTO] == ("no" if saved_meanwhile else "yes")
    assert again._network_watch_tick()[0] and nm.profiles[HOTSPOT][AUTO] == "yes"


@pytest.mark.parametrize("fault", ["not recorded", "not stored", "not stopped"])
def test_an_off_that_did_not_work_says_so(pc, monkeypatch, fault):
    svc, nm, _ = pc
    _home_box(nm)
    nm.profiles[HOTSPOT][AUTO] = "yes"
    assert svc.network_ap_off(apply=True).ok
    if fault == "not recorded":
        write, mark = runtime_fs.atomic_write, svc._paths.under("state", "network-ap-off")

        def full(paths, path, *args):
            if path == mark:
                raise OSError("no space left")
            return write(paths, path, *args)
        monkeypatch.setattr(runtime_fs, "atomic_write", full)
    elif fault == "not stored":
        nm.stuck = True
    else:
        answer = nm._answer
        monkeypatch.setattr(nm, "_answer", lambda args: (4, "") if "down" in args else answer(args))
    out = _helper(svc)
    assert not out["ok"] and nm.on == HOTSPOT
    assert ("could not be switched off" if fault == "not stopped" else "was not switched off") in out["error"] and "by itself" not in out["error"]


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("before", ["yes", "no"])
def test_an_off_that_only_took_auto_start_says_that_it_did(pc, monkeypatch, before, remove):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.profiles[HOTSPOT][AUTO] = HOTSPOT, before
    assert svc.network_ap_off(remove=remove, apply=True).ok
    answer = nm._answer
    monkeypatch.setattr(nm, "_answer", lambda args: (4, "") if {"down", "delete"} & set(args) else answer(args))
    out = _helper(svc)
    assert not out["ok"] and nm.on == HOTSPOT and nm.profiles[HOTSPOT][AUTO] == (before if remove else "no")
    assert ("does not start by itself" in out["error"]) is not remove


def test_the_command_switches_on_without_a_question_and_starts_only_when_told(cli):
    _made(cli.svc, cli.nm)
    cli.nm.on, cli.nm.profiles[HOTSPOT][AUTO] = HOME, "no"
    assert "Access point: off" in cli.run()[1]
    rc, out = cli.run("--ap", "on")
    assert rc == 0 and "starts by itself when no network" in out and cli.nm.on == HOME and not cli.asked()
    assert "waiting: it starts when no network" in cli.run()[1]
    rc, out = cli.run("--ap", "on")
    assert rc == 0 and "on already and waits" in out and "--ap start" in out
    rc, out = cli.run("--ap", "off")
    assert rc == 0 and cli.asked() and _helper(cli.svc)["ok"] and cli.nm.profiles[HOTSPOT][AUTO] == "no"


@pytest.mark.parametrize("change", [_switch, _again], ids=["on", "start"])
def test_a_refused_move_to_a_free_card_never_starts_there(two, monkeypatch, change):
    """NetworkManager starts what is switched on as soon as its card is free, so before the gates have let it."""
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.where = CARD, {CARD: HOME, STICK: ""}
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    assert not change(svc, card=STICK).ok and nm.where == {CARD: HOME, STICK: ""}
    assert (nm.profiles[HOTSPOT]["connection.interface-name"], nm.profiles[HOTSPOT][AUTO]) == (CARD, "yes")


# --- the look: a card that runs the access point sees no other network ---

def _minute(svc, nm, at=None):
    """One pass of the minute watch, at this uptime: the profiles it started."""
    if at is not None:
        svc._system.fs.files["/proc/uptime"] = f"{at} 0.0\n"
    nm.calls.clear()
    assert svc._network_watch_tick()[0]
    return [c[2] for c in nm.did("up")]


def _away(svc, nm, *ups):
    """The access point runs since uptime 100, nobody is on it, and the next starts end like this."""
    _made(svc, nm)
    nm.iw, nm.ups = NOBODY, list(ups)


@pytest.mark.parametrize("case, takes", [("", True), ("an address", False), ("a cable", False), ("not told", False), ("off", False),
                                         ("a late address", False), ("still joining", False)])  # "not told": asked again a minute later
def test_a_wifi_without_an_ipv4_address_gives_the_card_back_in_the_minute_watch(pc, case, takes):
    """Whoever joined it: NetworkManager after a restart, a look or a join whose last answer did not come."""
    svc, nm, _ = pc
    _made(svc, nm)
    svc._paths.under("state", "network-look.json").unlink()     # as after a restart: nobody was on it, and no look yet
    nm.on, nm.iw, nm.address = HOME, NOBODY, case == "an address"
    nm.profiles[HOTSPOT][AUTO] = "no" if case == "off" else "yes"
    nm.cable = "192.168.5.5/24" if case == "a cable" else ""
    nm.state = "70 (connecting)" if case == "still joining" else nm.state
    real, late = svc._system.runner.run, ap_fallback.time.monotonic() + 44     # it waits 45 s

    def run(argv, timeout=None, **kw):
        nm.address = nm.address or case == "a late address" and ap_fallback.time.monotonic() >= late
        return (nm._res(1, "") if case == "not told" and argv[0] == "ip" else real(argv, timeout, **kw))
    svc._system.runner.run = run
    assert _minute(svc, nm, 100) == [HOTSPOT] * takes and nm.on == (HOTSPOT if takes else HOME)
    assert _minute(svc, nm, 159) == [], "the next look is ten minutes later"
    nm.on, nm.address = HOME, nm.address and not takes      # the access point went off again
    assert _minute(svc, nm, 160) == [] and _minute(svc, nm, 701) == [HOTSPOT] * takes


@pytest.mark.parametrize("case, takes", [("", True), ("a cable", True), ("off", False), ("no radio", False), ("not told", False),
                                         ("HomeWiFi comes", False), ("HomeWiFi is on its way", False)])
def test_an_access_point_that_is_on_starts_in_the_minute_watch_while_its_card_is_free(pc, case, takes):
    """NetworkManager starts no profile again that Off has ended, also after On, until the box restarts."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.on, nm.iw, nm.profiles[HOTSPOT][AUTO] = "", NOBODY, "no" if case == "off" else "yes"
    nm.cable = "192.168.5.5/24" if case == "a cable" else ""
    nm.state = "20 (unavailable)" if case == "no radio" else "30 (disconnected)"
    real, late = svc._system.runner.run, ap_fallback.time.monotonic() + 30

    def run(argv, timeout=None, **kw):
        if ap_fallback.time.monotonic() >= late and nm.on == "":
            nm.on, nm.address = HOME if "HomeWiFi" in case else "", case == "HomeWiFi comes"
            nm.mute = {"active"} if case == "not told" else set()
        return real(argv, timeout, **kw)
    svc._system.runner.run = run
    assert _minute(svc, nm, 100) == [HOTSPOT] * takes and nm.on == (HOTSPOT if takes else HOME if "HomeWiFi" in case else "")


def test_on_after_off_brings_the_access_point_back_each_time(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    nm.iw = NOBODY
    for at in (100, 220):                                   # the second one within the ten minutes of the first
        nm.on = HOTSPOT
        assert svc.network_ap_off(apply=True).ok and _helper(svc)["ok"]
        nm.on, nm.state = "", "30 (disconnected)"           # no network is in range
        assert _minute(svc, nm, at) == [] and svc.network_ap_on(apply=True).ok
        assert _minute(svc, nm, at + 60) == [HOTSPOT] and nm.on == HOTSPOT
    nm.on, nm.state = "", "30 (disconnected)"
    assert _minute(svc, nm, 340) == [], "one that goes off by itself is not started each minute"


def test_the_box_looks_every_ten_minutes_and_ten_minutes_after_the_last_device(pc):
    svc, nm, _ = pc
    _away(svc, nm, "fails", "fails", "ok")
    assert [at for at in (160, 699, 701, 760, 1300, 1302) if _minute(svc, nm, at)] == [701, 1302]      # started by hand at 100
    nm.iw = SOMEBODY
    assert _minute(svc, nm, 1500) == []
    nm.iw = NOBODY
    assert [at for at in (1560, 1903, 2159, 2161) if _minute(svc, nm, at)] == [2161] and nm.on == HOME      # gone at 1560


@pytest.mark.parametrize("auto", ["yes", "no"], ids=["a network to look for", "none"])
def test_a_device_on_the_access_point_is_not_written_down_every_minute(pc, monkeypatch, auto):
    svc, nm, _ = pc
    _away(svc, nm)
    nm.profiles[HOME][AUTO], seen, write = auto, [], runtime_fs.atomic_write
    monkeypatch.setattr(runtime_fs, "atomic_write", lambda paths, target, *a, **kw: (
        seen.append(at) if target.name == "network-look.json" else None, write(paths, target, *a, **kw))[1])
    for at in range(860, 1220, 60):                                        # it stays for four minutes
        nm.iw = SOMEBODY if at < 1100 else NOBODY
        assert _minute(svc, nm, at) == []
    assert seen == [860, 1100]


@pytest.mark.parametrize("before", ["no Auto-join", "NetworkManager does not say"])
def test_the_ten_minutes_count_a_device_that_was_there_before_a_network_could_be_looked_for(pc, before):
    svc, nm, _ = pc
    _away(svc, nm)
    nm.iw = SOMEBODY
    if before == "no Auto-join":
        nm.profiles[HOME][AUTO] = "no"
    else:
        nm.silent = HOME
    assert _minute(svc, nm, 860) == []
    nm.iw, nm.silent, nm.profiles[HOME][AUTO] = NOBODY, "", "yes"          # it leaves, and there is a network to look for
    assert [at for at in (920, 980, 1500, 1521) if _minute(svc, nm, at)] == [1521]


@pytest.mark.parametrize("what", ["nothing", "a device", "iw does not say", "a cable", "no Auto-join", "it does not run",
                                  "NetworkManager does not say"])
def test_one_thing_in_the_way_is_enough_for_no_look(pc, what):
    svc, nm, _ = pc
    _away(svc, nm)
    if what in ("a device", "iw does not say"):
        nm.iw = SOMEBODY if what == "a device" else (1, "")
    elif what == "a cable":
        nm.cable = "192.168.7.2/24"
    elif what == "no Auto-join":
        nm.profiles[HOME][AUTO] = "no"
    elif what == "it does not run":
        nm.on = ""
    elif what != "nothing":
        nm.silent = HOME
    assert _minute(svc, nm, 800) == ([HOME] if what == "nothing" else [])


@pytest.mark.parametrize("ups, started, ends_on", [
    (["ok"], [HOME], HOME), (["fails"], [HOME], CLUB),
    (["hangs"], [HOME, CLUB], CLUB),
    (["hangs", "hangs"], [HOME, CLUB, HOTSPOT], HOTSPOT)],
    ids=["joined", "NetworkManager takes the second", "no address", "none gives an address"])
def test_after_a_failed_try_networkmanager_chooses_and_only_when_it_finds_nothing_the_next_one_is_tried(pc, ups, started, ends_on):
    svc, nm, _ = pc
    _away(svc, nm, *ups)
    nm.profiles[HOME][USED] = "20"
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes", USED: "10"}
    assert _minute(svc, nm, 800) == started and nm.on == ends_on


@pytest.mark.parametrize("flags, looks", [("0", True), ("1", True), ("2", False), ("4", False)],
                         ids=["stored", "in a keyring", "asked at every join", "not required"])
def test_a_look_is_not_for_a_network_that_asks_for_its_password_at_every_join(pc, flags, looks):
    svc, nm, _ = pc
    _away(svc, nm)
    nm.profiles[HOME][FLAGS] = flags
    assert svc.network_look_now(ask=True).ok is looks
    assert _minute(svc, nm, 800) == [HOME] * looks


@pytest.mark.parametrize("home, club, first", [(("0", "10"), ("0", "20"), CLUB), (("0", "20"), ("0", "10"), HOME),
                                               (("10", "10"), ("0", "20"), HOME)], ids=["last used", "last used too", "rank first"])
def test_a_look_starts_with_the_highest_rank_then_the_one_used_last(pc, home, club, first):
    svc, nm, _ = pc
    _away(svc, nm)
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes"}
    for uuid, (rank, used) in ((HOME, home), (CLUB, club)):
        nm.profiles[uuid] |= {RANK: rank, USED: used}
    assert _minute(svc, nm, 800) == [first]


@pytest.mark.parametrize("record", [
    {"boot_id": "boot-0", "seen": 700.0, "looked": 700.0}, {"boot_id": "boot-1", "seen": 9000.0, "looked": 9000.0},
    {"boot_id": "boot-1", "seen": "soon"}, None], ids=["another boot", "still to come", "damaged", "none"])
def test_a_time_that_says_nothing_about_this_boot_delays_no_look(pc, record):
    svc, nm, _ = pc
    _away(svc, nm)
    path = svc._paths.runtime_root / "state/network-look.json"
    path.unlink() if record is None else path.write_text(json.dumps(record))
    assert _minute(svc, nm, 800) == [HOME]


@pytest.mark.parametrize("ups, joined, ends_on", [("ok", "HomeWiFi", HOME), ("fails", "", HOTSPOT)], ids=["in range", "away"])
def test_look_now_does_not_wait_for_the_devices_on_the_access_point(pc, ups, joined, ends_on):
    svc, nm, _ = pc
    _away(svc, nm, ups)
    nm.iw = SOMEBODY
    asked = svc.network_look_now(ask=True)
    assert asked.data["ask"] and "HomeWiFi" in "".join(asked.details) and not svc._net_pending_path().exists()
    res = svc.network_look_now()
    assert res.ok and "HomeWiFi" in res.summary and nm.did("up") == []             # its answer goes out first
    out = _helper(svc)
    assert (out["ok"], out["op"], out["ssid"]) == (True, "look", joined) and nm.on == ends_on


@pytest.mark.parametrize("mode, looks", [("", True), ("infrastructure", True), ("ap", False), ("adhoc", False), ("mesh", False)])
def test_a_look_is_for_networks_to_join_and_not_for_another_access_point_of_the_box(pc, mode, looks):
    svc, nm, _ = pc
    _away(svc, nm)
    nm.profiles[HOME]["802-11-wireless.mode"] = mode
    assert svc.network_look_now(ask=True).ok is looks
    assert _minute(svc, nm, 800) == [HOME] * looks and nm.profiles[HOTSPOT][RANK] == ("-999" if looks else "999")


def test_with_two_cards_a_look_is_for_a_network_bound_to_a_cards_address(two):
    svc, nm, _ = two
    _away(svc, nm)
    nm.where, nm.profiles[HOTSPOT]["connection.interface-name"] = {CARD: HOTSPOT, STICK: ""}, CARD
    nm.profiles[HOME]["802-11-wireless.mac-address"] = "02:00:00:00:00:01"
    assert _minute(svc, nm, 800) == [HOME] and nm.profiles[HOTSPOT][RANK] == "-999"


def test_a_look_takes_an_answer_with_fields_missing(pc, monkeypatch):
    svc, nm, _ = pc
    _away(svc, nm)
    answer = nm._answer
    monkeypatch.setattr(nm, "_answer", lambda args: (0, "\n".join(f"connection.uuid:{u}\n" for u in args[5:]))
                        if args[:2] == ["-t", "-f"] and args[2].startswith("connection.uuid,connection.interface-name,") else answer(args))
    assert _minute(svc, nm, 800) == [HOME]


def test_a_look_by_hand_puts_the_next_one_off_by_ten_minutes(pc):
    svc, nm, _ = pc
    _away(svc, nm, *["fails"] * 4)
    svc._system.fs.files["/proc/uptime"] = "800 0.0\n"
    assert svc.network_look_now().ok and _helper(svc)["ok"]
    svc._safe_unlink(svc._net_pending_path())
    assert [at for at in (1390, 1402) if _minute(svc, nm, at)] == [1402]


def test_a_look_after_which_the_access_point_does_not_start_says_so(pc):
    svc, nm, _ = pc
    _away(svc, nm, "hangs", "hangs")                                              # the network gives no address, then the card is stuck
    assert svc.network_look_now().ok
    out = _helper(svc)
    assert not out["ok"] and "did not start again" in out["error"]


@pytest.mark.parametrize("bound, needed", [("", False), (STICK, True)], ids=["free for the other card", "bound to the access point's"])
def test_with_two_cards_the_page_offers_a_look_only_for_a_network_that_needs_the_access_points_card(two, bound, needed):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOTSPOT] |= {"connection.interface-name": STICK, AUTO: "yes"}
    nm.profiles[HOME] |= {"connection.interface-name": bound, AUTO: "yes"}
    nm.where = {CARD: "", STICK: HOTSPOT}
    view, asked = _fresh(svc), svc.network_look_now(ask=True)
    assert view["mode"] == "ap" and [c["name"] for c in view["looks"]] == ["HomeWiFi"] * needed
    assert asked.ok is needed and ("Nothing to look for" in asked.summary) is not needed


def test_the_looks_question_does_not_promise_the_console_there(pc):
    svc, nm, _ = pc
    _away(svc, nm)
    asked = "\n".join(svc.network_look_now(ask=True).details)
    assert "answers only if its settings let that network in" in asked and "for each network" not in asked


@pytest.mark.parametrize("what, says", [("it does not run", "looks by itself"), ("no Auto-join", "no network with Auto-join"),
                                        ("NetworkManager does not say", "does not describe them"), ("no helper", "no pid"),
                                        ("not allowed", "not available on this box")])
def test_look_now_says_why_there_is_nothing_to_do(pc, monkeypatch, what, says):
    svc, nm, _ = pc
    _away(svc, nm)
    if what == "it does not run":
        nm.on = HOME
    elif what == "no Auto-join":
        nm.profiles[HOME][AUTO] = "no"
    elif what == "no helper":
        monkeypatch.setattr(lcmod.Lifecycle, "_real_spawn", lambda *a, **kw: None)
    elif what == "not allowed":
        nm.allowed, svc._net_auth_cache = "auth", None
    else:
        nm.silent = HOME
    res = svc.network_look_now()
    assert not res.ok and says in res.summary and nm.did("up") == []


ON_THE_PAGE = {
    "scan": lambda svc: svc.network_scan(),
    "connect": lambda svc: svc.network_connect(ssid="Club", psk=PSK, apply=True),
    "autojoin": lambda svc: svc.network_autojoin(HOME, False),
    "password": lambda svc: svc.network_password(HOME, PSK),
    "forget": lambda svc: svc.network_forget(HOME),
    "look": lambda svc: svc.network_look_now(),
    "ap": lambda svc: svc.network_ap_now(apply=True),
    "ap-on": lambda svc: svc.network_ap_on(apply=True),
    "ap-cidr": lambda svc: svc.network_set_ap_cidr("192.168.77.0/24", ap_network.AP_CIDR_CONFIRM),
    "ap-off": lambda svc: svc.network_ap_off(apply=True),
    "ap-remove": lambda svc: svc.network_ap_off(remove=True, apply=True)}


@pytest.mark.parametrize("op", ON_THE_PAGE)
def test_no_action_of_the_page_asks_networkmanager_for_a_change_without_the_permission(pc, op):
    svc, nm, spawned = pc
    _away(svc, nm)
    assert ap_switch.actions(svc) == set(ON_THE_PAGE)
    nm.allowed, svc._net_auth_cache = "auth", None
    nm.calls.clear()
    spawned.clear()
    res = ON_THE_PAGE[op](svc)
    assert not res.ok and ("not available on this box" in res.summary or "does not authorize" in res.summary)
    assert [c for c in nm.calls if c[0] not in ("-t", "-g") or "--rescan" in c] == [] and spawned == []     # only questions


@pytest.mark.parametrize("what", ["the network is forgotten", "the access point ended"])
def test_a_look_that_changes_overtook_does_nothing(pc, what):
    svc, nm, _ = pc
    _away(svc, nm)
    assert svc.network_look_now().ok
    if what == "the access point ended":
        nm.on = HOME
    else:
        del nm.profiles[HOME]
    on = nm.on
    assert "changed meanwhile" in _helper(svc)["error"] and nm.did("up") == [] and nm.on == on


def test_a_join_that_worked_switches_auto_join_on_also_on_a_box_with_its_own_access_point(pc):
    svc, nm, _ = pc
    _home_box(nm)
    assert nm.profiles[HOME][AUTO] == "no"
    assert svc.network_connect(uuid=HOME, allow_console=False, apply=True).ok and _helper(svc)["ok"]
    assert nm.on == HOME and nm.profiles[HOME][AUTO] == "yes"


@pytest.mark.parametrize("first_try, ends_on", [("later", HOME), ("fails", HOTSPOT)], ids=["joined after all", "back on the access point"])
def test_a_network_that_networkmanager_joins_after_a_failed_try_is_joined_and_opened(pc, monkeypatch, first_try, ends_on):
    svc, nm, _ = pc
    monkeypatch.setattr(svc, "webserver_apply", lambda: ActionResult(True, "applied"))
    _made(svc, nm)
    nginx_fixture.console_open(svc, "10.42.0.0/24")
    nm.ups = [first_try]
    assert svc.network_connect(uuid=HOME, allow_console=True, apply=True).ok
    out = _helper(svc)
    svc._invalidate_config()
    joined = ends_on == HOME
    assert nm.on == ends_on and out["ok"] is joined and ("activation failed" in out.get("error", "")) is not joined, out
    assert ("192.168.1.0/24" in svc.config().webserver.allowed_cidrs) is joined


def test_off_names_the_network_of_the_freed_card_in_both_lines(two):
    svc, nm, _ = two
    _made(svc, nm)
    nm.profiles[HOME][AUTO] = "no"
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes", "connection.interface-name": CARD}
    nm.where = {CARD: HOTSPOT, STICK: ""}
    _fresh(svc)
    lines = [line for line in svc.network_ap_off().details if "Club" in line and "in range" in line]
    assert [line.split("]")[0].strip() for line in lines] == ["[then", "[warn"]


@pytest.mark.parametrize("card, field, named", [(STICK, True, False), (STICK, False, True), ("", True, True), (CARD, True, True)],
                         ids=["bound to the busy card", "bound to the free card", "bound to none", "bound to the card that gets free"])
@pytest.mark.parametrize("off", [False, True], ids=["forget", "off"])
def test_a_network_bound_to_a_card_in_use_is_not_promised(two, card, field, named, off):
    svc, nm, _ = two
    _made(svc, nm)
    other = "44444444-4444-4444-4444-444444444444"
    nm.profiles[HOME][AUTO] = "no"
    nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes", **({"connection.interface-name": card} if card else {})}
    if field:
        nm.profiles[other] = {"connection.id": "Field", AUTO: "no", "connection.interface-name": STICK}
    nm.where = {CARD: HOTSPOT if off else HOME, STICK: other if field else ""}
    if field:
        nm.stick = {"state": "100 (connected)"}
    _fresh(svc)
    asked = svc.network_ap_off() if off else svc.network_forget(HOME, ask=True)
    assert asked.ok and asked.details
    assert any("Club" in line and "in range" in line for line in asked.details) is named, asked.details


@pytest.mark.parametrize("ap_comes", [True, False], ids=["the access point is back", "nothing starts"])
def test_a_look_that_loses_the_access_point_says_so(pc, ap_comes):
    svc, nm, _ = pc
    _away(svc, nm, "hangs", "ok" if ap_comes else "hangs")       # the network gives no address; then the card is stuck or not
    svc._system.fs.files["/proc/uptime"] = "701 0.0\n"
    ok, said = svc._network_watch_tick()
    assert ok and "no network could be joined" in said and ("did not start again" in said) is not ap_comes, said


@pytest.mark.parametrize("ups, case, ends_on, says", [
    (["no address"], "", HOTSPOT, "no network could be joined"),
    (["no address", "ok"], "Club too", CLUB, "joined 'Club'"),
    (["fails", "no address"], "Club too", HOTSPOT, "no network could be joined"),
    (["no address", "fails"], "", HOME, "the access point did not start again"),
    (["no address"], "after a while", HOME, "joined 'HomeWiFi'"),
    (["no address"], "not told", HOTSPOT, "no network could be joined"),
    (["no address"], "not told at last", HOTSPOT, "no network could be joined")],
    ids=["one network", "the next one has one", "the one NetworkManager chose", "no access point either", "a late one", "not told", "not told at last"])
def test_a_look_does_not_stay_in_a_network_without_an_ipv4_address(pc, ups, case, ends_on, says):
    """NetworkManager calls a network with IPv6 alone connected; LHPC opens to IPv4 networks only."""
    svc, nm, _ = pc
    _away(svc, nm, *ups)
    if case == "Club too":
        nm.profiles[CLUB] = {"connection.id": "Club", AUTO: "yes"}
    real, asked = nm.run, []

    def run(argv, timeout=None, **kw):
        if argv[0] == "ip" and nm.on == HOME:
            asked.append(ap_fallback.time.monotonic())
            if case == "not told" or case == "not told at last" and asked[-1] - asked[0] >= ap_fallback.SETTLE_S - 2:
                return nm._res(8, "")
            nm.address = case == "after a while" and asked[-1] - asked[0] > 20
        elif argv[0] == "ip" and nm.on == CLUB and ups[0] == "fails":
            nm.address = False
        return real(argv, timeout=timeout, **kw)
    svc._system.runner.run = run
    svc._system.fs.files["/proc/uptime"] = "701 0.0\n"
    ok, said = svc._network_watch_tick()
    assert ok and says in said and nm.on == ends_on, said


def test_remove_says_when_its_own_range_stays(pc):
    svc, nm, _ = pc
    _made(svc, nm)
    said = "\n".join(svc.network_ap_off(remove=True).details)
    assert "its own while another connection of the box is in that network" in said


@pytest.mark.parametrize("rec, op", [
    ({"ok": False, "uuid": HOTSPOT, "console": "off", "error": "activation failed"}, "ap"),
    ({"ok": True, "uuid": HOTSPOT, "console": "off", "ssid": "lhpc-ap"}, "ap"),
    ({"ok": False, "uuid": HOME, "console": "off", "error": "activation failed"}, None)],
    ids=["a failed start", "a start", "a failed join"])
def test_what_an_older_lhpc_did_last_is_told_by_the_profiles_id(pc, rec, op):
    svc, nm, _ = pc
    _home_box(nm)
    svc._net_outcome_path().write_text(json.dumps(rec))                        # 0.17.5 and older wrote no "op"
    assert _fresh(svc)["outcome"].get("op") == op


@pytest.mark.parametrize("other", [True, False], ids=["described", "not described"])
@pytest.mark.parametrize("where", ["off", "no way in", "join"])
def test_a_network_that_is_not_described_counts_before_one_that_needs_a_login(pc, monkeypatch, where, other):
    """HOME is in a keyring; nmcli stops before the other network with Auto-join when `other` is not described."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOME] |= {AUTO: "yes", FLAGS: "1", "802-11-wireless-security.key-mgmt": "wpa-psk"}
    nm.profiles[CLUB] = {**nm.profiles[HOME], "connection.id": "Camp"}
    answer = nm._answer
    if not other:
        monkeypatch.setattr(nm, "_answer", lambda args: (10, answer([*args[:5], HOME])[1]) if args[:2] == ["-t", "-f"]
                            and args[2].startswith("connection.uuid,connection.permissions,") else answer(args))
    if where == "off":
        _fresh(svc)
        said = _loses_the_box(svc)
    elif where == "no way in":
        said = _no_way_in_without_it(_fresh(svc))
    else:
        nm.on, nm.profiles[HOTSPOT][AUTO] = HOME, "no"
        _fresh(svc)
        said = " ".join(ap_switch.join_details(svc, "New", True, "", svc._nm_active(), CARD))
    assert ("somebody is logged in" in said, "does not tell" in said) == (other, not other), said


def test_the_boxs_own_access_point_that_names_no_card_starts_on_the_one_there_is(pc):
    """On a box whose Wi-Fi card is not wlan0."""
    svc, nm, _ = pc
    _home_box(nm)
    nm.profiles[HOTSPOT]["connection.interface-name"], nm.on = "", HOME
    assert _fresh(svc)["card"] == CARD and svc.network_ap_now(apply=True, allow_console=False).ok
    assert _helper(svc)["ok"] and nm.did("up") == [["connection", "up", HOTSPOT, "ifname", CARD]]


def test_a_start_that_is_refused_leaves_the_wifi_alone(pc, monkeypatch):
    """Nothing was ended, so nothing is joined again, also when NetworkManager does not answer that question either."""
    svc, nm, _ = pc
    _made(svc, nm)
    nm.profiles[HOTSPOT][AUTO], nm.on = "no", HOME
    assert svc.network_ap_now(apply=True, allow_console=False).ok
    run, silent, asked = svc._system.runner.run, [], []
    monkeypatch.setattr(ap_network, "_refusal_now", lambda *_a: silent.append(True))

    def quiet(argv, timeout=None, **kw):
        if argv[-1] == "--active" and silent:
            asked.append(1)
            return run(argv, timeout, **kw) if len(asked) == 2 else nm._res(8, "")
        return run(argv, timeout, **kw)
    svc._system.runner.run = quiet
    out = _helper(svc)
    assert not out["ok"] and nm.did("up") == [] and "HomeWiFi" not in out["error"], out["error"]


def test_the_rules_that_a_start_on_another_card_asks_for_are_no_mistake(two, monkeypatch):
    """The answer to the command that the refused start names must not send the person back to the card from before."""
    svc, _nm, _ = two
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_applied_candidate", lambda: {})
    monkeypatch.setattr(svc, "firewall_auto_pass", lambda *a, **k: None)
    monkeypatch.setattr(svc, "_fw_ap_live", lambda iface, cidr: iface == CARD)
    assert _on(svc, card=CARD).ok and _helper(svc)["ok"]
    _fresh(svc)
    asks = f"lhpc firewall --ap on --ap-interface {STICK} --ap-cidr 10.42.0.0/24"
    assert asks in _again(svc, card=STICK).next_commands
    done = svc.firewall_configure(ap_enabled=True, ap_interface=STICK, ap_cidr="10.42.0.0/24")
    assert done.ok and not any(RULES_ON in d for d in done.details)
    done = svc.firewall_configure(ap_enabled=True, ap_interface="wlan9", ap_cidr="10.42.0.0/24")      # no such card
    assert done.ok and any(RULES_ON in d for d in done.details)
