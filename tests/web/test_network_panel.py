"""The Network panel on every box: its device table and its texts per box, and the actions a box with its own access
point has (docs/wifi-access-point.md)."""

from __future__ import annotations

import pytest
from htmlq import parse

from lhpc.core import ap_switch, config, webserver
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService


def _row(kind, device, address="", link="1", network="", label=""):
    return {"kind": kind, "label": label or {"cable": "Cable", "wifi": "Wi-Fi", "vpn": "VPN"}[kind], "device": device,
            "address": address, "link": link, "network": network, "can_ap": True}


def _view(**over):
    return {"home": False, "read": True, "silent": False, "authorized": True, "mode": "off", "active": {}, "stored": [],
            "hostname": "shack-pc", "ap": "lhpc-ap" if over.get("home") else "", "cuts": {}, "outcome": {}, "scan": [], "pending": False, "devices": [], "card": "wlan0", "can": "ok",
            "uplink": None, "ap_ssid": "", "ap_cidr": "10.42.0.0/24", "ap_cidr_confirm": "change-ap-subnet",
            "looks": [c for c in over.get("stored", []) if c.get("autoconnect") and not c.get("active")], **over}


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
    show.client, show.paths, show.svc = c, svc._paths, svc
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
    assert all(part in table["Wi-Fi"] for part in ("HomeWiFi", "no address", "wlan0")) and "not connected" not in table["Wi-Fi"]


@pytest.mark.parametrize("cable, joining, pills, row, stored", [
    (False, True, ["joining HomeWiFi", "AP off"], "joining HomeWiFi · wlan0", "joining now"),
    (True, True, ["Cable", "AP off"], "joining HomeWiFi · wlan0", "joining now"),
    (True, False, ["HomeWiFi", "AP off"], "HomeWiFi, no address · wlan0", "connected now")])
def test_a_network_that_the_box_only_tries_to_join_is_not_called_connected(panel, cable, joining, pills, row, stored):
    port = [_row("cable", "eth0", "192.0.2.9/24")] if cable else []
    seg = panel(_view(mode="client", active={"uuid": "U1", "name": "HomeWiFi", "device": "wlan0", "address": ""},
                      stored=[{**NET, "uuid": "U1", "name": "HomeWiFi", "autoconnect": True, "active": True}], uplink=(port or [None])[0],
                      devices=[*port, {**_row("wifi", "wlan0", network="HomeWiFi"), "joining": joining}]))
    assert [p.text for p in seg.within(seg.find("summary")[0]).find("span")] == pills
    text = " ".join(seg.text.split())
    assert _table(seg)["Wi-Fi"].replace(" ,", ",") == row and stored in text
    assert ("connected now" in text) is not joining and ("HomeWiFi stays connected" in text) is not joining
    auto = panel(_view(mode="client", active={"uuid": "U1", "name": "HomeWiFi", "device": "wlan0", "address": ""}, home=True, ap="lhpc-ap", ap_auto=True,
                       uplink=(port or [None])[0], devices=[*port, {**_row("wifi", "wlan0", network="HomeWiFi"), "joining": joining}]))
    assert ("HomeWiFi is lost" in " ".join(auto.text.split())) is not joining


@pytest.mark.parametrize("joining", [True, False])
def test_a_second_wifi_that_has_an_address_before_its_join_is_done_is_still_joining(panel, joining):
    # NetworkManager gives the address some moments before the join is done.
    seg = panel(_view(mode="ap", active={"uuid": "A1", "name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"}, home=True, ap="lhpc-ap",
                      devices=[_row("wifi", "wlan0", "10.42.0.1/24", network="lhpc-ap"),
                               {**_row("wifi", "wlan1", "192.168.1.40/24", network="HomeWiFi"), "joining": joining}]))
    green = [p.text for p in seg.within(seg.find("summary")[0]).find("span", class_="pill-ok")]
    assert ("HomeWiFi" in green) is not joining
    assert ("use the internet of HomeWiFi" in " ".join(seg.text.split())) is not joining


def test_two_cards_have_a_row_each_and_the_access_points_card_says_so(panel):
    table = _table(panel(_view(home=True, mode="ap", active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"},
                               devices=[_row("wifi", "wlan0", "10.42.0.1/24", network="lhpc-ap"), _row("wifi", "wlan1")])))
    assert table == {"Wi-Fi card 1": "used by the access point · wlan0", "Wi-Fi card 2": "not connected · wlan1",
                     "This page": "https://10.42.0.1:8443"}


@pytest.mark.parametrize("other", [_row("wifi", "wlan1", "192.168.7.5/24", network="Club"), _row("cable", "eth0", "192.168.1.5/24")],
                         ids=["second card", "cable"])
def test_beside_the_access_point_the_page_is_at_both_addresses(panel, other):
    table = _table(panel(_view(home=True, mode="ap", active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"},
                               devices=[_row("wifi", "wlan0", "10.42.0.1/24", network="lhpc-ap"), other])))
    assert table["This page"].replace(" ", "") == "https://10.42.0.1:8443https://shack-pc.local:8443"


def test_a_console_that_listens_only_on_the_box_shows_that_address(panel):
    config.save_webserver_config(panel.paths, bind="127.0.0.1", remote_exposed=False)
    for view in (_view(), _view(home=True, mode="ap", active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"})):
        assert _table(panel(view))["This page"] == "https://127.0.0.1:8443 · only on this box"


@pytest.mark.parametrize("applied, saved, live, shows", [
    ({}, {"port": 9443}, "0.0.0.0", "https://shack-pc.local:8443"),
    ({}, {"scheme": "http", "access_mode": "no-auth"}, "0.0.0.0", "https://shack-pc.local:8443"),
    ({}, {"bind": "127.0.0.1", "remote_exposed": False}, "0.0.0.0", "https://shack-pc.local:8443"),
    ({"bind": "127.0.0.1", "remote_exposed": False}, {"bind": "0.0.0.0", "remote_exposed": True}, "127.0.0.1",
     "https://127.0.0.1:8443 · only on this box"),
], ids=["the port", "the scheme", "closed", "opened"])
def test_a_change_that_is_saved_and_not_applied_does_not_move_this_pages_address(panel, applied, saved, live, shows):
    svc = panel.svc
    config.save_webserver_config(svc._paths, **applied)
    svc._invalidate_config()
    webserver.write_evidence(svc._paths, {"effective": {}})
    webserver.record_applied(svc._paths, webserver.applied_snapshot_of(svc.config().webserver))
    svc._system.procfs.listeners[:] = [Listener("ipv4", live, 8443, 5)]
    config.save_webserver_config(svc._paths, **saved)
    svc._invalidate_config()
    assert _table(panel(_view(devices=[_row("cable", "eth0", "192.168.1.5/24")])))["This page"] == shows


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
    ({}, "not set up yet", ["ap-on", "connect", "scan"], []),
    ({**HOTSPOT, "ap_auto": True}, "Waiting · name shack-pc Starts by itself when no network", ["ap", "ap-cidr", "ap-on", "ap-remove", "connect", "scan", "ap-off"],
     ["Start it now…"]),
    ({**HOTSPOT}, "Off · name shack-pc Stays off", ["ap-cidr", "ap-on", "ap-remove", "connect", "scan"], []),
    ({**HOTSPOT, "ap_gone": True}, "On, but its Wi-Fi card is not there · name shack-pc", ["ap-cidr", "ap-on", "ap-remove", "connect", "scan", "ap-off"], []),
    ({**HOTSPOT, "mode": "ap", "active": {"name": "lhpc-hotspot", "device": "wlan0", "address": "10.42.0.1/24"}},
     "Running · name shack-pc · 10.42.0.1/24", ["ap-cidr", "ap-on", "ap-remove", "connect", "ap-off"], []),
    ({**HOTSPOT, "mode": "ap", "ap_restart": {"old": "10.42.0.0/24", "new": "10.43.0.0/24"}},
     "still runs on 10.42.0.0/24", ["ap", "ap-cidr", "ap-on", "ap-remove", "connect", "ap-off"], ["Restart the AP on 10.43.0.0/24…"]),
], ids=["not made yet", "waits", "off", "its card is gone", "on", "on another subnet"])
def test_a_pc_whose_card_can_be_an_access_point_offers_it(panel, csrf, over, says, forms, button):
    seg = panel(_view(devices=[_row("wifi", "wlan0")], **over))
    assert says in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert _ops(seg) == forms and set(forms) <= ap_switch.actions(panel.svc)                 # every button is answered
    off = "ap-off" in forms                                      # of the switch's two sides, only the other one can be pressed
    is_on = off and not over.get("ap_gone")                      # but both when its card is gone: On moves it to another one
    assert [(b.text, b.has_attr("disabled"), b["aria-pressed"]) for b in seg.within(seg.by_id("network-ap")).find("button")][:2] == [
        ("On", is_on, "true" if is_on else None), ("Off", not off, None if off else "true")]
    if over.get("ap_gone"):
        assert "On moves it to a card that is there." in seg.text and "AP on, no card" in seg.text and "AP off" not in seg.text
    assert [b.text for b in seg.find("button", value="slot-net-ap")][1:] == button
    if not over:
        assert panel.client.post("/network/look", data={"_csrf": csrf(panel.client)}).status_code == 404


@pytest.fixture
def ask(panel, csrf, monkeypatch):
    """ask(form, refused): the page that answers a press of "Start it now…" on a PC, and what was switched."""
    done = []

    def post(form=None, refused=None, **plan):
        def ap_now(self, apply=False, **kw):
            if apply:
                done.append(kw)
                return refused or ActionResult(True, "switching")
            return ActionResult(True, "Switch the access point on?", data={
                "restart": False, "own": True, "make": True, "opens": "LHPC", "ssid": "shack-pc", "url": "https://10.42.0.1:8443",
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


@pytest.mark.parametrize("joins, says, never", [(True, "it joins HomeWiFi or another network with Auto-join", "joins a network"),
                                                (False, "no other connection, it joins a network with Auto-join", "joins HomeWiFi")])
def test_the_question_says_how_to_get_back(panel, csrf, monkeypatch, joins, says, never):
    monkeypatch.setattr(ControllerService, "network_ap_now", lambda self, apply=False, **kw: ActionResult(
        True, "Start?", data={"restart": False, "cuts": {"network": "HomeWiFi", "joins": joins}}))
    panel(_view(**HOME, mode="client"))
    asked = " ".join(parse(panel.client.post("/network/ap", data={"_csrf": csrf(panel.client)}).get_data(as_text=True)).text.split())
    assert "How to get back On the Network panel: join a network, or switch the access point off" in asked
    assert says in asked and never not in asked


def test_the_answer_switches_with_the_given_name_and_password(panel, ask):
    r = _press(panel.client, parse(ask().get_data(as_text=True)), ssid=" Shack ", psk="a pass word")
    assert r.status_code in (302, 303) and ask.done == [{"ssid": "Shack", "psk": "a pass word", "allow_console": True, "without_login": [],
                                                              "card": "", "pages": [""]}]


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
    assert [p.text for p in seg.find("span", class_="pill-ok")][:2] == ["Club", "AP running"]
    assert _options(seg, "network-join-card")[0] == ("wlan1", "wlan1 (free)")
    assert "connected now" in seg.text and "Waits" not in " ".join(seg.text.split())
    off = panel(_view(**{**on, "mode": "client", "active": {**on["active"], "uuid": "U2", "name": "Club", "device": "wlan1"}}, **stored,
                      devices=devices, join_cards=CARDS, scan=[{"ssid": "Club", "signal": 70, "security": "WPA2"}]))
    assert "On again after the next restart" in off.text
    asks = [[e["name"] for e in off.within(f).find("select")] for f in off.find("form") if f["action"].endswith("/connect")]
    assert asks == [["card"], ["card"]], "a typed and a scanned network ask for the card; the joined one has no Join"
    assert [s["aria-label"] for s in off.find("select")] == ["Wi-Fi card", "Wi-Fi card for Club"]
    one = panel(_view(**on, **stored, devices=devices[:1], join_cards=CARDS[1:]))
    alone = panel(_view(home=True, mode="client", ap_auto=True, **stored, devices=devices[:1], join_cards=CARDS[1:], scan=[{"ssid": "Club", "signal": 70, "security": "WPA2"}]))
    assert not alone.find("select") and "Starts by itself when" in " ".join(alone.text.split())
    assert one.by_id("network-join-card") is None and "Scan for networks" not in [b.text for b in one.find("button")]
    form = {"_csrf": csrf(panel.client), "ssid": "Club"}
    page = panel.client.post("/network/connect", data={**form, "card": "wlan1"}).get_data(as_text=True)
    assert [i["value"] for i in parse(page).find("input") if i["name"] == "card"] == ["wlan1"] and "the AP goes down" not in page
    _press(panel.client, parse(page))
    assert panel.client.post("/network/connect", data={**form, "card": "wlan9"}).status_code in (302, 303)
    assert calls == [(False, "wlan1"), (True, "wlan1"), (False, "wlan9")]


def test_a_typed_network_can_be_ticked_as_hiding_its_name_and_the_question_carries_it(panel, csrf, monkeypatch):
    calls = []

    def connect(self, *, apply=False, hidden=False, **kw):
        calls.append((apply, hidden))
        return ActionResult(True, "Join?", data={"own_ap": False, "card": ""})
    monkeypatch.setattr(ControllerService, "network_connect", connect)
    seg = panel(_view(mode="client", scan=[{"ssid": "Club", "signal": 70, "security": "WPA2"}]))
    [typed, scanned] = [seg.within(f) for f in seg.find("form") if f["action"].endswith("/connect")]
    [tick] = typed.find("input", name="hidden")
    assert (tick["type"], tick["value"]) == ("checkbox", "1") and not tick.has_attr("checked")
    assert "This network hides its name" in typed.text and not scanned.find("input", name="hidden")
    for ticked in (True, False):
        form = {"_csrf": csrf(panel.client), "ssid": "Club", **({tick["name"]: tick["value"]} if ticked else {})}
        page = parse(panel.client.post("/network/connect", data=form).get_data(as_text=True))
        assert bool(page.find("input", name="hidden")) is ticked
        _press(panel.client, page)
        assert calls[-1] == (True, ticked)


@pytest.mark.parametrize("dot", ["", "."])                    # some refusals end with a full stop
def test_a_refusal_asks_again_with_its_command_and_an_empty_password(ask, dot):
    refused = ActionResult(False, "The rules are not live" + dot, next_commands=["sudo apply-the-firewall"])
    page = ask({"confirmed": "yes", "ssid": "Shack", "psk": "a pass word"}, refused=refused).get_data(as_text=True)
    doc, fields = parse(page), _inputs(parse(page))
    text = " ".join(doc.by_id("network-refused").text.split())
    assert "The rules are not live. " in text and "sudo apply-the-firewall" in page and "password again" in page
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
    ("ap", [("look", ()), ("ap-on", ())]),
    ("client", [("ap-on", ()), ("scan", ()), ("connect", ("ssid",))]),        # the last: Join of a scanned one
])
def test_a_box_with_its_own_access_point_keeps_every_action(panel, mode, only_here):
    # The forms of the panel before it came to every box, with the fields each one sends.
    active = {"ap": {"name": "lhpc-ap"}, "client": {"uuid": "U1", "name": "HomeNet"}}[mode]
    stored = [{**c, "password": "system"} for c in HOME["stored"]]
    seg = panel(_view(**{**HOME, "stored": stored}, mode=mode, active={**active, "device": "wlan0", "address": "10.0.0.2/24"}))
    forms = sorted((f["action"].rpartition("/")[2],
                    tuple(sorted({i["name"] for i in seg.within(f).find("input")} - {"_csrf", "return"})))
                   for f in seg.find("form"))
    assert forms == sorted([("ap-cidr", ("ap_cidr", "confirm_phrase")), ("connect", ("hidden", "ssid")),
                            *STORED, *STORED, *only_here])
    assert "password" in _ops(seg) and set(_ops(seg)) <= ap_switch.actions(panel.svc)
    joins = [b for b in seg.find("button") if b.has_attr("form")]
    assert [(b["form"], b.text) for b in joins] == [("network-join", "Join…")]        # its button stands beside Scan
    assert seg.by_id("network-join")["action"].endswith("/connect")
    assert all(seg.within(f).find("input", name="_csrf")[0]["value"] for f in seg.find("form"))


def test_without_the_authorization_a_box_with_its_own_access_point_shows_the_command(panel):
    seg = panel(_view(**HOME, authorized=False, install="sudo install the-rule"))
    assert "sudo install the-rule" in seg.text and seg.find("form") == []


@pytest.mark.parametrize("op, button", [("ap-off", "Yes, switch it off now"), ("ap-remove", "Yes, remove it now")])
def test_off_and_remove_ask_first(panel, csrf, monkeypatch, op, button):
    calls = []

    def off(self, *, remove=False, apply=False, warned=None):
        calls.append((remove, apply))
        return ActionResult(True, "Sure?", details=["  [warn] devices are cut off"])
    monkeypatch.setattr(ControllerService, "network_ap_off", off)
    panel(_view(**HOTSPOT, mode="ap", devices=[_row("wifi", "wlan0")]))
    form, c = {"_csrf": csrf(panel.client)}, panel.client
    doc = parse(c.post(f"/network/{op}", data=form).get_data(as_text=True))
    assert "devices are cut off" in doc.text and button in [b.text for b in doc.find("button")]
    assert _press(c, doc).status_code in (302, 303)
    assert calls == [(op == "ap-remove", False), (op == "ap-remove", True)]


@pytest.fixture
def switched(panel, csrf, monkeypatch):
    """The calls of On and Off; `switched.answers`: what each gives, by its name."""
    calls = []

    def call(name):
        def method(self, *, apply=False, **kw):
            calls.append((name, apply, kw))
            data, refused = post.answers.get(name, {}), post.refused if apply else ""
            return ActionResult(not refused, refused or f"{name} asked", data=data, details=["  [note] nothing is cut"])
        return method
    for name in ("on", "off"):
        monkeypatch.setattr(ControllerService, f"network_ap_{name}", call(name))

    def post(op, **form):
        return panel.client.post(f"/network/{op}", data={"_csrf": csrf(panel.client), **form})
    panel(_view(**HOTSPOT, devices=[_row("wifi", "wlan0")]))
    post.calls, post.answers, post.refused = calls, {}, ""
    return post


def test_on_and_off_while_it_waits_need_no_question(switched):
    switched.answers = {"on": {"make": False}, "off": {"runs": False}}
    for op in ("on", "off"):
        assert switched(f"ap-{op}").status_code in (302, 303)
        assert [(name, apply) for name, apply, _ in switched.calls] == [(op, False), (op, True)]
        switched.calls.clear()
    assert "Yes, remove it now" in [b.text for b in parse(switched("ap-remove").get_data(as_text=True)).find("button")]   # it deletes, so it asks
    assert [(name, apply) for name, apply, _ in switched.calls] == [("off", False)]


@pytest.mark.parametrize("over, warns", [({}, True), ({"devices": [_row("cable", "eth0", "192.168.1.5/24")]}, False),
                                         ({"ap_auto": True}, False)], ids=["the only way", "a cable", "the access point waits"])
def test_a_new_password_warns_when_a_wrong_one_would_leave_no_way_to_the_box(panel, csrf, over, warns):
    """Nothing tries it before the next join, and then no page says so any more."""
    home = {**NET, "uuid": "U1", "name": "HomeNet", "autoconnect": True, "password": "system", "user": "", "card": ""}
    panel(_view(**{**HOTSPOT, "ap_auto": False, "stored": [home], "devices": [_row("wifi", "wlan0", "192.168.1.4/24", network="HomeNet")], **over}))
    doc = parse(panel.client.post("/network/password", data={"_csrf": csrf(panel.client), "uuid": "U1"}).get_data(as_text=True))
    red = " ".join(e.text for e in doc.find("div") if "depnote-bad" in (e["class"] or "").split())
    assert "psk" in _inputs(doc)                                            # the page that asks for the new one
    assert ("A wrong password shows only when the box joins 'HomeNet' again" in red and "has no connection" in red) is warns


def test_the_boxs_own_access_point_is_not_said_to_move_to_another_card(panel):
    seg = panel(_view(home=True, ap_ssid="shack-pc", ap_gone=True, devices=[_row("wifi", "wlan1")]))
    said = seg.within(seg.by_id("network-ap")).text
    assert "starts only on that one." in said and "On moves it" not in said and "On again after" not in said


def test_off_while_it_waits_asks_when_the_box_could_be_gone_later(switched):
    switched.answers = {"off": {"runs": False, "warns": True}}
    assert "Yes, switch it off now" in [b.text for b in parse(switched("ap-off").get_data(as_text=True)).find("button")]
    assert [(name, apply) for name, apply, _ in switched.calls] == [("off", False)]


@pytest.mark.parametrize("op", ["ap-off", "ap-remove"])
def test_the_yes_to_off_carries_the_warning_it_was_given_for_and_another_one_asks_again(switched, op):
    says = "it's the <only> way & more"
    switched.answers = {"off": {"runs": False, "warns": says}}
    doc = parse(switched(op).get_data(as_text=True))
    assert doc.find("input", name="shown_warning")[0]["value"] == says and switched.calls[0][2]["warned"] == ""
    again = switched(op, confirmed="yes", shown_warning="another one")
    assert again.status_code == 200 and parse(again.get_data(as_text=True)).find("input", name="shown_warning")[0]["value"] == says
    assert switched.calls[-1][1] is True and switched.calls[-1][2]["warned"] == "another one"
    switched.answers = {"off": {}}
    assert switched(op, confirmed="yes", shown_warning=says).status_code in (302, 303)


def test_off_asks_when_a_waiting_access_point_starts_before_it_is_switched_off(switched, monkeypatch):
    calls = []

    def off(self, **kw):                               # the second call has the warning that was shown: none
        calls.append(kw)
        warns = "the only way" if kw.get("apply") and kw["warned"] == "" else ""
        return ActionResult(True, "Off?", data={"runs": bool(warns), "warns": warns})
    monkeypatch.setattr(ControllerService, "network_ap_off", off)
    page = parse(switched("ap-off").get_data(as_text=True))
    assert "Yes, switch it off now" in [b.text for b in page.find("button")] and len(calls) == 2


def test_the_first_on_asks_for_name_and_password_and_says_a_refusal_there(panel, switched):
    switched.answers = {"on": {"make": True, "own": True, "opens": "LHPC", "ssid": "shack-pc", "cards": [], "cuts": {}}}
    doc = parse(switched("ap-on").get_data(as_text=True))
    assert {"ssid", "psk"} <= set(_inputs(doc)) and "Nothing is cut" in doc.text and [a for _, a, _ in switched.calls] == [False]
    assert "Yes, switch it on" in [b.text for b in doc.find("button")] and "How to get back" not in doc.text
    switched.refused = "the password is too short"
    again = _press(panel.client, doc, ssid="Shack", psk="tiny-secret").get_data(as_text=True)
    doc = parse(again)
    assert "the password is too short" in doc.by_id("network-refused").text and "tiny-secret" not in again
    assert (_inputs(doc)["ssid"]["value"], _inputs(doc)["psk"]["value"]) == ("Shack", "")
    switched.refused = ""
    assert _press(panel.client, doc, psk="a pass word").status_code in (302, 303)
    assert switched.calls[-1] == ("on", True, {"ssid": "Shack", "psk": "a pass word", "allow_console": True, "without_login": [], "card": "", "pages": [""]})


def test_the_password_page_asks_again_after_a_refusal_and_never_shows_it(panel, csrf, monkeypatch):
    calls = []

    def password(self, uuid, psk):
        calls.append((uuid, psk))
        return ActionResult(len(psk) > 7, "changed" if len(psk) > 7 else "a Wi-Fi password has 8 to 63 characters")
    monkeypatch.setattr(ControllerService, "network_password", password)
    panel(_view(stored=[{**NET, "uuid": "U1", "name": "Club"}], devices=[_row("wifi", "wlan0")]))
    doc = parse(panel.client.post("/network/password", data={"_csrf": csrf(panel.client), "uuid": "U1"}).get_data(as_text=True))
    assert "Change the password of 'Club'?" in doc.text and calls == [] and doc.by_id("network-refused") is None
    assert _inputs(doc)["psk"]["type"] == "password"
    refused = _press(panel.client, doc, psk="tiny").get_data(as_text=True)
    doc = parse(refused)
    assert "8 to 63 characters" in doc.by_id("network-refused").text and 'value="tiny"' not in refused
    assert _press(panel.client, doc, psk="new password").status_code in (302, 303)
    assert calls == [("U1", "tiny"), ("U1", "new password")]
    gone = panel.client.post("/network/password", data={"_csrf": csrf(panel.client), "uuid": "U9"})
    assert gone.status_code in (302, 303) and calls[-1] == ("U9", "")            # not in the list: said on the panel


@pytest.mark.parametrize("over, says, change", [
    ({"password": "system"}, "stored", True),
    ({"password": "keyring"}, "in your desktop's keyring: joins only while you are logged in there", True),
    ({"password": "asked"}, "not stored, so the box cannot join it by itself", True),
    ({"password": "none"}, "stored, open network", False),
    ({"password": "other"}, "company login", False),
    ({"password": ""}, "stored", False),                                          # NetworkManager did not say
    ({"password": "system", "user": "op"}, "stored; joins only while op is logged in", True),
])
def test_a_known_network_says_where_its_password_is(panel, over, says, change):
    seg = panel(_view(stored=[{**NET, "uuid": "U1", "name": "Club", **over}], devices=[_row("wifi", "wlan0")]))
    [row] = seg.find("li")
    says_now = " ".join(seg.within(row).find("small")[0].text.split())
    assert says_now == says if says.startswith("stored") else says in says_now
    assert ("password" in {(b["formaction"] or "").rpartition("/")[2] for b in seg.within(row).find("button")}) is change


def test_forgetting_the_network_in_use_asks_first(panel, csrf, monkeypatch):
    calls = []

    def forget(self, uuid, ask=False, warned=None):
        calls.append((uuid, ask, warned))
        return ActionResult(True, "Forget 'HomeNet'?", data={"ask": ask}, details=["  [warn] the connection ends"])
    monkeypatch.setattr(ControllerService, "network_forget", forget)
    seg = panel(_view(**{**HOME, "stored": [{**HOME["stored"][0], "active": True}, HOME["stored"][1]]}, mode="client",
                      active={"uuid": "U1", "name": "HomeNet", "device": "wlan0"}))
    assert [b.text for b in seg.find("button") if b.text.startswith("Forget")] == ["Forget…", "Forget"]
    form = {"_csrf": csrf(panel.client), "uuid": "U1"}
    doc = parse(panel.client.post("/network/forget", data=form).get_data(as_text=True))
    assert "the connection ends" in doc.text and [i["value"] for i in doc.find("input") if i["name"] == "uuid"] == ["U1"]
    assert _press(panel.client, doc).status_code in (302, 303)
    assert calls == [("U1", True, None), ("U1", False, "[warn] the connection ends")]


def test_auto_join_is_switched_from_the_networks_row_and_off_asks_when_no_way_in_is_left(panel, csrf, monkeypatch):
    done = []

    def autojoin(self, uuid, on, ask=False):
        done.append((uuid, on, ask))
        return ActionResult(True, "Switch Auto-join off?", data={"ask": True}, details=["  [warn] no way in"]) if ask and not on else \
            ActionResult(True, "done")

    monkeypatch.setattr(ControllerService, "network_autojoin", autojoin)
    seg = panel(_view(stored=[{**NET, "uuid": "U1", "name": "Club"}, {**NET, "uuid": "U2", "name": "Shack", "autoconnect": True}],
                      devices=[_row("wifi", "wlan0")]))
    for li, (name, pressed) in zip(seg.find("li"), [("Club", "on"), ("Shack", "off")], strict=True):
        side = next(b for b in seg.within(li).find("button") if b["aria-label"] == f"Auto-join {name} {pressed}")
        assert [b["aria-label"] for b in seg.within(li).find("button") if b.has_attr("disabled")] == [
            f"Auto-join {name} {'off' if pressed == 'on' else 'on'}"]
        form = {i["name"]: i["value"] for i in seg.within(seg.within(li).find("form")[0]).find("input")}
        page = parse(panel.client.post("/network/autojoin", data={**form, side["name"]: side["value"]}).get_data(as_text=True))
    assert done == [("U1", True, True), ("U2", False, True)] and "no way in" in page.text
    sent = {i["name"]: i["value"] for i in page.within(next(f for f in page.find("form") if f["action"].endswith("/autojoin"))).find("input")}
    panel.client.post("/network/autojoin", data=sent)
    assert done[2:] == [("U2", False, False)]


@pytest.mark.parametrize("mode, joins, offered", [("ap", True, True), ("ap", False, False), ("client", True, False)])
def test_the_look_is_offered_while_the_access_point_runs_and_a_network_joins_by_itself(panel, csrf, monkeypatch, mode, joins, offered):
    monkeypatch.setattr(ControllerService, "network_look_now", lambda self, ask=False: ActionResult(
        True, "Look?" if ask else "Looking for Club NOW", data={"ask": ask}, details=["  [warn] the access point goes off"]))
    seg = panel(_view(home=True, mode=mode, active={"name": "lhpc-ap", "device": "wlan0", "address": "10.42.0.1/24"},
                      stored=[{**NET, "uuid": "U1", "name": "Club", "autoconnect": joins}], devices=[_row("wifi", "wlan0")]))
    forms = [f for f in seg.find("form") if f["action"].endswith("/network/look")]
    assert len(forms) == offered
    asked = parse(panel.client.post("/network/look", data={"_csrf": csrf(panel.client)}).get_data(as_text=True))
    assert [d.text for d in asked.find("div", class_="depnote-bad")] == ["Warning: the access point goes off"]
    r = panel.client.post("/network/look", data={"_csrf": csrf(panel.client), "confirmed": "yes"}, follow_redirects=True)
    assert "Looking for Club NOW" in r.get_data(as_text=True)


@pytest.mark.parametrize("over, says", [
    ({}, "right after a restart, then every 10 minutes, but not while a device is on the access point"),
    ({"uplink": {"kind": "cable", "label": "Cable"}}, "does not look for its networks by itself while Cable is connected"),
    ({"uplink": {"kind": "modem", "label": "Modem"}}, "does not look for its networks by itself while Modem is connected"),
    ({"uplink": {"kind": "usb", "label": "USB network"}}, "does not look for its networks by itself while USB network is connected"),
    ({"uplink": {"kind": "bluetooth", "label": "Bluetooth"}}, "right after a restart, then every 10 minutes"),
    ({"looks": []}, "No known network that this box can join has Auto-join on"),
    ({"looks": [], "devices": [_row("wifi", "wlan0"), _row("wifi", "wlan1")]}, "The other Wi-Fi card joins a network with Auto-join by itself"),
    ({"devices": [_row("wifi", "wlan0"), _row("wifi", "wlan1")]}, "A look switches the access point off for about half a minute"),        # it needs this card
], ids=["looks", "a cable", "a modem", "a phone on USB", "Bluetooth does not count", "none", "the other card is free", "bound to the access point's card"])
def test_the_running_access_point_says_when_the_box_looks(panel, over, says):
    club = {**NET, "uuid": "U1", "name": "Club", "autoconnect": over.get("looks") != [] or len(over) > 1}
    seg = panel(_view(**{**HOTSPOT, "mode": "ap", "active": {"name": "lhpc-hotspot", "device": "wlan0", "address": "10.42.0.1/24"},
                         "stored": [club], "devices": [_row("wifi", "wlan0")], **over}))
    text = " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert says in text and sum(t in text for t in ("every 10 minutes", "does not look", "No known network", "The other Wi-Fi")) == 1


@pytest.mark.parametrize("op", ["connect", "ap"])
@pytest.mark.parametrize("console", ["pending", "applied", "error"])
def test_a_box_that_went_back_for_the_firewall_shows_the_command_until_it_was_run(panel, op, console):
    """`applied`: the watch has completed the Apply after the command, and the next try works."""
    command = {"firewall_cmd": "sudo bash /rt/firewall-apply.sh"} if console == "pending" else {}
    seg = panel(_view(devices=[_row("wifi", "wlan0")], outcome={
        "uuid": "U1", "op": op, "ok": False, "error": "LHPC could not be opened; the box is back on HomeWiFi", "console": console, **command}))
    assert "the box is back on HomeWiFi" in seg.text
    assert seg.present("network-fw-apply") is ("then try again" in seg.text) is (console == "pending")


@pytest.mark.parametrize("outcome, says", [
    ({"ok": True, "op": "off"}, "Access point: switched off."),
    ({"ok": True, "op": "look", "ssid": "Club"}, "Last look: joined Club."),
    ({"ok": True, "op": "look", "ssid": ""}, "Last look: none of your networks could be joined"),
    ({"ok": True, "op": "remove", "note": "press Apply on the Webserver page"}, "Access point: removed. Still to do: press Apply"),
    ({"ok": True, "op": "console", "address": "10.42.0.1/24"}, "Access point: switched on; its address is 10.42.0.1/24."),
    ({"ok": False, "op": "remove", "error": "could not be removed"}, "could not be removed"),
])
def test_the_panel_shows_how_on_off_remove_and_a_look_ended(panel, outcome, says):
    text = " ".join(panel(_view(devices=[_row("wifi", "wlan0")], outcome={"uuid": "U1", "console": "off", **outcome})).text.split())
    assert says in text and "Last join" not in text and "checkbox was off" not in text


@pytest.mark.parametrize("over, shown", [
    ({"mode": "ap"}, False), ({"ap_auto": True}, False), ({}, True)], ids=["runs", "waits", "off"])
@pytest.mark.parametrize("op", ["off", "remove"])
def test_an_access_point_that_is_on_again_is_not_called_switched_off(panel, op, over, shown):
    def text(**outcome):
        view = _view(ap="lhpc-hotspot", devices=[_row("wifi", "wlan0")], outcome={"uuid": "U1", "console": "off", "op": op, **outcome}, **over)
        return " ".join(panel(view).text.split())
    assert ("Access point: " + {"off": "switched off.", "remove": "removed."}[op] in text(ok=True)) is shown
    assert "could not be done" in text(ok=False, error="could not be done")                    # one that failed stays


def test_the_panel_says_what_a_join_left_to_do(panel):
    outcome = {"uuid": "U1", "op": "connect", "ok": True, "console": "off", "ssid": "Club", "address": "192.168.7.5/24"}
    seg = panel(_view(devices=[_row("wifi", "wlan0")], outcome={**outcome, "note": "join it again"}))
    said, done = seg.text, panel(_view(devices=[_row("wifi", "wlan0")], outcome=outcome)).text
    assert all(part in said for part in ("joined Club", "192.168.7.5/24", "Still to do", "join it again"))
    assert "joined Club" in done and "Still to do" not in done
