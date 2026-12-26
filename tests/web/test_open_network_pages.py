"""The pages on which LHPC is opened to a network: what they name, what they warn of, and what their buttons then do."""
from __future__ import annotations

import nginx_fixture
import pytest
import radios_fixture
from htmlq import parse

from lhpc.core import ap_switch, config, net_devices, open_network
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ActionResult, ControllerService

HOME, CAMP = "192.168.1.0/24", "192.168.7.0/24"
PAGE = "graywolf@r1"


@pytest.fixture
def svc(tmp_path, monkeypatch):
    """A box that may join a Wi-Fi on its card wlan0."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    radios_fixture.write(tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(svc, "_nmcli", lambda args, *_a, **_k: (0, "", "") if args[-1] in ("--active", "show") else (1, "", ""))
    monkeypatch.setattr(ap_switch, "actions", lambda svc: {"connect", "ap", "ap-on"})
    monkeypatch.setattr(net_devices, "join_card", lambda *a: ("wlan0", ""))
    monkeypatch.setattr(net_devices, "wifi_card", lambda svc: "wlan0")
    return svc


def _page_open(svc, access):
    config.save_stackweb_config(svc._paths, PAGE, port=8451, mode="lan", access_mode=access, allowed_cidrs=[HOME])


@pytest.fixture
def asked(svc, web, csrf):
    def ask(op="connect", **form):
        c = web(service_factory=lambda: svc)
        doc = parse(c.post(f"/network/{op}", data={"_csrf": csrf(c), **form}).get_data(as_text=True))
        [tick] = doc.find("input", name="allow_console")
        return doc, tick, " ".join(doc.text.split())
    return ask


def _opens_meshcore_too(paths):
    """Another window opens MeshCore's page, which has a login, to the home network."""
    config.save_stackweb_config(paths, "meshcore@r2", port=8455, mode="lan", access_mode="auth-everywhere", allowed_cidrs=[HOME])


@pytest.fixture
def answered(svc, asked, web, csrf, monkeypatch):
    """Asks on the page of `op`, lets `meanwhile` happen and says yes there: (was it started, the page that comes)."""
    monkeypatch.setattr(ap_switch.net_devices, "choice", lambda view, for_ap: [{"device": "wlan0", "label": "Wi-Fi"}])

    def answer(op, ticked=True, meanwhile=lambda: None):
        name, started = {"connect": "network_connect", "ap": "network_ap_now"}[op], []
        plan = getattr(svc, name)
        monkeypatch.setattr(svc, name, lambda *a, **k: (started.append(k) or ActionResult(True, "started")) if k.get("apply") else plan(*a, **k))
        doc, _tick, _text = asked(op, ssid="Camp")
        sent = {e["name"]: e["value"] or "" for e in doc.find("input") if e["type"] == "hidden"}
        meanwhile()
        c = web(service_factory=lambda: svc)
        said = c.post(f"/network/{op}", data={**sent, "_csrf": csrf(c), "confirmed": "yes", **({"allow_console": "1"} if ticked else {})},
                      follow_redirects=True).get_data(as_text=True)
        return bool(started), said
    return answer


@pytest.mark.parametrize("op", ["connect", "ap"])
@pytest.mark.parametrize("ticked, changed", [(True, True), (True, False), (False, True)],
                         ids=["ticked", "ticked, nothing changed", "not ticked"])
def test_an_old_question_does_not_open_a_page_that_it_did_not_name(svc, answered, op, ticked, changed):
    _page_open(svc, "auth-everywhere")
    nginx_fixture.console_open(svc, HOME)

    def meanwhile():
        _opens_meshcore_too(svc._paths)
        nginx_fixture.runs_saved(svc)
        svc._invalidate_config()
    started, said = answered(op, ticked, meanwhile if changed else lambda: None)
    assert started is not (ticked and changed)
    assert ("What the tick opens changed after this page was opened" in said) is (ticked and changed)


def test_the_first_access_points_tick_works_on_a_box_that_never_had_an_apply(svc, answered):
    assert open_network.tick(svc, first=True)["opens"] != open_network.tick(svc)["opens"]
    assert answered("ap")[0]


@pytest.mark.parametrize("own_ap", [True, False], ids=["on the access point's card", "beside it"])
def test_the_join_page_names_what_its_tick_opens_and_the_tick_is_off(svc, asked, monkeypatch, own_ap):
    monkeypatch.setattr(svc, "network_supported", lambda: own_ap)
    if own_ap:
        monkeypatch.setattr(svc, "_nm_active", lambda *a, **k: {"uuid": "A", "name": svc.AP_PROFILE, "device": "wlan0", "address": ""})
    _page_open(svc, "auth-everywhere")
    nginx_fixture.console_open(svc, HOME)
    doc, tick, text = asked(ssid="Camp")
    assert not tick.has_attr("checked") and not tick.has_attr("disabled") and doc.by_id("without-login") is None
    assert "Also open LHPC and my opened stacks to this network" in text
    assert "That is LHPC and Graywolf APRS @r1, each with its login" in text
    assert "The tick opens nothing else" in text and "stays closed" not in text      # an app's own port may be open beside it
    [red] = [e for e in doc.find("div") if "unless-ticked" in (e["class"] or "").split()]
    assert "LHPC does not open itself to Camp" in red.text and ("over SSH" in red.text) is own_ap
    assert ["the AP goes down" in b.text for b in doc.find("button") if "Yes, join now" in b.text] == [own_ap]


@pytest.mark.parametrize("own_ap", [True, False], ids=["on the access point's card", "beside it"])
@pytest.mark.parametrize("access", ["auth-everywhere", "no-auth"])
def test_the_join_page_says_in_red_that_the_tick_does_not_open_the_console_when_it_opens_pages_only(svc, asked, monkeypatch, own_ap, access):
    monkeypatch.setattr(svc, "network_supported", lambda: own_ap)
    if own_ap:
        monkeypatch.setattr(svc, "_nm_active", lambda *a, **k: {"uuid": "A", "name": svc.AP_PROFILE, "device": "wlan0", "address": ""})
    _page_open(svc, access)
    nginx_fixture.console_open(svc, "192.168.1.7/32")                                   # one device, no network
    doc, _tick, _text = asked(ssid="Camp")
    [red] = [e for e in doc.find("div") if "depnote-bad" in (e["class"] or "").split() and "tick" in e.text.lower()]
    said = " ".join(red.text.split())
    assert "unless-ticked" not in red["class"].split() and "the console and" not in said      # it stays while the box is ticked
    assert ("but not the console" if access == "no-auth" else "With and without the tick LHPC does not open itself to Camp") in said
    assert ("get in only at the box itself" in said) is own_ap


@pytest.mark.parametrize("console, page, label, names", [
    (HOME, None, "Also open LHPC and my", "That is LHPC, with its login"), (None, "auth-everywhere", "Also open my", "That is Graywolf APRS @r1, with its login")])
def test_lhpc_is_named_only_when_it_opens_itself(svc, asked, console, page, label, names):
    if page:
        _page_open(svc, page)
    nginx_fixture.console_open(svc, console) if console else nginx_fixture.runs_saved(svc)
    _doc, _tick, text = asked(ssid="Camp")
    assert label in text and names in text


@pytest.mark.parametrize("ready, why", [("never opened", "is not open to any network yet"), ("not applied", "Press Apply on the Webserver page first")])
@pytest.mark.parametrize("access", ["local-open-remote-auth", "no-auth"])
def test_a_tick_that_cannot_work_is_greyed_out_and_says_why(svc, asked, ready, why, access):
    if ready == "not applied":
        nginx_fixture.console_open(svc, HOME, access_mode=access)
        config.save_webserver_config(svc._paths, allowed_cidrs=[HOME, "10.0.0.0/8"])
        svc._invalidate_config()
    _doc, tick, text = asked(ssid="Camp")
    assert tick.has_attr("disabled") and not tick.has_attr("checked") and why in text


def test_a_red_box_stands_alone(svc, asked):
    """What has no login: one red box, with the tick in it, and it stays when the tick is set."""
    _page_open(svc, "no-auth")
    nginx_fixture.console_open(svc, HOME)
    doc, tick, text = asked(ssid="Camp")
    red = doc.by_id("without-login")
    assert not tick.has_attr("checked") and doc.within(red).find("input", name="allow_console")
    assert "everybody in this Wi-Fi could open Graywolf APRS @r1." in text and "Also open LHPC and my opened stacks" in red.text
    assert not [e for e in doc.find("div") if "unless-ticked" in (e["class"] or "").split()]


@pytest.mark.parametrize("access", ["local-open-remote-auth", "no-auth"])
@pytest.mark.parametrize("ready", [True, False], ids=["applied", "saved, not applied"])
def test_the_access_points_tick_is_on_at_first_unless_an_apply_waits(svc, asked, monkeypatch, access, ready):
    """A console that was never opened is named too: this tick opens it."""
    monkeypatch.setattr(ap_switch.net_devices, "choice", lambda view, for_ap: [{"device": "wlan0", "label": "Wi-Fi"}])
    config.save_webserver_config(svc._paths, access_mode=access)
    nginx_fixture.runs_saved(svc)
    if not ready:
        config.save_webserver_config(svc._paths, port=9443)
        svc._invalidate_config()
    doc, tick, text = asked("ap")
    assert (tick.has_attr("checked"), tick.has_attr("disabled")) == (ready, not ready)
    assert (open_network.UNAPPLIED in text) is not ready
    assert (doc.by_id("without-login") is not None) is (access == "no-auth")
    assert ("everybody on this access point could open the console." in text) is (access == "no-auth")


@pytest.mark.parametrize("page, names", [(True, "LHPC and Graywolf APRS @r1"), (False, "LHPC")], ids=["an opened page", "the console alone"])
def test_the_access_points_tick_names_the_pages_that_it_opens_too(svc, asked, monkeypatch, page, names):
    monkeypatch.setattr(ap_switch.net_devices, "choice", lambda view, for_ap: [{"device": "wlan0", "label": "Wi-Fi"}])
    if page:
        _page_open(svc, "auth-everywhere")
    nginx_fixture.console_open(svc, HOME)
    _doc, _tick, text = asked("ap")
    assert f"opens {names} to devices on the access point" in text


@pytest.mark.parametrize("access, brackets", [("no-auth", f"({HOME}, no login)"), ("auth-everywhere", f"({HOME})")])
@pytest.mark.parametrize("applied", [False, True], ids=["no record", "applied"])
def test_the_access_points_question_names_a_page_that_its_first_apply_opens(svc, asked, monkeypatch, access, brackets, applied):
    """Such a page is only saved, and the Apply opens it to its own networks, not only to the access point."""
    monkeypatch.setattr(ap_switch.net_devices, "choice", lambda view, for_ap: [{"device": "wlan0", "label": "Wi-Fi"}])
    _page_open(svc, access)
    if applied:
        nginx_fixture.runs_saved(svc)
    doc, tick, _text = asked("ap")
    said = doc.by_id("only-saved")
    assert not tick.has_attr("disabled") and (said is None) is applied
    assert applied or f"Graywolf APRS @r1 {brackets}" in " ".join(said.text.split())


# ---- Home's question

@pytest.fixture
def home(tmp_path, monkeypatch, web, csrf):
    """Home of a box whose console and page are open at home (`access`: the page's), now in the network `address`. `ask`
    answers its question, `see` reads Home, `at` moves the box."""
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    radios_fixture.write(tmp_path)
    box = nginx_fixture.Box(tmp_path)

    class Home:
        nginx = box.nginx

        def at(self, address, **more):
            view = {"ap": "", "mode": "client", "devices": [{"kind": "wifi", "device": "wlan0", "address": address, "network": "Camp", "label": "Wi-Fi"}], **more}
            monkeypatch.setattr(ControllerService, "network_view", lambda self: view)

        def lists(self, *console, page=(HOME,), access="auth-everywhere", console_access="local-open-remote-auth", apply=True):
            config.save_webserver_config(box.paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=list(console), access_mode=console_access)
            config.save_stackweb_config(box.paths, PAGE, port=8451, mode="lan", access_mode=access, allowed_cidrs=list(page))
            if apply:
                box.apply()

        def opens_meshcore_too(self):
            _opens_meshcore_too(box.paths)
            box.apply()

        def see(self):
            """(the page, the question or None)"""
            got = self.c.get("/")
            doc = parse(got.get_data(as_text=True))
            assert got.status_code == 200 and doc.find("div", **{"data-card": "card-ws"})      # Home itself, with or without a question
            return doc, doc.by_id("new-network-1")

        def open_now(self):
            return open_network.open_now(box.svc())

        def ask(self, answer, **form):
            """What the button `answer` of the question sends."""
            sent = self.form()
            return self.c.post("/new-network", data={**sent, "answer": answer, **form})

        def form(self):
            doc, q = self.see()
            q = doc.within(q)
            sent = {e["name"]: e["value"] for e in q.find("input")}
            assert [b["value"] for b in q.find("button", name="answer")] == ["open", "later"]
            return sent

        def camp(self):
            return box.nginx.loaded.count(f"allow {CAMP};")

    out = Home()
    out.lists(HOME)
    out.at("192.168.7.50/24")
    out.c = web(service_factory=box.svc)
    out.csrf = csrf
    return out


def test_home_asks_once_in_a_new_network_and_not_now_opens_nothing(home):
    doc, q = home.see()
    assert f"New network Camp ({CAMP})" in q.text and "No login" not in q.text
    assert "Open LHPC and your opened stacks to it?" in q.text and "LHPC and Graywolf APRS @r1, each with its login" in " ".join(q.text.split())
    assert "Nothing else is opened." in q.text and "stays closed" not in q.text
    assert home.ask("later").status_code == 302
    doc, q = home.see()
    assert q is None and doc.find("div", **{"data-card": "card-ws"}) and "Not opened to" in doc.text
    assert home.camp() == 0


def test_open_in_an_old_window_opens_nothing_that_its_question_did_not_name(home):
    old = home.form()
    home.opens_meshcore_too()
    home.c.post("/new-network", data={**old, "answer": "open"})
    doc, q = home.see()
    assert q and "What opens there changed after this page was opened" in doc.text and home.camp() == 0
    assert "MeshCore" in q.text and home.ask("open").status_code == 302 and home.camp() == 3


def test_a_page_that_is_opened_right_after_the_check_stays_closed_there(home, monkeypatch):
    real = open_network.open_to
    monkeypatch.setattr(open_network, "open_to", lambda *a, **kw: home.opens_meshcore_too() or real(*a, **kw))
    assert home.ask("open").status_code == 302 and home.camp() == 2
    _, opened, pages = home.see()[0].text.partition(f"Opened to {CAMP}:")
    pages = pages.partition(".")[0]
    assert opened and "LHPC" in pages and "Graywolf" in pages and "MeshCore" not in pages, pages


@pytest.mark.parametrize("answer", ["open", "later"])
def test_an_answer_counts_only_for_the_network_that_the_page_named(home, answer):
    """Another Wi-Fi with the same addresses, joined after the page was opened."""
    old = home.form()
    home.at("192.168.7.50/24", devices=[{"kind": "wifi", "device": "wlan0", "address": "192.168.7.50/24", "network": "Cafe", "label": "Wi-Fi"}])
    home.c.post("/new-network", data={**old, "answer": answer})
    doc, q = home.see()
    assert q and "New network Cafe" in q.text and "changed after this page was opened" in doc.text and home.camp() == 0


def test_open_lets_the_network_in_and_home_does_not_ask_again_when_it_is_removed(home):
    assert home.ask("open").status_code == 302
    doc, q = home.see()
    assert q is None and f"Opened to {CAMP}: LHPC and Graywolf APRS @r1." in doc.text and home.camp() == 2
    home.lists(HOME)                                                       # taken out by hand on the Webserver page
    assert home.camp() == 0 and home.see()[1] is None
    home.at("192.168.9.50/24")
    assert "192.168.9.0/24" in home.see()[1].text


@pytest.mark.parametrize("address, page, asks", [
    ("192.168.1.5/24", (HOME,), False), ("192.168.1.5/24", ("10.5.0.0/16",), False), ("10.5.0.9/24", ("10.5.0.0/16",), False),
    ("134.61.9.8/16", (HOME,), False), ("172.20.5.50/24", (HOME,), True)],
    ids=["at home", "at home, a page only in the workshop", "in the workshop", "public addresses", "new"])
def test_home_asks_only_in_a_private_network_that_nothing_lets_in(home, address, page, asks):
    home.lists(HOME, page=page)
    home.at(address)
    assert (home.see()[1] is not None) is asks


def test_a_box_in_two_new_networks_is_asked_about_each(home):
    """A cable beside the Wi-Fi: an answer leaves the other question."""
    cable = {"kind": "cable", "device": "eth0", "address": "10.0.2.15/24", "network": "Wired", "label": "Cable"}
    wifi = {"kind": "wifi", "device": "wlan0", "address": "192.168.7.50/24", "network": "Camp", "label": "Wi-Fi"}
    home.at("192.168.7.50/24", devices=[cable, wifi])
    doc, q = home.see()
    assert "10.0.2.0/24" in q.text and CAMP in doc.by_id("new-network-2").text
    home.ask("later")
    assert CAMP in home.see()[1].text and home.see()[0].by_id("new-network-2") is None


def test_home_does_not_ask_while_other_settings_wait_for_an_apply(home):
    home.lists(HOME, "10.0.0.0/8", apply=False)
    assert home.see()[1] is None


def test_a_network_that_cannot_be_read_costs_home_only_the_question(home):
    assert home.see()[1] is not None
    home.at("no address")
    doc, q = home.see()
    assert q is None and doc.find("div", **{"data-card": "card-ws"})


def test_an_answer_needs_the_forms_token(home):
    assert home.ask("open", _csrf="x").status_code == 400
    assert home.camp() == 0 and home.see()[1] is not None


def test_what_has_no_login_stands_in_red_above_the_buttons_and_opens_with_them(home):
    home.lists(HOME, access="no-auth")
    doc, q = home.see()
    [red] = doc.within(q).find("div", class_="depnote-bad")
    assert "could open Graywolf APRS @r1." in red.text and "with its login" not in q.text and home.form()["without_login"] == PAGE
    home.ask("open")
    assert home.camp() == 2


def test_an_old_page_does_not_open_what_lost_its_login_since(home):
    page = home.form()
    home.lists(HOME, access="no-auth")
    home.c.post("/new-network", data={**page, "answer": "open"})
    doc, q = home.see()
    assert home.camp() == 0 and q is not None and "could open Graywolf APRS @r1 without a login" in doc.text


@pytest.mark.parametrize("headers, later", [({"X-LHPC-Peer": "remote"}, True), ({}, False)], ids=["through nginx", "at the box"])
def test_a_restart_of_nginx_waits_for_the_answer_that_it_would_cut(home, monkeypatch, headers, later):
    seen = []
    monkeypatch.setattr(ControllerService, "webserver_apply", lambda self, **kw: seen.append(kw.get("restart_later", False)) or ActionResult(True, "ok"))
    home.c.post("/new-network", data={**home.form(), "answer": "open"}, headers=headers)
    assert seen == [later]


# ---- Home's red line

def _red(home):
    doc, _q = home.see()
    line = doc.by_id("open-now")
    return line and " ".join(line.text.split())


def test_home_says_in_red_what_everybody_in_a_network_with_the_same_addresses_can_open(home):
    """Allowed at home, then a foreign network with the range of home, joined on the desktop."""
    home.lists(HOME, access="no-auth")
    home.at("192.168.1.50/24")
    assert f"Everybody in the network Camp ({HOME}) can open Graywolf APRS @r1." in _red(home)
    assert home.open_now() == [{"name": "Camp", "cidr": HOME, "part": "", "pages": "Graywolf APRS @r1"}]
    assert "depnote-bad" in home.see()[0].by_id("open-now")["class"]
    home.at("192.168.7.50/24")
    assert _red(home) is None


@pytest.mark.parametrize("address, page, says, part", [
    ("192.168.1.50/22", (HOME,), f"Devices in the network Camp (192.168.0.0/22) with an address in {HOME} can open Graywolf APRS @r1.", HOME),
    ("192.168.1.50/24", ("192.168.1.0/26", "192.168.1.64/26", "192.168.1.200/32"), "with an address in 192.168.1.0/25 can open", "192.168.1.0/25"),
    ("192.168.9.50/22", (HOME,), None, None)], ids=["a wider network", "two halves of a half", "no address in common"])
def test_the_red_line_says_which_part_of_a_network_can_open_it(home, address, page, says, part):
    home.lists(HOME, page=page, access="no-auth")
    home.at(address)
    red = _red(home)
    assert red is None if says is None else says in red and "Everybody" not in red
    assert [row["part"] for row in home.open_now()] == ([part] if part else [])


def test_the_red_line_keeps_what_everybody_can_open_apart_from_what_a_part_can(home):
    home.lists(HOME, console_access="no-auth", page=("192.168.1.0/25",), access="no-auth")
    home.at("192.168.1.50/24")
    red = _red(home)
    assert f"Everybody in the network Camp ({HOME}) can open LHPC." in red
    assert f"Devices in the network Camp ({HOME}) with an address in 192.168.1.0/25 can open Graywolf APRS @r1." in red


@pytest.mark.parametrize("page, access", [((HOME,), "auth-everywhere"), (("192.168.1.9/32",), "no-auth")], ids=["a login", "one device"])
def test_home_has_no_red_line_when_no_network_is_let_in_without_a_login(home, page, access):
    home.lists(HOME, page=page, access=access)
    home.at("192.168.1.50/24")
    assert _red(home) is None


def test_the_red_line_follows_what_nginx_runs_not_what_is_saved(home):
    home.at("192.168.1.50/24")
    home.lists(HOME, access="no-auth", apply=False)
    assert _red(home) is None
    home.lists(HOME, access="no-auth")
    home.lists(HOME, access="auth-everywhere", apply=False)
    assert "Graywolf APRS @r1" in _red(home)
    home.nginx.loaded = home.nginx.loaded.replace("listen 0.0.0.0:", "listen 127.0.0.1:")       # started for the box alone
    assert _red(home) is None
    home.nginx.loaded = ""                                                 # nginx stopped
    assert _red(home) is None


def test_the_red_line_names_the_console_and_each_network(home):
    home.lists(HOME, CAMP, access="no-auth", console_access="no-auth")
    cable = {"kind": "cable", "device": "eth0", "address": "192.168.1.50/24", "network": "Wired", "label": "Cable"}
    wifi = {"kind": "wifi", "device": "wlan0", "address": "192.168.7.50/24", "network": "Camp", "label": "Wi-Fi"}
    home.at("", devices=[cable, wifi])
    red = _red(home)
    assert f"Wired ({HOME}) can open LHPC and Graywolf APRS @r1." in red and f"Camp ({CAMP}) can open LHPC." in red
    assert [(row["cidr"], row["pages"]) for row in home.open_now()] == [(HOME, "LHPC and Graywolf APRS @r1"), (CAMP, "LHPC")]


def test_a_network_that_cannot_be_read_costs_home_only_the_red_line(home):
    home.lists(HOME, access="no-auth")
    home.at("no address")
    assert _red(home) is None and home.see()[0].find("div", **{"data-card": "card-ws"})
