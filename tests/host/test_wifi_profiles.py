"""A stored Wi-Fi network (core/wifi_profiles.py): where its password is kept, Auto-join, a new password that no command
line, log or answer shows, and the warning when the box is left without a way into a network."""

from __future__ import annotations

import threading
import types

import pytest

from lhpc.core import ap_switch, wifi_profiles
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

HOME, CLUB, OWN, CABLE = (f"{n}1111111-1111-1111-1111-111111111111" for n in "1235")
PSK = "correct horse 7"
SEC = "802-11-wireless-security"


class _Nm:
    """NetworkManager with stored networks; its editor takes the password from stdin, repeats what it read and
    keeps for good only what "save persistent" stores; `silent`: the network that it does not describe."""

    def __init__(self):
        self.profiles = {HOME: self.wifi("HomeWiFi"), CLUB: self.wifi("Club:5"), OWN: self.wifi("lhpc-hotspot")}
        self.calls, self.typed, self.editor, self.refuses, self.allowed, self.silent = [], [], "stores", (), "yes", ""

    @staticmethod
    def wifi(name, key="wpa-psk", flags="0", auto="yes"):
        return {"id": name, "connection.autoconnect": auto, "connection.permissions": "", "connection.interface-name": "", f"{SEC}.key-mgmt": key, f"{SEC}.psk-flags": flags, "psk": "old"}

    def run(self, argv, timeout=None, stdin_text=None, **_kw):
        if argv[0] != "nmcli":
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")
        self.calls.append(list(argv[1:]))
        if stdin_text is not None:
            self.typed.append(stdin_text)
        rc, out = self._answer(list(argv[1:]), stdin_text)
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="" if rc == 0 else "Error: no.")

    def _answer(self, args, typed):
        match args:
            case ["-t", "-f", "PERMISSION,VALUE", *_]:
                return 0, "".join(f"{a}:{self.allowed}\n" for a in ControllerService._NET_ACTIONS)
            case ["-t", "-f", fields, "connection", "show"] if fields.startswith("UUID,NAME"):
                return 0, "".join(f"{u}:{p['id'].replace(':', chr(92) + ':')}:{p.get('type', '802-11-wireless')}:{p['connection.autoconnect']}:0\n"
                                  for u, p in self.profiles.items())
            case ["-t", "-f", fields, "connection", "show", *uuids] if fields.startswith("connection.uuid,"):
                blocks = []
                for u in uuids:
                    if u not in self.profiles or u == self.silent:           # nmcli stops here
                        return 10, "\n".join(blocks)
                    p = self.profiles[u]
                    blocks.append(f"connection.uuid:{u}\n" + "".join(
                        f"{f}:{p[f]}\n" for f in fields.split(",")[1:] if p[f"{SEC}.key-mgmt"]))
                return 0, "\n".join(blocks)
            case ["connection", "modify", uuid, key, value]:
                if (key, value) in self.refuses:
                    return 4, ""
                self.profiles[uuid][key] = value
                return 0, ""
            case ["connection", "edit", uuid]:
                if self.editor != "stores":
                    return 0, f"nmcli> {typed}Error: Failed to save\n"
                lines = typed.splitlines()
                for line in lines[:lines.index("save persistent")] if "save persistent" in lines else ():
                    if line.startswith(f"set {SEC}.psk ") and self.profiles[uuid][f"{SEC}.psk-flags"] == "0":
                        self.profiles[uuid]["psk"] = line.split(" ", 2)[2]
                return 0, f"nmcli> {typed}Connection 'x' ({uuid}) successfully updated.\n"
            case ["-t", "-f", _, "device", "show"]:
                return 0, "GENERAL.DEVICE:wlan0\nGENERAL.STATE:30 (disconnected)\nGENERAL.CONNECTION:\nWIFI-PROPERTIES.AP:yes\n"
        return 0, ""

    def changed(self):
        return [c for c in self.calls if c[0] == "connection"]


@pytest.fixture
def box(tmp_path):
    """(service, its NetworkManager) of a PC with one Wi-Fi card that carries no network."""
    (tmp_path / "state").mkdir()
    fake = FakeSystem(files={"/usr/bin/nmcli": "x", "/proc/uptime": "100.0 200.0\n", "/sys/class/net/wlan0/phy80211": ""})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    svc._system.fs.dirs["/sys/class/net"] = ["wlan0"]
    nm = _Nm()
    svc._system.runner.run = nm.run
    return svc, nm


@pytest.mark.parametrize("key, flags, kept", [
    ("wpa-psk", "0", "system"), ("sae", "0", "system"), ("wpa-psk", "1", "keyring"), ("sae", "2", "asked"),
    ("wpa-psk", "4", "asked"), ("", "0", "none"), ("owe", "0", "none"), ("wpa-eap", "0", "other"), ("none", "0", "other")])
def test_where_a_network_keeps_its_password(box, key, flags, kept):
    svc, nm = box
    nm.profiles[CLUB] = nm.wifi("Club:5", key, flags)
    got = wifi_profiles.wifi_details(svc, [HOME, CLUB])
    assert (got[HOME]["password"], got[CLUB]["password"]) == ("system", kept)
    assert len(nm.calls) == 1, "one nmcli call for all of them"


def test_a_network_of_one_desktop_user_names_the_user(box):
    svc, nm = box
    nm.profiles[CLUB]["connection.permissions"] = "user:op:"
    got = wifi_profiles.wifi_details(svc, [HOME, CLUB])
    assert (got[HOME]["user"], got[CLUB]["user"]) == ("", "op")
    assert {c["uuid"]: (c["user"], c["password"]) for c in svc.network_view()["stored"]} == {
        uuid: (got[uuid]["user"], got[uuid]["password"]) for uuid in (HOME, CLUB)}                      # the page has it


def test_a_network_that_is_gone_is_not_known_and_none_asks_nothing(box):
    svc, nm = box
    del nm.profiles[HOME]
    assert set(wifi_profiles.wifi_details(svc, [CLUB, HOME])) == {CLUB}
    nm.calls.clear()
    assert wifi_profiles.wifi_details(svc, []) == {} and not nm.calls


@pytest.mark.parametrize("on, value", [(False, "no"), (True, "yes")])
def test_auto_join_changes_that_profile_only(box, on, value):
    svc, nm = box
    nm.profiles[CLUB]["connection.autoconnect"] = "no" if on else "yes"
    res = svc.network_autojoin(CLUB, on, ask=True)
    assert res.ok and not res.data and ("on" if on else "off") in res.summary, res
    assert nm.changed() == [["connection", "modify", CLUB, "connection.autoconnect", value]]


def test_auto_join_off_for_the_last_way_in_is_asked_first(box):
    svc, nm = box
    nm.profiles[HOME]["connection.autoconnect"] = nm.profiles[OWN]["connection.autoconnect"] = "no"
    res = svc.network_autojoin(CLUB, False, ask=True)
    assert res.ok and res.data == {"ask": True} and "the access point is off" in res.details[0] and not nm.changed()
    assert svc.network_autojoin(CLUB, False).ok and nm.profiles[CLUB]["connection.autoconnect"] == "no"
    nm.calls.clear()
    assert svc.network_autojoin(CLUB, True, ask=True).data != {"ask": True}, "switching it on takes nothing away"


@pytest.mark.parametrize("first, second", [("autojoin", "autojoin"), ("forget", "autojoin"), ("autojoin", "forget")])
def test_two_at_once_do_not_each_count_on_the_other_network(box, monkeypatch, first, second):
    """HomeWiFi and Club are the last two with Auto-join; the second request comes between the first one's question and its change."""
    svc, nm = box
    nm.profiles[OWN]["connection.autoconnect"] = "no"
    does = {"autojoin": lambda uuid: svc.network_autojoin(uuid, False, ask=True), "forget": lambda uuid: svc.network_forget(uuid, ask=True)}
    real, run, other = ap_switch.no_way_in, nm.run, []

    def deletes(argv, *args, **kw):
        if list(argv[1:3]) == ["connection", "delete"]:
            nm.profiles.pop(argv[3])
        return run(argv, *args, **kw)

    def between(view, goes):
        why = real(view, goes)
        if not other:
            other.append(None)
            thread = threading.Thread(target=lambda: other.__setitem__(0, does[second](CLUB)))
            thread.start()
            thread.join(20)
        return why
    svc._system.runner.run = deletes
    monkeypatch.setattr(ap_switch, "no_way_in", between)
    assert does[first](HOME).ok and not other[0].ok and "another network operation" in other[0].summary
    assert [u for u in (HOME, CLUB) if u in nm.profiles and nm.profiles[u]["connection.autoconnect"] == "yes"] == [CLUB]


@pytest.mark.parametrize("on", [True, False])
def test_auto_join_that_is_set_already_is_not_written_again(box, on):
    svc, nm = box
    nm.profiles[CLUB]["connection.autoconnect"] = "yes" if on else "no"
    res = svc.network_autojoin(CLUB, on, ask=True)
    assert res.ok and ("on" if on else "off") in res.summary and nm.changed() == []


def test_a_refused_auto_join_says_so(box):
    svc, nm = box
    nm.refuses = [("connection.autoconnect", "no")]
    res = svc.network_autojoin(CLUB, False)
    assert not res.ok and "was not changed" in res.summary


@pytest.mark.parametrize("change", [lambda s, u: s.network_autojoin(u, False), lambda s, u: s.network_password(u, PSK)],
                         ids=["Auto-join", "password"])
@pytest.mark.parametrize("which, allowed", [(OWN, "yes"), (CABLE, "yes"), ("4" + HOME[1:], "yes"), (HOME, "no")],
                         ids=["the access point", "a cable's", "an unknown one", "not authorized"])
def test_only_a_stored_network_is_changed_and_only_with_permission(box, change, which, allowed):
    svc, nm = box
    nm.allowed, nm.profiles[CABLE] = allowed, {**nm.wifi("Wired"), "type": "802-3-ethernet"}
    assert not change(svc, which).ok and not nm.changed()


@pytest.mark.parametrize("flags", ["0", "1", "2"])
@pytest.mark.parametrize("psk", [PSK, 'p q"r\'s\\t$u#v', "a" * 63, "0aF" * 21 + "9"], ids=["words", "signs", "63", "hex key"])
def test_a_new_password_is_stored_for_the_whole_box_and_shows_up_nowhere(box, flags, psk):
    svc, nm = box
    nm.profiles[HOME][f"{SEC}.psk-flags"] = flags
    res = svc.network_password(HOME, psk)
    assert res.ok, res
    assert (nm.profiles[HOME]["psk"], nm.profiles[HOME][f"{SEC}.psk-flags"]) == (psk, "0")
    assert nm.profiles[CLUB] == nm.wifi("Club:5")
    assert not any(psk in word for call in nm.calls for word in call), "a process list shows the arguments"
    assert psk not in repr(res)
    assert not [p for p in svc._paths.runtime_root.rglob("*") if p.is_file() and psk in p.read_text(errors="replace")]


@pytest.mark.parametrize("psk", ["", "short77", "z" * 64, "0" * 65, " leading8", "trailing8 ", "caf\u00e9caf\u00e9", "good pass\nquit", "good pass\n",
                                 "tab\tinside"])
def test_a_password_nmcli_cannot_take_never_reaches_it(box, psk):
    svc, nm = box
    res = svc.network_password(HOME, psk)
    assert not res.ok and "8 to 63" in res.summary and not nm.typed
    assert not any({"edit", "modify"} & set(c) for c in nm.calls) and not (psk and any(psk in word for c in nm.calls for word in c))


@pytest.mark.parametrize("key, says", [("", "open network"), ("wpa-eap", "login")])
def test_a_network_without_a_wifi_password_has_none_to_change(box, key, says):
    svc, nm = box
    nm.profiles[HOME][f"{SEC}.key-mgmt"] = key
    res = svc.network_password(HOME, PSK)
    assert not res.ok and says in res.summary and not nm.changed()


@pytest.mark.parametrize("flags, stays, says", [("0", "0", ""), ("1", "1", ""), ("1", "0", "enter it again")],
                         ids=["system", "keyring", "keyring, not put back"])
def test_a_password_that_is_not_stored_leaves_the_network_as_it_was(box, flags, stays, says):
    svc, nm = box
    nm.editor, nm.profiles[HOME][f"{SEC}.psk-flags"] = "fails", flags
    nm.refuses = [(f"{SEC}.psk-flags", "1")] if says else []
    res = svc.network_password(HOME, PSK)
    assert not res.ok and "was not changed" in res.summary and says in res.summary and PSK not in repr(res)
    assert bool(says) == ("enter it again" in res.summary) and nm.profiles[HOME][f"{SEC}.psk-flags"] == stays
    assert nm.profiles[HOME]["psk"] == "old"


def test_a_keyring_networkmanager_does_not_release_stops_the_change(box):
    svc, nm = box
    nm.profiles[HOME][f"{SEC}.psk-flags"], nm.refuses = "1", [(f"{SEC}.psk-flags", "0")]
    assert not svc.network_password(HOME, PSK).ok and not nm.typed


def _wifi(name, auto=True, card=""):
    return {"name": name, "autoconnect": auto, "card": card, "password": "system", "user": ""}


def _device(kind, network="", address="192.168.1.4/24"):
    return {"kind": kind, "device": "wlan0", "network": network, "address": address}


@pytest.mark.parametrize("ap, auto, mode, stored, devices, goes, warns", [
    ("lhpc-hotspot", False, "client", [_wifi("Home")], [_device("wifi", "Home")], "Home", "and the access point is off. "),
    ("", False, "client", [_wifi("Home")], [_device("wifi", "Home")], "Home", "Auto-join on. Without"),
    ("lhpc-hotspot", False, "client", [_wifi("Home")], [_device("vpn"), _device("cable", address="")], "Home", "has no connection"),
    ("lhpc-hotspot", False, "client", [_wifi("Home"), _wifi("Club")], [], "Home", ""),
    ("lhpc-hotspot", False, "client", [_wifi("Home"), _wifi("Club", card="wlan1")], [_device("wifi", "Home")], "Home", "that this box can join has Auto-join on"),
    ("lhpc-hotspot", True, "client", [_wifi("Home")], [], "Home", ""),
    ("lhpc-hotspot", False, "ap", [_wifi("Home")], [], "Home", ""),
    ("lhpc-hotspot", False, "client", [_wifi("Home")], [_device("cable")], "Home", ""),
    ("", False, "client", [_wifi("Home"), _wifi("Club", False)], [_device("wifi", "Club")], "Home", "The box does not join Club by itself: once"),
    ("", False, "client", [_wifi("Home"), _wifi("Club", False)], [_device("wifi", "Home"), _device("wifi", "Club")], "Home", "does not join Club by itself"),
    ("", False, "client", [_wifi("Home"), _wifi("Club", False)], [_device("wifi", "Club"), _device("cable")], "Home", ""),
    ("lhpc-ap", False, "client", [_wifi("Home"), _wifi("Club", False)], [_device("wifi", "Club")], "Home", ""),
], ids=["last network", "last network, no access point", "VPN and a dead cable", "another network", "another network on a card that is gone",
        "access point waits", "access point runs", "cable", "on one that it does not join by itself", "that one on a second card", "and a cable that NetworkManager does not name", "its own access point is back after a restart"])
def test_the_warning_that_no_way_into_a_network_is_left(ap, auto, mode, stored, devices, goes, warns):
    view = {"ap": ap, "ap_auto": auto, "mode": mode, "home": ap == "lhpc-ap", "can": "ok", "stored": stored, "devices": devices}
    why = ap_switch.no_way_in(view, goes)
    assert (warns in why) if warns else why == ""


def test_a_network_that_is_gone_is_named_as_the_reason_and_not_its_password(box):
    svc, _nm = box
    res = svc.network_password("no-such-id", "")               # what the page sends for a network that is not in its list
    assert not res.ok and "no stored Wi-Fi network" in res.summary


def test_a_network_that_networkmanager_does_not_describe_keeps_its_password(box):
    svc, nm = box
    nm.silent = CLUB
    res = svc.network_password(CLUB, PSK)
    assert not res.ok and "does not describe it" in res.summary
    assert nm.changed() == [] and nm.typed == [] and nm.profiles[CLUB]["psk"] == "old"


@pytest.mark.parametrize("change", [lambda svc: svc.network_autojoin(CLUB, False), lambda svc: svc.network_password(CLUB, PSK)],
                         ids=["auto-join", "password"])
def test_a_network_change_that_runs_already_is_waited_for(box, change):
    svc, nm = box
    held, _ = svc._net_op_lock("network-connect", "Hotel")
    with held:
        res = change(svc)
    assert not res.ok and "Cannot change" in res.summary and nm.changed() == []
