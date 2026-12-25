"""The Network panel on every box: its device table and its texts per box, and the actions a box with its own access
point has (docs/wifi-access-point.md)."""

from __future__ import annotations

import pytest
from htmlq import parse

from lhpc.core import config
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService


def _row(kind, device, address="", link="1", network="", label=""):
    return {"kind": kind, "label": label or {"cable": "Cable", "wifi": "Wi-Fi", "vpn": "VPN"}[kind], "device": device,
            "address": address, "link": link, "network": network, "can_ap": True}


def _view(**over):
    return {"home": False, "authorized": True, "mode": "off", "active": {}, "ethernet": {}, "stored": [],
            "hostname": "shack-pc", "ap": "lhpc-ap" if over.get("home") else "", "cuts": {}, "outcome": {}, "scan": [], "pending": False, "devices": [], "card": "wlan0", "can": "ok",
            "uplink": None, "ap_ssid": "", "ap_cidr": "10.42.0.0/24", "ap_cidr_confirm": "change-ap-subnet",
            "off_refused": "", **over}


@pytest.fixture
def panel(tmp_path, web, monkeypatch):
    """panel(view): the panel as the Apps page shows it on a console open to the network, and the client."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24"])
    c = web(service_factory=lambda: svc)

    def show(view):
        monkeypatch.setattr(svc, "network_view", lambda: view)
        monkeypatch.setattr(svc, "_ap_profile", lambda: view["ap"])
        doc = parse(c.get("/stacks").get_data(as_text=True))
        return doc.within(doc.by_id("controller-network"))
    show.client, show.paths = c, svc._paths
    return show


def _table(seg):
    rows = seg.within(seg.by_id("network-devices")).find("tr")
    return {seg.within(r).find("th")[0].text: " ".join(seg.within(r).find("td")[0].text.split()) for r in rows}


def test_the_devices_show_with_state_and_address(panel):
    seg = panel(_view(mode="client", active={"uuid": "U1", "name": "HomeWiFi", "address": "192.168.1.40/24", "device": "wlp2s0"},
                      devices=[_row("cable", "enp3s0", link="0"), _row("cable", "enp4s0", link=""),
                               _row("wifi", "wlp2s0", "192.168.1.40/24", network="HomeWiFi"), _row("vpn", "wg0", "10.8.0.2/24")]))
    table = _table(seg)
    assert table.pop("This page") == "https://shack-pc.local:8443"
    assert table.pop("Cable") == "switched off · enp4s0"           # the second port; the first is checked below
    assert table == {"Wi-Fi": "HomeWiFi · 192.168.1.40/24 · wlp2s0", "VPN": "connected · 10.8.0.2/24 · wg0"}
    assert "no cable plugged in · enp3s0" in " ".join(seg.text.split())


def test_a_joined_wifi_without_an_address_is_not_called_disconnected(panel):
    table = _table(panel(_view(devices=[_row("wifi", "wlan0", network="HomeWiFi")])))
    assert table["Wi-Fi"] == "HomeWiFi , no address · wlan0"


def test_two_cards_have_a_row_each_and_the_access_points_card_says_so(panel):
    table = _table(panel(_view(home=True, mode="ap", active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"},
                               devices=[_row("wifi", "wlan0", "10.42.0.1/24", network="lhpc-ap"), _row("wifi", "wlan1")])))
    assert table == {"Wi-Fi card 1": "used by the access point · wlan0", "Wi-Fi card 2": "not connected · wlan1",
                     "This page": "https://10.42.0.1:8443"}


def test_a_console_that_listens_only_on_the_box_shows_that_address(panel):
    config.save_webserver_config(panel.paths, bind="127.0.0.1", remote_exposed=False)
    for view in (_view(), _view(home=True, mode="ap", active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"})):
        assert _table(panel(view))["This page"] == "https://127.0.0.1:8443 · only on this box"


@pytest.mark.parametrize("devices, pills", [
    ([], ["offline", "AP off"]), ([_row("wifi", "wlan0")], ["offline", "AP off"]),
    ([_row("wifi", "wlan0", "192.168.1.7/24")], ["Wi-Fi", "AP off"]),
    ([_row("wifi", "wlan0"), {**_row("cable", "bnep0", "10.9.0.2/24"), "kind": "bluetooth", "label": "Bluetooth"}],
     ["Bluetooth", "AP off"]),
], ids=["nothing", "a card without a network", "a network NetworkManager does not manage", "Bluetooth"])
def test_the_summary_says_offline_only_without_any_address(panel, devices, pills):
    seg = panel(_view(can="unmanaged", devices=devices, uplink=next((d for d in devices if d["address"] and d["kind"] != "wifi"), None)))
    assert [p.text for p in seg.within(seg.find("summary")[0]).find("span")] == pills


@pytest.mark.parametrize("can, says", [("none", "without a Wi-Fi card"), ("unmanaged", "NetworkManager does not manage"),
                                       ("blocked", "switched off")])
def test_a_box_whose_card_cannot_be_an_access_point_shows_why_and_no_action(panel, csrf, can, says):
    seg = panel(_view(can=can, devices=[_row("cable", "eth0", "192.168.1.9/24")]))
    assert says in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert seg.find("form") == []
    c = panel.client
    for op in ("scan", "connect", "autojoin", "forget", "look", "ap", "ap-cidr"):
        assert c.post(f"/network/{op}", data={"_csrf": csrf(c)}).status_code == 404, op


def test_a_card_that_cannot_be_an_access_point_still_joins_networks(panel, csrf):
    seg = panel(_view(can="no-ap", devices=[_row("wifi", "wlan0")]))
    assert "cannot be an access point" in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert _ops(seg) == ["connect", "scan"]
    for op in ("look", "ap", "ap-cidr", "ap-off", "ap-remove"):
        assert panel.client.post(f"/network/{op}", data={"_csrf": csrf(panel.client)}).status_code == 404, op


HOTSPOT = {"ap": "lhpc-hotspot", "ap_ssid": "shack-pc"}


def _ops(seg):
    """Where the panel's forms go: the action names, with those of a button that has its own."""
    return sorted(f["action"].rpartition("/")[2] for f in seg.find("form")) + sorted(
        b["formaction"].rpartition("/")[2] for b in seg.find("button") if b.has_attr("formaction"))


@pytest.mark.parametrize("over, says, forms, button", [
    ({}, "not set up yet", ["ap", "connect", "scan"], "Switch access point on…"),
    ({**HOTSPOT, "ap_auto": True}, "On · name shack-pc Waits: it starts when no network", ["ap", "ap-cidr", "ap-off", "connect", "scan", "ap-remove"],
     "Switch access point on…"),
    ({**HOTSPOT}, "Off · name shack-pc", ["ap", "ap-cidr", "ap-off", "connect", "scan", "ap-remove"], "Switch access point on…"),
    ({**HOTSPOT, "mode": "ap", "active": {"name": "lhpc-hotspot", "device": "wlan0", "address": "10.42.0.1/24"}},
     "On · name shack-pc · 10.42.0.1/24", ["ap-cidr", "ap-off", "connect", "ap-remove"], None),
    ({**HOTSPOT, "mode": "ap", "ap_restart": {"old": "10.42.0.0/24", "new": "10.43.0.0/24"}},
     "still runs on 10.42.0.0/24", ["ap", "ap-cidr", "ap-off", "connect", "ap-remove"], "Restart the AP on 10.43.0.0/24…"),
], ids=["not made yet", "waits", "off", "on", "on another subnet"])
def test_a_pc_whose_card_can_be_an_access_point_offers_it(panel, csrf, over, says, forms, button):
    seg = panel(_view(devices=[_row("wifi", "wlan0")], **over))
    assert says in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert _ops(seg) == forms
    assert ("Switch access point off…" in [b.text for b in seg.find("button")]) is (over.get("mode") == "ap")
    assert [b.text for b in seg.find("button", value="slot-net-ap")] == ([button] if button else [])
    if not over:
        assert panel.client.post("/network/look", data={"_csrf": csrf(panel.client)}).status_code == 404


@pytest.mark.parametrize("home, joins, more", [(False, True, False), (False, False, True), (True, False, False)],
                         ids=["a PC", "a PC that does not join it again by itself", "a box with home rules"])
def test_the_panel_warns_before_the_only_connection_is_cut(panel, home, joins, more):
    view = _view(home=home, mode="client", devices=[_row("wifi", "wlan0", "192.168.1.40/24", network="HomeWiFi")],
                 active={"uuid": "U1", "name": "HomeWiFi", "device": "wlan0", "address": "192.168.1.40/24"})
    assert panel(view).by_id("network-cuts") is None
    warned = panel({**view, "cuts": {"network": "HomeWiFi", "joins": joins}}).by_id("network-cuts")
    assert "cuts HomeWiFi, the only connection of this box" in " ".join(warned.text.split())
    assert ("does not join it again" in " ".join(warned.text.split())) is more
    assert "depnote-bad" in warned["class"]


@pytest.fixture
def ask(panel, csrf, monkeypatch):
    """ask(form, refused): the page that answers a press of "Switch access point on…" on a PC, and what was switched."""
    done = []

    def post(form=None, refused=None, **plan):
        def ap_now(self, apply=False, **kw):
            if apply:
                done.append(kw)
                return refused or ActionResult(True, "switching")
            return ActionResult(True, "Switch the access point on?", data={
                "restart": False, "own": True, "make": True, "ssid": "shack-pc", "url": "https://10.42.0.1:8443",
                "cards": [{"device": "wlan0", "label": "free"}], "cuts": {}, **plan})
        monkeypatch.setattr(ControllerService, "network_ap_now", ap_now)
        panel(_view(devices=[_row("wifi", "wlan0")]))
        return panel.client.post("/network/ap", data={"_csrf": csrf(panel.client), **(form or {})})
    post.done = done
    return post


def _press(client, doc, **typed):
    """Send the confirm page's own form, as a browser does: its hidden fields, its ticked boxes and what was `typed`."""
    form = next(f for f in doc.find("form") if doc.within(f).find("input", name="confirmed"))
    sent = {i["name"]: i["value"] or "" for i in doc.within(form).find("input") if i["type"] != "checkbox" or i.has_attr("checked")}
    return client.post(form["action"], data={**sent, **typed})


def _inputs(doc):
    return {i["name"]: i for i in doc.find("input") if i["name"] in ("ssid", "psk", "allow_console")}


def test_the_question_asks_for_name_and_password_once(ask):
    doc = parse(ask(cuts={"card": "wlan0", "network": "HomeWiFi", "joins": True}).get_data(as_text=True))
    fields = _inputs(doc)
    assert (fields["ssid"]["value"], fields["psk"]["value"], fields["allow_console"].has_attr("checked")) == ("shack-pc", "", True)
    assert "cuts HomeWiFi, the only connection" in " ".join(doc.by_id("network-cuts").text.split()) and ask.done == []
    assert "lhpc network --ap off" in [c.text for c in doc.find("code")]                   # a way back without the page
    doc = parse(ask(make=False).get_data(as_text=True))                    # an access point that is there already
    assert list(_inputs(doc)) == ["allow_console"] and doc.by_id("network-cuts") is None


def test_the_question_of_the_boxs_own_access_point_warns_in_red_too(panel, csrf, monkeypatch):
    cut = {"network": "HomeWiFi", "joins": False}
    monkeypatch.setattr(ControllerService, "network_ap_now", lambda self, apply=False, **kw: ActionResult(
        True, "Switch?", data={"restart": False, "cuts": cut}))
    panel(_view(**HOME, mode="client"))
    warned = parse(panel.client.post("/network/ap", data={"_csrf": csrf(panel.client)}).get_data(as_text=True)).by_id("network-cuts")
    assert "depnote-bad" in warned["class"] and "cuts HomeWiFi, the only connection" in " ".join(warned.text.split())
    assert "stays without it" in " ".join(warned.text.split()) and "Pick another card" not in warned.text


def test_the_answer_switches_with_the_given_name_and_password(panel, ask):
    r = _press(panel.client, parse(ask().get_data(as_text=True)), ssid=" Shack ", psk="a pass word")
    assert r.status_code in (302, 303) and ask.done == [{"ssid": "Shack", "psk": "a pass word", "allow_console": True, "without_login": False,
                                                              "card": ""}]


CARDS = [{"device": "wlan1", "label": "free"}, {"device": "wlan0", "label": "connected to HomeWiFi"}]


def _options(doc, field):
    seg = doc.within(doc.by_id(field))
    return [(o["value"], o.text) for o in seg.find("option")]


def test_two_cards_give_a_choice_and_a_refusal_keeps_it(ask):
    cut = {"card": "wlan0", "network": "HomeWiFi", "joins": True}
    doc = parse(ask(cards=CARDS, cuts=cut).get_data(as_text=True))
    assert _options(doc, "network-ap-card") == [("wlan1", "wlan1 (free)"), ("wlan0", "wlan0 (connected to HomeWiFi)")]
    assert doc.by_id("network-ap-card")["aria-label"] == "Wi-Fi card"
    says = " ".join(doc.by_id("network-cuts").text.split())
    assert "on the Wi-Fi card wlan0 this cuts HomeWiFi" in says and "Pick another card" in says and "no internet" not in says
    assert parse(ask().get_data(as_text=True)).by_id("network-ap-card") is None                     # one card: no choice
    doc = parse(ask({"confirmed": "yes", "card": "wlan0"}, refused=ActionResult(False, "no"), cards=CARDS).get_data(as_text=True))
    assert ask.done[-1]["card"] == "wlan0"
    assert [o["value"] for o in doc.find("option") if o.has_attr("selected")] == ["wlan0"]


def test_with_two_cards_a_join_names_its_card_and_scan_stays(panel, csrf, monkeypatch):
    calls = []

    def connect(self, *, apply=False, **kw):
        calls.append((apply, kw["card"]))
        return ActionResult(kw["card"] != "wlan9", "Join?", data={"own_ap": False, "card": kw["card"]})
    monkeypatch.setattr(ControllerService, "network_connect", connect)
    on = {"home": True, "mode": "ap", "active": {"uuid": "A", "name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"}}
    devices = [_row("wifi", "wlan0", "10.42.0.1/24", network="lhpc-ap"), _row("wifi", "wlan1", "192.168.7.5/24", network="Club")]
    stored = {"stored": [{**NET, "uuid": "U2", "name": "Club", "autoconnect": True, "active": True}]}
    seg = panel(_view(**on, **stored, devices=devices, join_cards=CARDS))
    texts = [b.text for b in seg.find("button")]
    assert "Scan for networks" in texts and not [t for t in texts if t.startswith("Look")]
    assert [p.text for p in seg.find("span", class_="pill-ok")][:2] == ["Club", "AP on"]
    assert _options(seg, "network-join-card")[0] == ("wlan1", "wlan1 (free)")
    assert "connected now" in seg.text and "Waits" not in " ".join(seg.text.split())
    off = panel(_view(**{**on, "mode": "client", "active": {**on["active"], "uuid": "U2", "name": "Club", "device": "wlan1"}}, **stored,
                      devices=devices, join_cards=CARDS, scan=[{"ssid": "Club", "signal": 70, "security": "WPA2"}]))
    assert "On again after the next restart" in off.text
    asks = [[e["name"] for e in off.within(f).find("select")] for f in off.find("form") if f["action"].endswith("/connect")]
    assert asks == [[], ["card"], ["card"]], "a stored network keeps its card; a typed and a scanned one ask for it"
    assert [s["aria-label"] for s in off.find("select")] == ["Wi-Fi card", "Wi-Fi card for Club"]
    own = {**on, "home": False, "ap": "lhpc-hotspot", "stored": [{**NET, "uuid": "U2", "name": "Club", "autoconnect": True}]}
    assert ["After switching off" in panel(_view(**own, devices=d)).text for d in (devices[:1], devices)] == [True, False]
    one = panel(_view(**on, **stored, devices=devices[:1], join_cards=CARDS[1:]))
    alone = panel(_view(home=True, mode="client", ap_auto=True, **stored, devices=devices[:1], join_cards=CARDS[1:], scan=[{"ssid": "Club", "signal": 70, "security": "WPA2"}]))
    assert not alone.find("select") and "Waits: it starts when no network" in " ".join(alone.text.split())
    assert one.by_id("network-join-card") is None and "Scan for networks" not in [b.text for b in one.find("button")]
    form = {"_csrf": csrf(panel.client), "ssid": "Club"}
    page = panel.client.post("/network/connect", data={**form, "card": "wlan1"}).get_data(as_text=True)
    assert [i["value"] for i in parse(page).find("input") if i["name"] == "card"] == ["wlan1"] and "the AP goes down" not in page
    _press(panel.client, parse(page))
    assert panel.client.post("/network/connect", data={**form, "card": "wlan9"}).status_code in (302, 303)
    assert calls == [(False, "wlan1"), (True, "wlan1"), (False, "wlan9")]


def test_a_refusal_asks_again_with_its_command_and_an_empty_password(ask):
    refused = ActionResult(False, "The rules are not live", next_commands=["sudo apply-the-firewall"])
    page = ask({"confirmed": "yes", "ssid": "Shack", "psk": "a pass word"}, refused=refused).get_data(as_text=True)
    doc, fields = parse(page), _inputs(parse(page))
    text = " ".join(doc.by_id("network-refused").text.split())
    assert "The rules are not live" in text and "sudo apply-the-firewall" in page and "password again" in page
    assert (fields["ssid"]["value"], fields["psk"]["value"], fields["allow_console"].has_attr("checked")) == ("Shack", "", False)
    assert "a pass word" not in page


def test_a_refused_access_point_that_exists_keeps_its_name_on_the_page(ask):
    page = ask({"confirmed": "yes"}, refused=ActionResult(False, "no"), make=False, ssid="Shack").get_data(as_text=True)
    assert "join the Wi-Fi Shack" in " ".join(parse(page).text.split())


NET = {"type": "802-11-wireless", "autoconnect": False, "priority": "0"}
HOME = {"home": True, "ap_ssid": "zero2w-ref", "devices": [_row("wifi", "wlan0")],
        "stored": [{**NET, "uuid": "U1", "name": "HomeNet"}, {**NET, "uuid": "U2", "name": "Club", "autoconnect": True}],
        "scan": [{"ssid": "Other", "signal": 60, "security": "WPA2"}]}
STORED = [("connect", ("uuid",)), ("autojoin", ("on", "uuid")), ("forget", ("uuid",))]


@pytest.mark.parametrize("mode, only_here", [
    ("ap", [("look", ()), ("ap-off", ())]),
    ("client", [("ap", ()), ("scan", ()), ("connect", ("allow_console", "ssid"))]),        # the last: Join of a scanned one
])
def test_a_box_with_its_own_access_point_keeps_every_action(panel, mode, only_here):
    # The forms of the panel before it came to every box, with the fields each one sends.
    active = {"ap": {"name": "lhpc-ap"}, "client": {"uuid": "U1", "name": "HomeNet"}}[mode]
    seg = panel(_view(**HOME, mode=mode, active={**active, "device": "wlan0", "address": "10.0.0.2/24"}))
    forms = sorted((f["action"].rpartition("/")[2],
                    tuple(sorted({i["name"] for i in seg.within(f).find("input")} - {"_csrf", "return"})))
                   for f in seg.find("form"))
    assert forms == sorted([("ap-cidr", ("ap_cidr", "confirm_phrase")), ("connect", ("allow_console", "ssid")),
                            *STORED, *STORED, *only_here])
    joins = [b for b in seg.find("button") if b.has_attr("form")]
    assert [(b["form"], b.text) for b in joins] == [("network-join", "Join…")]        # its button stands beside Scan
    assert seg.by_id("network-join")["action"].endswith("/connect")
    assert all(seg.within(f).find("input", name="_csrf")[0]["value"] for f in seg.find("form"))


def test_without_the_authorization_a_box_with_its_own_access_point_shows_the_command(panel):
    seg = panel(_view(**HOME, authorized=False, install="sudo install the-rule"))
    assert "sudo install the-rule" in seg.text and seg.find("form") == []


@pytest.mark.parametrize("home", [True, False], ids=["a box with home rules", "a PC"])
def test_the_panel_says_why_the_access_point_cannot_go_off_except_at_the_box(panel, monkeypatch, home):
    view = _view(home=home, mode="ap", ap="lhpc-ap" if home else "lhpc-hotspot", off_refused="it is the only way to this box",
                 active={"name": "x", "device": "wlan0"}, devices=[_row("wifi", "wlan0", "10.42.0.1/24")])
    at_box = panel(view)
    assert "ap-off" in _ops(at_box) and at_box.by_id("network-off-refused") is None
    assert ("ap-remove" in _ops(at_box)) is not home
    monkeypatch.setitem(panel.client.environ_base, "HTTP_X_LHPC_PEER", "remote")
    away = panel(view)
    assert "it is the only way to this box" in away.by_id("network-off-refused").text
    assert not {"ap-off", "ap-remove"} & set(_ops(away))


@pytest.mark.parametrize("peer, at_box", [("remote", False), ("loopback", True)])
@pytest.mark.parametrize("op, button", [("ap-off", "Yes, switch it off now"), ("ap-remove", "Yes, remove it now")])
def test_off_and_remove_ask_first_and_know_who_is_at_the_box(panel, csrf, monkeypatch, op, button, peer, at_box):
    calls = []

    def off(self, *, remove=False, apply=False, at_box=False):
        calls.append((remove, apply, at_box))
        return ActionResult(True, "Sure?", details=["  [warn] devices are cut off"])
    monkeypatch.setattr(ControllerService, "network_ap_off", off)
    panel(_view(**HOTSPOT, mode="ap", devices=[_row("wifi", "wlan0")]))
    form, c = {"_csrf": csrf(panel.client)}, panel.client
    monkeypatch.setitem(c.environ_base, "HTTP_X_LHPC_PEER", peer)
    doc = parse(c.post(f"/network/{op}", data=form).get_data(as_text=True))
    assert "devices are cut off" in doc.text and button in [b.text for b in doc.find("button")]
    assert _press(c, doc).status_code in (302, 303)
    assert calls == [(op == "ap-remove", False, at_box), (op == "ap-remove", True, at_box)]


def test_forgetting_the_network_in_use_asks_first(panel, csrf, monkeypatch):
    calls = []

    def forget(self, uuid, ask=False):
        calls.append((uuid, ask))
        return ActionResult(True, "Forget 'HomeNet'?", data={"ask": ask}, details=["  [warn] the connection ends"])
    monkeypatch.setattr(ControllerService, "network_forget", forget)
    seg = panel(_view(**{**HOME, "stored": [{**HOME["stored"][0], "active": True}, HOME["stored"][1]]}, mode="client",
                      active={"uuid": "U1", "name": "HomeNet", "device": "wlan0"}))
    assert [b.text for b in seg.find("button") if b.text.startswith("Forget")] == ["Forget…", "Forget"]
    form = {"_csrf": csrf(panel.client), "uuid": "U1"}
    doc = parse(panel.client.post("/network/forget", data=form).get_data(as_text=True))
    assert "the connection ends" in doc.text and [i["value"] for i in doc.find("input") if i["name"] == "uuid"] == ["U1"]
    assert _press(panel.client, doc).status_code in (302, 303)
    assert calls == [("U1", True), ("U1", False)]


def test_auto_join_is_switched_from_the_networks_row_and_off_asks_when_no_way_in_is_left(panel, csrf, monkeypatch):
    done = []

    def autojoin(self, uuid, on, ask=False):
        done.append((uuid, on, ask))
        return ActionResult(True, "Switch Auto-join off?", data={"ask": True}, details=["  [warn] no way in"]) if ask and not on else \
            ActionResult(True, "done")

    monkeypatch.setattr(ControllerService, "network_autojoin", autojoin)
    seg = panel(_view(stored=[{**NET, "uuid": "U1", "name": "Club"}, {**NET, "uuid": "U2", "name": "Shack", "autoconnect": True}],
                      devices=[_row("wifi", "wlan0")]))
    rows = [seg.within(li) for li in seg.find("li") if seg.within(li).find("form")]
    assert [("Auto-join" in [p.text for p in row.find("span", class_="pill-ok")], row.find("button")[1].text) for row in rows] == [
        (False, "Auto-join"), (True, "Stop Auto-join")]
    for row in rows:
        form = {i["name"]: i["value"] for i in row.within(row.find("form")[1]).find("input")}
        page = parse(panel.client.post("/network/autojoin", data=form).get_data(as_text=True))
    assert done == [("U1", True, True), ("U2", False, True)] and "no way in" in page.text
    sent = {i["name"]: i["value"] for i in page.within(next(f for f in page.find("form") if f["action"].endswith("/autojoin"))).find("input")}
    panel.client.post("/network/autojoin", data=sent)
    assert done[2:] == [("U2", False, False)]


@pytest.mark.parametrize("mode, joins, offered", [("ap", True, True), ("ap", False, False), ("client", True, False)])
def test_the_look_is_offered_while_the_access_point_runs_and_a_network_joins_by_itself(panel, csrf, monkeypatch, mode, joins, offered):
    monkeypatch.setattr(ControllerService, "network_look_now", lambda self: ActionResult(True, "Looking for Club NOW"))
    seg = panel(_view(home=True, mode=mode, active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"},
                      stored=[{**NET, "uuid": "U1", "name": "Club", "autoconnect": joins}], devices=[_row("wifi", "wlan0")]))
    forms = [f for f in seg.find("form") if f["action"].endswith("/network/look")]
    assert len(forms) == offered
    r = panel.client.post("/network/look", data={"_csrf": csrf(panel.client)}, follow_redirects=True)
    assert "Looking for Club NOW" in r.get_data(as_text=True)


@pytest.mark.parametrize("outcome, says", [
    ({"ok": True, "op": "off"}, "Access point: switched off."),
    ({"ok": True, "op": "look", "ssid": "Club"}, "Last look: joined Club."),
    ({"ok": True, "op": "look", "ssid": ""}, "Last look: none of your networks could be joined"),
    ({"ok": True, "op": "remove", "note": "press Apply on the Webserver page"}, "Access point: removed. Still to do: press Apply"),
    ({"ok": False, "op": "remove", "error": "could not be removed"}, "could not be removed"),
])
def test_the_panel_shows_how_off_remove_and_a_look_ended(panel, outcome, says):
    text = " ".join(panel(_view(devices=[_row("wifi", "wlan0")], outcome={"uuid": "U1", "console": "off", **outcome})).text.split())
    assert says in text and "Last join" not in text and "checkbox was off" not in text


def test_the_panel_says_what_a_join_left_to_do(panel):
    outcome = {"uuid": "U1", "op": "connect", "ok": True, "console": "off", "ssid": "Club", "address": "192.168.7.5/24"}
    seg = panel(_view(devices=[_row("wifi", "wlan0")], outcome={**outcome, "note": "join it again"}))
    assert "joined Club (192.168.7.5/24). Still to do: join it again." in " ".join(seg.text.split())
    assert "Still to do" not in panel(_view(devices=[_row("wifi", "wlan0")], outcome=outcome)).text
