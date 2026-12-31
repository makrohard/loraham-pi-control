"""`lhpc network --open`: opens to a network the box is in, by the rule and with the refusals of the page's question."""
from __future__ import annotations

from unittest.mock import create_autospec

import nginx_fixture
import pytest
import radios_fixture

import lhpc.adapters.cli.main as cli
from lhpc.core import config, open_network
from lhpc.core.services import ControllerService

HOME, CAMP = "192.168.1.0/24", "192.168.7.0/24"
PAGE = "graywolf@r1"
CABLE, WIFI = ("cable", "eth0", "192.168.1.5/24", ""), ("wifi", "wlan0", "192.168.7.50/24", "Camp")


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    """A box in the network Camp, its console and a page open at home. `run` types the command: (exit code, what it prints)."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    radios_fixture.write(tmp_path)

    class Box(nginx_fixture.Box):
        asked: list = []

        def lists(self, *console, page=(HOME,), access="auth-everywhere", apply=True):
            config.save_webserver_config(self.paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=list(console))
            config.save_stackweb_config(self.paths, PAGE, port=8451, mode="lan", access_mode=access, allowed_cidrs=list(page))
            if apply:
                self.apply()

        def at(self, *devices):
            view = {"ap": "", "mode": "client", "active": {}, "ap_ssid": "", "ap_auto": False, "ap_gone": False, "silent": False, "can": "yes", "pending": {}, "outcome": {},
                    "authorized": True, "devices": [{"kind": k, "device": d, "address": a, "network": n, "label": k, "link": "1"}
                                                    for k, d, a, n in devices]}
            monkeypatch.setattr(ControllerService, "network_view", lambda self: view)

        def run(self, *args, answer=""):
            monkeypatch.setattr("builtins.input", lambda prompt: self.asked.append(prompt) or answer)
            rc = cli.main(["network", *args])
            return rc, capsys.readouterr().out

        def camp(self):
            return self.nginx.loaded.count(f"allow {CAMP};")

    out = Box(tmp_path)
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **kw: out.svc())
    out.asked = []
    out.lists(HOME)
    out.at(WIFI)
    return out


@pytest.mark.parametrize("args", [("--open",), ("--open", CAMP), ("--open", "192.168.7.50/24")])
def test_it_asks_with_the_names_and_a_yes_opens(box, args):
    rc, out = box.run(*args)
    assert rc == 1 and "Nothing was opened" in out and box.camp() == 0 and "[y/N]" in box.asked[0]
    assert f"Camp ({CAMP}): LHPC and Graywolf APRS @r1" in out and "No login" not in out
    rc, out = box.run(*args, answer="y")
    assert rc == 0 and f"Opened to {CAMP}: LHPC and Graywolf APRS @r1" in out and box.camp() == 2
    box.asked.clear()
    rc, out = box.run(*args)
    assert rc == 0 and "lready open" in out and box.asked == []


def test_a_yes_opens_nothing_that_the_question_did_not_name(box, monkeypatch):
    def meanwhile(_question):                                             # another window opens MeshCore's page at home
        config.save_stackweb_config(box.paths, "meshcore@r2", port=8455, mode="lan", access_mode="auth-everywhere", allowed_cidrs=[HOME])
        box.apply()
        return True
    monkeypatch.setattr(cli, "_confirm", meanwhile)
    rc, out = box.run("--open")
    assert rc == 1 and "changed meanwhile. Nothing was opened" in out and box.camp() == 0
    assert box.run("--open")[0] == 0 and box.camp() == 3                  # asked again, with the page named


def test_a_page_that_is_opened_right_after_the_check_stays_closed_there(box, monkeypatch):
    real = open_network.open_to

    def later(*args, **kw):
        config.save_stackweb_config(box.paths, "meshcore@r2", port=8455, mode="lan", access_mode="auth-everywhere", allowed_cidrs=[HOME])
        box.apply()
        return real(*args, **kw)
    monkeypatch.setattr(open_network, "open_to", later)
    monkeypatch.setattr(cli, "_confirm", lambda _question: True)
    assert box.run("--open")[0] == 0 and box.camp() == 2


def test_a_yes_counts_only_for_the_network_that_the_question_named(box, monkeypatch):
    """Another Wi-Fi with the same addresses, joined while the question stands."""
    monkeypatch.setattr(cli, "_confirm", lambda _question: box.at((*WIFI[:3], "Cafe")) or True)
    rc, out = box.run("--open")
    assert rc == 1 and "changed meanwhile. Nothing was opened" in out and box.camp() == 0
    monkeypatch.setattr(cli, "_confirm", lambda _question: True)
    rc, out = box.run("--open")                                           # asked again, with its name
    assert rc == 0 and f"Cafe ({CAMP})" in out and box.camp() == 2


def test_yes_alone_never_opens_what_has_no_login(box):
    box.lists(HOME, access="no-auth")
    rc, out = box.run("--open", "--yes")
    assert rc == 1 and "could open Graywolf APRS @r1" in out and "--without-login" in out and box.camp() == 0
    rc, out = box.run("--open", "--yes", "--without-login")
    assert rc == 0 and box.camp() == 2 and box.asked == []


def test_a_yes_typed_under_the_name_opens_what_has_no_login(box):
    box.lists(HOME, access="no-auth")
    rc, out = box.run("--open", answer="y")
    assert rc == 0 and "could open Graywolf APRS @r1" in out and box.camp() == 2


def test_yes_opens_beside_what_is_open_there_without_a_login_already(box):
    box.lists(HOME, page=(HOME, CAMP), access="no-auth")
    rc, out = box.run("--open", "--yes")
    assert rc == 0 and "No login" not in out and box.camp() == 2


def _waits(out, saved):
    """The status line of CAMP says that a change waits before it says what is `saved`, and names the command that applies it."""
    [line] = [line for line in out.splitlines() if f"Web pages in {CAMP}:" in line]
    return 0 < line.find("not applied") < line.find(saved) and line.endswith(" lhpc webserver apply")


def _named(out):
    """The commands that the answer names, whole."""
    return [line[line.index("lhpc network --open"):] for line in out.splitlines() if "lhpc network --open" in line]


def test_with_several_networks_it_names_them_and_changes_nothing(box):
    box.lists("10.0.0.0/8", page=("10.0.0.0/8",))
    box.at(CABLE, WIFI)
    rc, out = box.run("--open", "--yes")
    assert rc == 1 and _named(out) == [f"lhpc network --open {n}" for n in (HOME, CAMP)] and box.camp() == 0
    assert box.run("--open", CAMP, "--yes")[0] == 0 and box.camp() == 2


@pytest.mark.parametrize("args", [("--open",), ("--open", "--yes")])
def test_with_several_networks_the_closed_one_is_not_picked_by_itself(box, args):
    box.at(CABLE, WIFI)
    rc, out = box.run(*args, answer="y")
    assert rc == 1 and _named(out) == [f"lhpc network --open {CAMP}"] and not box.asked and box.camp() == 0
    assert box.run("--open", CAMP, "--yes")[0] == 0 and box.camp() == 2
    assert box.run(*args)[0] == 0                                          # open in both: nothing to name


@pytest.mark.parametrize("args, says", [
    (("--open", "10.1.1.0/24"), f"not in the network 10.1.1.0/24 now, but in: {CAMP}"), (("--open", "camp"), "is no network"),
    (("--without-login",), "--without-login goes with --open")])
def test_an_argument_that_names_no_network_of_the_box_changes_nothing(box, args, says):
    rc, out = box.run(*args, "--yes")
    assert rc != 0 and says in out and box.camp() == 0


def test_without_login_beside_another_change_is_refused_before_that_change(box, monkeypatch):
    setter = create_autospec(ControllerService.network_set_ap_cidr)
    monkeypatch.setattr(ControllerService, "network_set_ap_cidr", setter)
    rc, out = box.run("--ap-cidr", "10.43.0.0/24", "--without-login")
    assert rc == 2 and "--without-login goes with --open" in out and not setter.called


@pytest.mark.parametrize("args", [("--open",), ("--open", CAMP)])
def test_a_box_without_a_network_says_so(box, args):
    box.at(("cable", "eth0", "", ""))
    rc, out = box.run(*args, "--yes")
    assert rc == 1 and "in no network" in out and box.camp() == 0


@pytest.mark.parametrize("lists, says", [({"apply": False}, "Press Apply"), ({"page": ("192.168.1.9/32",)}, "not open to any network yet")])
def test_what_cannot_open_says_why(box, lists, says):
    box.lists(*(("10.0.0.0/8",) if "apply" in lists else ("192.168.1.9/32",)), **lists)
    rc, out = box.run("--open", "--yes")
    assert rc == 1 and says in out and box.camp() == 0


def test_the_status_names_what_is_closed_in_each_network(box):
    box.at(CABLE, WIFI)
    _rc, out = box.run()
    assert f"Web pages in {HOME}: open" in out
    assert f"Web pages in {CAMP}: closed there: LHPC and Graywolf APRS @r1. To open: lhpc network --open {CAMP}" in out


@pytest.mark.parametrize("green, console, before, says", [
    (True, ("0.0.0.0/0", HOME), (HOME, CAMP), f"cannot confirm that the firewall lets {CAMP} in"),
    (False, (HOME, CAMP), (HOME,), "before the firewall is applied"), (True, (HOME, CAMP), (HOME, CAMP), "open")],
    ids=["the list", "a page waits", "all is applied"])
def test_the_status_says_what_the_firewall_keeps_out(box, monkeypatch, green, console, before, says):
    """nginx lets it in. `before`: the page's list at the firewall's last apply."""
    box.lists(*console, page=before)
    applied = ControllerService.firewall_candidate(box.svc())
    monkeypatch.setattr(ControllerService, "_fw_applied_candidate", lambda self: applied)
    box.lists(*console, page=(HOME, CAMP))
    monkeypatch.setattr(ControllerService, "webserver_apply_pending", lambda self: False)
    monkeypatch.setattr(ControllerService, "_fw_integration_state", lambda self: "present")
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {
        "config_ok": green, "live_ok": green, "candidate": self.firewall_candidate()})
    [line] = [line for line in box.run()[1].splitlines() if f"Web pages in {CAMP}:" in line]
    assert says in line and line.endswith(": open") is (says == "open"), line


@pytest.mark.parametrize("devices", [(WIFI,), (CABLE, WIFI)])
def test_a_network_that_waits_for_the_firewall_is_not_called_open(box, monkeypatch, devices):
    box.at(*devices)
    gate = (False, "the firewall waits", ["sudo bash firewall-apply.sh"])
    monkeypatch.setattr(ControllerService, "firewall_gate_activation", lambda self, ports, action_hint="": gate)
    for args, says in ((("--open", CAMP), f"not all is open to {CAMP} yet"), (("--open",), "the firewall waits")):
        rc, out = box.run(*args, "--yes")
        assert rc == 1 and says in out and "sudo bash firewall-apply.sh" in out and HOME not in out and box.camp() == 0
        assert _waits(box.run()[1], "allowed") and box.camp() == 0


@pytest.mark.parametrize("device, args, says", [
    (WIFI, ("--open", "10.1.1.0/24"), "not in the network 10.1.1.0/24 now"), (("cable", "eth0", "", ""), ("--open",), "in no network")],
    ids=["a network it is not in", "no network"])
def test_a_network_the_box_is_not_in_applies_nothing_while_a_saved_change_waits(box, monkeypatch, device, args, says):
    gate = (False, "the firewall waits", ["sudo bash firewall-apply.sh"])
    monkeypatch.setattr(ControllerService, "firewall_gate_activation", lambda self, ports, action_hint="": gate)
    assert "not all is open to" in box.run("--open", "--yes")[1]
    box.at(device)
    rc, out = box.run(*args, "--yes")
    assert rc == 1 and says in out and "the firewall waits" not in out


def test_the_status_says_when_the_saved_settings_are_not_applied(box):
    box.lists(HOME, CAMP, page=(HOME, CAMP), apply=False)
    assert _waits(box.run()[1], "allowed") and box.camp() == 0
    box.apply()
    assert f"Web pages in {CAMP}: open" in box.run()[1] and box.camp() == 2
    box.lists(HOME, apply=False)                                          # taken out again: nginx still lets it in
    out = box.run()[1]
    assert _waits(out, "closed there: LHPC and Graywolf APRS @r1") and "--open" not in out and box.camp() == 2
    box.apply()
    assert f"To open: lhpc network --open {CAMP}" in box.run()[1] and box.camp() == 0


@pytest.mark.parametrize("later", [
    None,
    {"mode": "local", "access_mode": "auth-everywhere", "allowed_cidrs": []},
    {"mode": "lan", "access_mode": "no-auth", "allowed_cidrs": [HOME, CAMP]}],
    ids=["nothing", "the page is local", "the page has no login"])
def test_open_typed_again_applies_only_what_was_applied_before(box, monkeypatch, later):
    """An Apply waits for the firewall; what is saved after it waits for an Apply of its own."""
    gate = ControllerService.firewall_gate_activation
    box.lists(HOME, CAMP, page=(HOME, CAMP), apply=False)
    monkeypatch.setattr(ControllerService, "firewall_gate_activation", lambda self, ports, action_hint="": (False, "the firewall waits", ["sudo x"]))
    assert not box.svc().webserver_apply().ok and box.svc().webserver_apply_pending()
    monkeypatch.setattr(ControllerService, "firewall_gate_activation", gate)
    if later:
        config.save_stackweb_config(box.paths, PAGE, port=8451, **later)
    rc, out = box.run("--open")
    assert (rc, box.camp()) == ((1, 0) if later else (0, 2)) and ("Other web server settings are saved" in out) is bool(later)
