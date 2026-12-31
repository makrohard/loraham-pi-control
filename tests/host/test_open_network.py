"""What LHPC opens to a network the box is in, and what it leaves closed (core/open_network.py): judged by the config that
nginx loaded, not by the saved lists."""
from __future__ import annotations

import json
import os
import re
import types
from unittest.mock import create_autospec

import nginx_fixture
import pytest
import radios_fixture
import settings_fixture

from lhpc.core import config, open_network, pki
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

HOME, CAMP, CAMP_IP, ALL = "192.168.1.0/24", "192.168.7.0/24", "192.168.7.50", "0.0.0.0/0"
PAGE, OTHER = "graywolf@r1", "graywolf@r2"
PORTS = {"console": 8443, PAGE: 8451, OTHER: 8452}
LOGIN, NO_LOGIN = "local-open-remote-auth", "no-auth"


@pytest.fixture
def settings(tmp_path):
    """A box of which only the saved settings matter."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    radios_fixture.write(tmp_path)
    paths = Paths(runtime_root=tmp_path)
    return types.SimpleNamespace(paths=paths, svc=lambda: ControllerService(system=FakeSystem().system, paths=paths))


@pytest.fixture
def box(settings):
    """The same with a running nginx."""
    return nginx_fixture.Box(settings.paths.runtime_root)


def _save(box, console=(HOME,), pages=None, access=LOGIN):
    """Save a console open to these networks (None: only at the box itself) and pages {id: (access, *networks)}."""
    config.save_webserver_config(box.paths, access_mode=access, remote_exposed=bool(console), allowed_cidrs=list(console or ()),
                                 bind="0.0.0.0" if console else "127.0.0.1")
    for page, (mode, *cidrs) in (pages or {}).items():
        config.save_stackweb_config(box.paths, page, port=PORTS[page], mode="public" if ALL in cidrs else "lan", access_mode=mode, allowed_cidrs=cidrs)


def _opened(box, **settings):
    """The box with these settings, saved and applied."""
    _save(box, **settings)
    box.apply()
    return box.svc()


def _lets_in(box):
    """{console or page: the networks nginx lets in there}."""
    names = {str(port): name for name, port in PORTS.items()}
    return {names[m[1]]: [c for c in re.findall(r"allow ([\d./]+/\d+);", block)]
            for block in re.split(r"\n(?=\s*server \{)", box.nginx.loaded)
            if (m := re.search(r"listen 0\.0\.0\.0:(\d+)", block))}


def _names(rows):
    return [key or "console" for key, *_ in rows]


def _let_in(svc, cidr=CAMP, **kw):
    return svc._network_extend_console(cidr, ip=CAMP_IP, extra_dns=["box.local"], **kw)[0]


# ---- what counts as opened

@pytest.mark.parametrize("saved, counts, no_login", [
    ({"console": None}, [], []),
    ({}, ["console"], []),
    ({"console": None, "pages": {PAGE: (LOGIN, HOME)}}, [PAGE], []),
    ({"pages": {PAGE: (NO_LOGIN, HOME)}}, ["console", PAGE], ["Graywolf APRS @r1"]),
    ({"access": NO_LOGIN, "pages": {PAGE: (LOGIN, HOME)}}, ["console", PAGE], ["the console"]),
    ({"console": ("192.168.1.9/32",), "pages": {PAGE: (NO_LOGIN, "192.168.1.9/32")}}, [], []),
    ({"console": ("192.168.1.9/32", "10.0.0.0/8")}, ["console"], []),
    ({"console": ("0.0.0.0/0",)}, ["console"], [])],
    ids=["never opened", "console", "a page beside a local console", "a page without a login", "a console without a login",
         "single devices", "a device and a network", "everywhere"])
def test_only_what_was_opened_to_a_network_counts(settings, saved, counts, no_login):
    _save(settings, **saved)
    rows = open_network.counted(settings.svc())
    assert _names(rows) == counts and list(open_network.without_login(rows).values()) == no_login


def test_a_console_on_one_address_of_the_box_does_not_count(settings):
    config.save_webserver_config(settings.paths, remote_exposed=True, bind="192.168.1.5", allowed_cidrs=[HOME])
    assert open_network.counted(settings.svc()) == []


def test_the_access_points_tick_counts_a_console_that_was_never_opened(settings):
    _save(settings, console=None, access=NO_LOGIN)
    rows = open_network.counted(settings.svc(), first=True)
    assert _names(open_network.closed(rows, HOME)) == ["console"] and open_network.without_login(rows) == {"console": "the console"}


def test_a_page_of_a_radio_that_is_off_still_counts(settings):
    """Its settings are used again once the radio is on."""
    _save(settings, pages={PAGE: (LOGIN, HOME)})
    config.save_stackweb_config(settings.paths, "graywolf@r9", port=8460, mode="lan", access_mode=NO_LOGIN, allowed_cidrs=[HOME])
    assert _names(open_network.counted(settings.svc())) == ["console", PAGE, "graywolf@r9"]


@pytest.mark.parametrize("change, why", [
    (lambda box: None, ""),
    (lambda box: _save(box, console=(HOME, "10.0.0.0/8")), open_network.UNAPPLIED),
    (lambda box: config.save_stackweb_config(box.paths, OTHER, port=8452, mode="lan", access_mode=LOGIN, allowed_cidrs=[HOME]),
     open_network.UNAPPLIED)], ids=["applied", "a console range", "a page"])
def test_settings_that_are_saved_and_not_applied_let_nothing_open(box, change, why):
    svc = _opened(box, pages={PAGE: (LOGIN, HOME)})
    change(box)
    svc = box.svc()
    before = (config.load_config(box.paths).webserver, box.nginx.loaded)
    assert open_network.why_not(svc) == open_network.why_not(svc, first=True) == why
    assert _let_in(svc) == ("refused" if why else "applied")
    assert ((config.load_config(box.paths).webserver, box.nginx.loaded) == before) is bool(why)


def test_an_apply_that_waits_for_the_firewall_counts_as_applied(box, monkeypatch):
    svc = _opened(box)
    _save(box, console=(HOME, "10.0.0.0/8"))
    svc = box.svc()
    monkeypatch.setattr(svc, "firewall_gate_activation", lambda ports, action_hint="": (False, "waits", ["sudo bash firewall-apply.sh"]))
    assert not svc.webserver_apply().ok and open_network.why_not(svc) == ""


def test_a_box_that_was_never_opened_opens_only_to_its_access_point(box):
    svc = box.svc()
    assert open_network.why_not(svc) == open_network.NEVER and _let_in(svc) == "refused"
    assert open_network.why_not(svc, first=True) == "" and _let_in(svc, first=True) == "applied"
    assert _lets_in(box) == {"console": [CAMP]}


@pytest.mark.parametrize("access", [LOGIN, NO_LOGIN])
def test_a_console_that_was_closed_again_opens_to_its_access_point_and_not_to_its_old_networks(box, access):
    assert _opened(box, access=access).webserver_disable_remote().ok
    box.apply()
    assert _lets_in(box) == {} and HOME in box.svc().config().webserver.allowed_cidrs
    assert _let_in(box.svc(), without_login=["console"], first=True) == "applied" and _lets_in(box) == {"console": [CAMP]}


# ---- the networks the box is in

def _view(*devices, ap=""):
    return {"ap": ap, "devices": [{"kind": k, "device": d, "address": a, "network": n, "label": k} for k, d, a, n in devices]}


@pytest.mark.parametrize("device, found", [
    (("cable", "eth0", "192.168.7.50/24", ""), [CAMP]), (("wifi", "wlan0", "192.168.7.50/24", "Camp"), [CAMP]),
    (("wifi", "wlan0", "192.168.7.1/24", "lhpc-hotspot"), []), (("cable", "eth0", "", ""), []),
    (("cable", "eth0", "192.168.7.50/24", "lhpc-hotspot"), [CAMP]),
    (("vpn", "wg0", "10.8.0.2/24", ""), []), (("modem", "wwan0", "10.9.0.2/24", ""), []), (("usb", "usb0", "10.7.0.2/24", ""), []),
    (("bluetooth", "bnep0", "10.6.0.2/24", ""), []), (("cable", "eth0", "10.0.0.2/31", ""), []), (("cable", "eth0", "10.0.0.2/32", ""), []),
    (("cable", "eth0", "10.0.0.2/30", ""), ["10.0.0.0/30"]), (("cable", "eth0", "10.0.0.2/7", ""), []),
    (("cable", "eth0", "10.0.0.2/8", ""), ["10.0.0.0/8"]), (("cable", "eth0", "134.61.9.8/16", ""), ["134.61.0.0/16"])])
def test_the_networks_are_those_of_cable_and_wifi_without_the_own_access_point(settings, device, found):
    _save(settings)
    got = open_network.networks(settings.svc(), _view(device, ap="lhpc-hotspot"))
    assert [n["cidr"] for n in got] == found


@pytest.mark.parametrize("own, closed, new", [
    ("192.168.1.5/24", ["Graywolf APRS @r1"], False), ("192.168.7.50/24", ["the console", "Graywolf APRS @r1"], True),
    ("10.5.0.9/24", ["the console"], False)], ids=["at home", "in a new network", "in the workshop"])
def test_a_network_is_new_only_when_nothing_lets_it_in(settings, own, closed, new):
    """The page is open to the workshop only, on purpose."""
    _save(settings, pages={PAGE: (NO_LOGIN, "10.5.0.0/16")})
    [net] = open_network.networks(settings.svc(), _view(("wifi", "wlan0", own, "X")))
    assert (net["closed"], net["new"], net["ip"]) == (closed, new, own.split("/")[0])
    assert list(net["without_login"].values()) == [n for n in closed if n != "the console"]


def test_two_networks_at_once_count_each_for_itself_and_one_range_on_two_cards_once(settings):
    _save(settings)
    got = open_network.networks(settings.svc(), _view(("cable", "eth0", "192.168.1.5/24", ""), ("wifi", "wlan0", "192.168.7.50/24", "Camp"),
                                                 ("wifi", "wlan1", "192.168.7.51/24", "Camp")))
    assert [(n["device"], n["new"]) for n in got] == [("eth0", False), ("wlan0", True)]


def test_a_box_that_was_never_opened_has_no_new_network(settings):
    [net] = open_network.networks(settings.svc(), _view(("cable", "eth0", "192.168.7.50/24", "")))
    assert (net["closed"], net["new"]) == ([], False)


# ---- the opener

@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("saved, opens, without_answer", [
    ({"pages": {PAGE: (LOGIN, HOME), OTHER: (LOGIN, HOME)}}, ["console", PAGE, OTHER], ["console", PAGE, OTHER]),
    ({"pages": {PAGE: (LOGIN, HOME), OTHER: (NO_LOGIN, HOME)}}, ["console", PAGE, OTHER], ["console", PAGE]),
    ({"access": NO_LOGIN, "pages": {PAGE: (LOGIN, HOME)}}, ["console", PAGE], []),
    ({"access": NO_LOGIN, "console": (HOME, CAMP), "pages": {PAGE: (LOGIN, HOME), OTHER: (NO_LOGIN, HOME)}},
     ["console", PAGE, OTHER], ["console", PAGE]),
    ({"pages": {PAGE: (LOGIN, "192.168.0.0/16")}}, ["console"], ["console"]),
    ({"pages": {PAGE: (LOGIN, ALL), OTHER: (LOGIN, HOME)}}, ["console", OTHER], ["console", OTHER]),
    ({"pages": {PAGE: (LOGIN, "192.168.1.9/32")}}, ["console"], ["console"])],
    ids=["logins", "a page without", "a console without", "a console without, open there already", "a page with a wider range", "a public page",
         "a page for one device"])
def test_a_network_opens_what_counts_and_what_has_no_login_only_after_a_yes(box, saved, opens, without_answer, answer):
    svc = _opened(box, **saved)
    before = _lets_in(box)
    state = _let_in(svc, without_login=["console", PAGE, OTHER] if answer else [])
    now = _lets_in(box)
    assert [name for name, nets in now.items() if CAMP in nets] == (opens if answer else without_answer)
    assert state == ("applied" if answer or without_answer else "refused")
    assert {name: [c for c in nets if c != CAMP or c in before[name]] for name, nets in now.items()} == before     # kept


def test_a_yes_opens_only_what_it_named(box):
    """The other page lost its login after the question: it stays closed, the rest opens. A console that lost it refuses all."""
    svc = _opened(box, pages={PAGE: (NO_LOGIN, HOME), OTHER: (NO_LOGIN, HOME)})
    assert _let_in(svc, without_login=[PAGE]) == "applied"
    assert _lets_in(box) == {"console": [HOME, CAMP], PAGE: [HOME, CAMP], OTHER: [HOME]}
    svc = _opened(box, access=NO_LOGIN, pages={PAGE: (NO_LOGIN, HOME), OTHER: (NO_LOGIN, HOME)})
    before = _lets_in(box)
    assert _let_in(svc, cidr="172.20.5.0/24", without_login=[PAGE, OTHER]) == "refused" and _lets_in(box) == before


@pytest.mark.parametrize("first", [False, True], ids=["a join", "an access point"])
@pytest.mark.parametrize("access", [LOGIN, NO_LOGIN])
def test_a_console_on_one_address_that_allows_every_network_stays_on_that_address(box, access, first):
    svc = _opened(box, access=access)
    config.save_webserver_config(box.paths, bind="192.168.1.5", allowed_cidrs=["0.0.0.0/0"])
    svc = box.svc()
    assert svc.webserver_apply().ok and open_network.why_not(svc, first=True) == ""
    assert _let_in(svc, without_login=["console"], first=first) == "refused"
    now = config.load_config(box.paths).webserver
    assert (now.bind, now.allowed_cidrs) == ("192.168.1.5", ("0.0.0.0/0",))


def test_a_page_beside_a_local_console_opens_alone(box):
    svc = _opened(box, console=None, access=NO_LOGIN, pages={PAGE: (LOGIN, HOME)})
    text = box.svc().config().webserver
    assert _let_in(svc) == "applied" and _lets_in(box) == {PAGE: [HOME, CAMP]}
    now = config.load_config(box.paths).webserver
    assert (now.bind, now.remote_exposed, now.allowed_cidrs, now.access_mode) == (text.bind, False, text.allowed_cidrs, NO_LOGIN)
    assert CAMP_IP in now.ip_sans and "box.local" in now.dns_sans                       # the page has the same certificate


def test_a_network_that_is_let_in_already_changes_no_list_and_the_certificate_names_the_box_there(box):
    svc = _opened(box, console=("192.168.0.0/17", "192.168.128.0/17"), pages={PAGE: (LOGIN, "192.168.0.0/16")})
    before = _lets_in(box)
    assert _let_in(svc) == "applied" and _lets_in(box) == before
    assert CAMP_IP in pki.server_cert_names(box.paths)[1][1]


@pytest.mark.parametrize("console, page", [(("0.0.0.0/1",), HOME), ((HOME,), "0.0.0.0/1"), (("0.0.0.0/0",), "0.0.0.0/1")],
                         ids=["the console", "a page", "a page beside an open console"])
def test_two_halves_never_make_an_open_door(box, console, page):
    svc = _opened(box, console=console, pages={PAGE: (LOGIN, page)})
    before = _lets_in(box)
    assert _let_in(svc, cidr="128.0.0.0/1", without_login=["console", PAGE]) == "refused" and _lets_in(box) == before


def test_a_network_that_another_process_let_in_meanwhile_stays(box):
    """Saved in the same tick of the file's clock, so the time of the file does not tell."""
    svc = _opened(box)
    saved = box.paths.runtime_root / "config" / "local.toml"
    assert svc.config().webserver.allowed_cidrs == (HOME,)
    was = saved.stat()
    _opened(box, console=(HOME, "10.0.0.0/8"))
    os.utime(saved, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert _let_in(svc) == "applied" and _lets_in(box) == {"console": [HOME, "10.0.0.0/8", CAMP]}


def test_a_busy_config_lock_opens_nothing(box, monkeypatch):
    svc = _opened(box)

    def busy(paths):
        raise config.ConfigError("the settings are being changed")
    monkeypatch.setattr(config, "config_lock", busy)
    assert _let_in(svc) == "error" and _lets_in(box) == {"console": [HOME]}


@pytest.mark.parametrize("access, bad, answer, renewed", [
    (NO_LOGIN, 1, "refused", False), (LOGIN, 1, "refused", False), (LOGIN, 2, "error", False), (LOGIN, 3, "applied", True),
    (LOGIN, 4, "applied", False), (LOGIN, 5, "applied", False), (LOGIN, 6, "error", True)])
def test_a_read_that_fails_once_never_opens_anything_by_the_defaults(box, monkeypatch, access, bad, answer, renewed):
    """The six reads of one opening: what counts, the save, the certificate's names, and the Apply with its own."""
    config.save_webserver_config(box.paths, dns_sans=["box.lan"])
    svc = _opened(box, access=access)
    before, issued = config.load_config(box.paths).webserver, []
    monkeypatch.setattr(pki, "issue_server_cert", lambda paths, dns_sans, **kw: issued.append(list(dns_sans)))
    with monkeypatch.context() as patch:
        reads = settings_fixture.fail_once(patch, bad)
        try:
            state, _cmd, said = svc._network_extend_console(CAMP, ip=CAMP_IP, extra_dns=["box.local"])
        except config.ConfigError as exc:                                       # the Apply's own refusal
            state, said = "error", str(exc)
    assert len(reads) >= bad and state == answer and ("config/local.toml" in said) is (bad != 3)
    after = config.load_config(box.paths).webserver
    if bad < 3:
        assert after == before
    else:
        assert after.allowed_cidrs == (HOME, CAMP) and {"box.lan", "box.local"} <= set(after.dns_sans)
    assert _lets_in(box)["console"] == ([HOME, CAMP] if answer == "applied" else [HOME])
    assert len(issued) == renewed and all("box.lan" in names for names in issued)


@pytest.mark.parametrize("told", [open_network.kept, lambda svc: open_network.open_there(svc, HOME).get("unsure")],
                         ids=["after a Forget", "after a join"])
def test_a_read_that_fails_once_hides_nothing_that_is_open(box, monkeypatch, told):
    svc = _opened(box, access=NO_LOGIN)
    assert open_network.open_there(svc, HOME)["open"] == "LHPC"
    svc._invalidate_config()
    reads = settings_fixture.fail_once(monkeypatch, 1)
    assert told(svc) and reads


def test_nothing_is_said_to_be_closed_while_the_settings_do_not_read(box):
    svc = _opened(box)
    settings_fixture.spoil(box.paths.runtime_root)
    assert open_network.why_not(svc) == open_network.why_not(svc, first=True)
    assert open_network.why_not(svc) == f"{open_network.UNREAD}; compare with LHPC's own lhpc/data/defaults.toml."
    assert "stays open to its addresses" in open_network.kept(svc)


def test_a_disk_that_fills_up_meanwhile_leaves_no_half_of_the_opening_saved(box, monkeypatch):
    svc, write, written = _opened(box, pages={PAGE: (LOGIN, HOME)}), config._atomic_write, []

    def full_after_one(paths, path, text, mode=0o644):
        if written:
            raise OSError(28, "No space left on device")
        write(paths, path, text, mode)
        written.append(path)
    monkeypatch.setattr(config, "_atomic_write", full_after_one)
    assert _let_in(svc) == "applied"
    saved = config.load_config(box.paths)
    assert [CAMP in s.allowed_cidrs for s in (saved.webserver, saved.stackweb[PAGE])] == [True, True]


def test_an_opened_network_counts_as_asked(box, monkeypatch):
    svc = _opened(box)
    monkeypatch.setattr(svc, "network_view", lambda: _view(("cable", "eth0", "192.168.1.5/24", ""), ("wifi", "wlan0", "192.168.7.50/24", "Camp")))
    assert open_network.asked(svc) == [] and _let_in(svc) == "applied"
    assert open_network.asked(svc) == [f"Camp|{CAMP}"]
    _let_in(svc)
    assert open_network.asked(svc) == [f"Camp|{CAMP}"]
    open_network._asked_path(svc).write_text("{broken")
    assert open_network.asked(svc) == []


def test_a_network_view_that_fails_does_not_undo_the_opening(box, monkeypatch):
    svc = _opened(box)
    monkeypatch.setattr(svc, "network_view", lambda: 1 / 0)
    assert _let_in(svc) == "applied" and _lets_in(box) == {"console": [HOME, CAMP]}


def test_a_firewall_that_waits_is_said_and_its_apply_finishes_the_opening(box, monkeypatch):
    svc = _opened(box)
    gate = [(False, "waits", ["sudo bash /rt/firewall-apply.sh"])]
    monkeypatch.setattr(svc, "firewall_gate_activation", lambda ports, action_hint="": gate[0])
    assert svc._network_extend_console(CAMP)[:2] == ("pending", "sudo bash /rt/firewall-apply.sh")
    assert _lets_in(box) == {"console": [HOME]}
    gate[0] = (True, "", [])
    assert svc.webserver_apply(automatic=True).ok and _lets_in(box) == {"console": [HOME, CAMP]}


# ---- the answer to a question

def _camped(svc, monkeypatch, address="192.168.7.50/24"):
    """The box is in the network Camp; nmcli's own answers are fresh ones."""
    monkeypatch.setattr(svc, "network_view", lambda: _view(("wifi", "wlan0", address, "Camp")))
    return svc


def test_a_yes_opens_all_that_was_opened_before_and_says_so(box, monkeypatch):
    svc = _camped(_opened(box, pages={PAGE: (LOGIN, HOME), OTHER: (LOGIN, "192.168.1.9/32")}), monkeypatch)
    res = open_network.open_to(svc, CAMP)
    assert res.ok and res.summary == f"Opened to {CAMP}: LHPC and Graywolf APRS @r1."
    assert _lets_in(box) == {"console": [HOME, CAMP], PAGE: [HOME, CAMP], OTHER: ["192.168.1.9/32"]}
    assert CAMP_IP in pki.server_cert_names(box.paths)[1][1]
    again = open_network.open_to(svc, CAMP)
    assert again.ok and again.summary.startswith("Already open:")


def test_a_network_that_the_box_has_left_is_not_opened(box, monkeypatch):
    """The page still shows the question, from the view it was built with."""
    svc = _opened(box)
    monkeypatch.setattr(svc, "_net_view_invalidate", lambda: _camped(svc, monkeypatch, "192.168.9.50/24"))
    _camped(svc, monkeypatch)
    assert [q["cidr"] for q in open_network.questions(svc)] == [CAMP]
    res = open_network.open_to(svc, CAMP)
    assert not res.ok and "not in the network" in res.summary and _lets_in(box) == {"console": [HOME]}


@pytest.mark.parametrize("approved, opens", [((), False), ((OTHER, "console"), False), ((PAGE,), True)])
def test_what_has_no_login_opens_only_under_its_own_name(box, monkeypatch, approved, opens):
    svc = _camped(_opened(box, pages={PAGE: (LOGIN, HOME)}), monkeypatch)
    config.save_stackweb_config(box.paths, PAGE, access_mode=NO_LOGIN)               # since the question was shown
    box.apply()
    res = open_network.open_to(svc, CAMP, approved)
    assert res.ok is opens and ("could open Graywolf APRS @r1 without a login" in res.summary) is not opens
    assert _lets_in(box) == dict.fromkeys(["console", PAGE], [HOME, CAMP] if opens else [HOME])


@pytest.mark.parametrize("console, says", [((HOME,), f"Opened to {CAMP}: LHPC."), ((HOME, CAMP), f"Nothing was opened to {CAMP}.")])
def test_what_loses_its_login_after_the_check_stays_closed_and_the_answer_says_so(box, monkeypatch, console, says):
    svc, look = _camped(_opened(box, console=console, pages={PAGE: (LOGIN, HOME)}), monkeypatch), open_network.networks

    def changed_right_after(svc, view):
        found = look(svc, view)
        config.save_stackweb_config(box.paths, PAGE, access_mode=NO_LOGIN)
        box.apply()
        return found
    monkeypatch.setattr(open_network, "networks", changed_right_after)
    res = open_network.open_to(svc, CAMP)
    assert _lets_in(box) == {"console": [HOME, CAMP], PAGE: [HOME]}
    assert res.summary == says and res.ok is (HOME == console[-1])
    assert res.details[0] == "Not opened: Graywolf APRS @r1 (no login, which the question did not say)."


def _saved_while_the_yes_waits(box, monkeypatch, **page):
    """The page's settings, saved by somebody else after the check and before the yes writes."""
    let_in = open_network.let_in

    def later(*args):
        config.save_stackweb_config(box.paths, PAGE, **page)
        box.apply()
        return let_in(*args)
    monkeypatch.setattr(open_network, "let_in", later)


@pytest.mark.parametrize("join", [False, True], ids=["Home's answer", "a join"])
def test_a_page_that_is_made_local_meanwhile_is_not_named_as_opened(box, monkeypatch, join):
    svc = _camped(_opened(box, pages={PAGE: (LOGIN, HOME)}), monkeypatch)
    _saved_while_the_yes_waits(box, monkeypatch, mode="local")
    out = {"cidr": CAMP, "address": CAMP_IP}
    if join:
        svc._net_open_console(out, [])
    says = out["opened"] if join else open_network.open_to(svc, CAMP).summary
    assert "LHPC" in says and "Graywolf" not in says and _lets_in(box) == {"console": [HOME, CAMP]}


@pytest.mark.parametrize("op", ["connect", "ap"])
def test_a_page_that_is_opened_while_the_helper_works_is_not_opened_there_too(box, monkeypatch, op):
    """The tick opens nothing else than what stood beside it; a join takes up to a minute."""
    svc = _camped(_opened(box, pages={PAGE: (LOGIN, HOME)}), monkeypatch)
    svc._system.fs.files["/proc/uptime"] = "100.0 200.0\n"
    monkeypatch.setattr("lhpc.core.lifecycle.Lifecycle._real_spawn", lambda *a, **kw: radios_fixture.NO_PID)
    monkeypatch.setattr("lhpc.core.lifecycle.current_boot_id", lambda: "boot-1")
    assert svc._net_hand_over({"op": op, "uuid": "u", "allow_console": True}, "") == ""
    pages = json.loads(svc._net_pending_path().read_text())["pages"]
    config.save_stackweb_config(box.paths, OTHER, port=8452, mode="lan", access_mode=LOGIN, allowed_cidrs=[HOME])
    box.apply()
    svc._net_open_console(out := {"cidr": CAMP, "address": CAMP_IP}, [], first=op == "ap", pages=pages)
    assert out["console"] == "applied" and _lets_in(box) == {"console": [HOME, CAMP], PAGE: [HOME, CAMP], OTHER: [HOME]}


def test_what_stays_closed_is_named_also_while_the_firewall_waits(box, monkeypatch):
    svc = _camped(_opened(box, pages={PAGE: (LOGIN, HOME)}), monkeypatch)
    _saved_while_the_yes_waits(box, monkeypatch, access_mode=NO_LOGIN)
    monkeypatch.setattr(svc, "firewall_gate_activation", lambda ports, action_hint="": (False, "waits", ["sudo bash /rt/firewall-apply.sh"]))
    res = open_network.open_to(svc, CAMP)
    assert not res.ok and "not all is open to" in res.summary and any("Not opened: Graywolf APRS @r1" in d for d in res.details)


def test_a_join_that_opens_only_a_page_does_not_call_it_the_console(box):
    svc = _opened(box, console=None, pages={PAGE: (LOGIN, HOME)})
    state, _cmd, says = svc._network_extend_console(CAMP, ip=CAMP_IP)
    assert state == "applied" and _lets_in(box) == {PAGE: [HOME, CAMP]} and CAMP in says and "console" not in says


def test_a_yes_leaves_a_console_closed_that_was_never_opened(box, monkeypatch):
    svc = _camped(_opened(box, console=None, pages={PAGE: (LOGIN, HOME)}), monkeypatch)
    assert open_network.open_to(svc, CAMP).summary == f"Opened to {CAMP}: Graywolf APRS @r1."
    assert _lets_in(box) == {PAGE: [HOME, CAMP]}


def test_what_has_no_login_and_is_open_there_already_asks_nothing(box, monkeypatch):
    svc = _camped(_opened(box, pages={PAGE: (NO_LOGIN, HOME, CAMP)}), monkeypatch)
    assert open_network.open_to(svc, CAMP).ok and _lets_in(box)["console"] == [HOME, CAMP]


def test_an_answer_that_cannot_be_saved_is_told(box, monkeypatch):
    svc = _camped(_opened(box), monkeypatch)
    with monkeypatch.context() as full:
        full.setattr(open_network.runtime_fs, "atomic_write", create_autospec(open_network.runtime_fs.atomic_write, side_effect=OSError(28, "No space left")))
        res = open_network.not_now(svc, CAMP)
    assert not res.ok and "asks again" in res.summary and [q["cidr"] for q in open_network.questions(svc)] == [CAMP]
    assert open_network.not_now(svc, CAMP).ok and open_network.questions(svc) == []


def test_the_same_answer_again_does_not_write_the_file_again(box, monkeypatch):
    svc = _camped(_opened(box), monkeypatch)
    assert open_network.not_now(svc, CAMP).ok
    write = create_autospec(open_network.runtime_fs.atomic_write)
    monkeypatch.setattr(open_network.runtime_fs, "atomic_write", write)
    assert open_network.not_now(svc, CAMP).ok and not write.called


def test_the_file_keeps_the_last_100_answers_and_no_other_network_loses_its_own(box, monkeypatch):
    svc = _camped(_opened(box), monkeypatch)
    old = [f"Net{n}|10.0.{n}.0/24" for n in range(100)]
    open_network.runtime_fs.atomic_write(svc._paths, open_network._asked_path(svc), json.dumps(old), 0o600)
    assert open_network.not_now(svc, CAMP).ok
    *kept, new = open_network.asked(svc)
    assert kept == old[1:] and new.endswith(f"|{CAMP}")


def test_not_now_after_the_box_has_left_the_network_says_that_home_asks_again(box, monkeypatch):
    svc = _camped(_opened(box), monkeypatch)
    assert [q["cidr"] for q in open_network.questions(svc)] == [CAMP]
    _camped(svc, monkeypatch, "192.168.9.50/24")
    res = open_network.not_now(svc, CAMP)
    _camped(svc, monkeypatch)
    assert not res.ok and "asks again" in res.summary and [q["cidr"] for q in open_network.questions(svc)] == [CAMP]


def test_a_yes_that_waits_for_the_firewall_names_the_command(box, monkeypatch):
    svc = _camped(_opened(box), monkeypatch)
    monkeypatch.setattr(svc, "firewall_gate_activation", lambda ports, action_hint="": (False, "waits", ["sudo bash /rt/firewall-apply.sh"]))
    res = open_network.open_to(svc, CAMP)
    assert not res.ok and res.summary.startswith("Saved, but") and res.next_commands == ["sudo bash /rt/firewall-apply.sh"]
    assert _lets_in(box) == {"console": [HOME]}


def test_settings_that_wait_for_an_apply_refuse_the_yes(box, monkeypatch):
    _opened(box)
    _save(box, console=(HOME, "10.0.0.0/8"))
    res = open_network.open_to(_camped(box.svc(), monkeypatch), CAMP)
    assert not res.ok and "Press Apply" in res.summary and CAMP not in box.svc().config().webserver.allowed_cidrs


# ---- other commands that open, or leave open

@pytest.mark.parametrize("mode, stays", [("lan", True), ("local", False)])
def test_a_console_back_on_loopback_names_the_pages_that_stay_open(box, mode, stays):
    _save(box, pages={PAGE: (NO_LOGIN, HOME)})
    config.save_stackweb_config(box.paths, PAGE, mode=mode)
    box.apply()
    res = box.svc().webserver_disable_remote()
    box.apply()
    assert _lets_in(box) == ({PAGE: [HOME]} if stays else {})
    assert "remote access to the console off" in res.summary and (PAGE in " ".join(res.details)) is stays


@pytest.mark.parametrize("access", [LOGIN, NO_LOGIN])
def test_a_page_that_is_opened_again_names_its_kept_networks(box, access):
    svc = _opened(box, pages={PAGE: (access, HOME, "10.0.0.0/8")})
    shut = svc.stack_web_configure(PAGE, mode="local")
    assert shut.ok and "lets in" not in " ".join(shut.details)
    res = svc.stack_web_configure(PAGE, mode="lan", confirm=True, confirm_public=access == NO_LOGIN)
    said = [line for line in res.details if "lets in" in line]
    assert res.ok and len(said) == 1 and HOME in said[0] and "10.0.0.0/8" in said[0]
    assert ("without a login" in said[0]) is (access == NO_LOGIN)


# ---- before the switch

def _switches(svc, monkeypatch):
    """Every nmcli call that a join or the access point makes from now on."""
    calls = []
    monkeypatch.setattr(svc, "_nmcli", lambda args, *a, **kw: calls.append(list(args)) or (1, "", "no answer"))
    monkeypatch.setattr(svc, "_network_authorized", lambda: True)
    monkeypatch.setattr("lhpc.core.ap_switch.actions", lambda svc: {"connect", "ap"})
    monkeypatch.setattr("lhpc.core.net_devices.join_card", lambda *a: ("wlan0", ""))
    return calls


@pytest.mark.parametrize("ready", [True, False], ids=["applied", "saved, not applied"])
@pytest.mark.parametrize("tick", [{"allow_console": True}, {"allow_console": False}, {}], ids=["ticked", "not ticked", "not asked"])
def test_a_tick_that_cannot_work_stops_the_join_before_the_box_leaves_its_network(box, monkeypatch, ready, tick):
    svc = _opened(box)
    if not ready:
        _save(box, console=(HOME, "10.0.0.0/8"))
        svc = box.svc()
    calls = _switches(svc, monkeypatch)
    monkeypatch.setattr(svc, "_net_console_gate", lambda: (True, "", []))
    res = svc.network_connect(ssid="Camp", psk="x", apply=True, **tick)
    stopped = tick.get("allow_console", False) and not ready
    assert not res.ok and ("Press Apply" in res.summary and "clear the tick" in res.summary) is stopped
    assert any(c[:2] == ["connection", "add"] for c in calls) is not stopped


def test_the_outcome_names_what_opened_now_and_not_what_was_open(box, monkeypatch):
    svc = _opened(box, console=(HOME, CAMP), pages={PAGE: (NO_LOGIN, HOME)})
    out = {"cidr": CAMP, "address": "192.168.7.50/24"}
    svc._net_open_console(out, [PAGE])
    assert (out["console"], out["opened"], out["without_login"]) == ("applied", "Graywolf APRS @r1", ["Graywolf APRS @r1"])
    svc._net_open_console(out, [PAGE])
    assert (out["console"], out["opened"]) == ("applied", "")
    monkeypatch.setattr(svc, "_network_extend_console", lambda *a, **kw: ("refused", "", "no"))
    svc._net_open_console(again := {**out, "cidr": "10.0.0.0/8"}, [PAGE])
    assert again["opened"] == ""


def test_a_yes_to_pages_that_are_no_longer_opened_to_networks_does_not_say_that_all_is_open(box, monkeypatch):
    """The page that the question named was set to local meanwhile; the console, which it did not name, stays closed."""
    svc = _camped(_opened(box, pages={PAGE: (LOGIN, HOME)}), monkeypatch)
    res = open_network.open_to(svc, CAMP, only=[PAGE])
    assert res.ok and res.summary == f"Opened to {CAMP}: Graywolf APRS @r1." and "has changed" not in " ".join(res.details)
    svc = _camped(_opened(box), monkeypatch)
    res = open_network.open_to(svc, CAMP, only=[PAGE])
    assert not res.ok and res.summary == f"Nothing was opened to {CAMP}." and f"lhpc network --open {CAMP}" in " ".join(res.details)
    assert _lets_in(box)["console"] == [HOME]
