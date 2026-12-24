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
    return {"home": False, "authorized": True, "mode": "off", "active": {}, "ethernet": {}, "stored": [], "preferred": {},
            "hostname": "shack-pc", "ap": "lhpc-ap" if over.get("home") else "", "cuts": {}, "outcome": {}, "scan": [], "pending": False, "devices": [], "card": "wlan0", "can": "ok",
            "uplink": None, "ap_ssid": "", "ap_cidr": "10.42.0.0/24", "ap_cidr_confirm": "change-ap-subnet", **over}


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
], ids=["nothing", "a card without a network", "a network NetworkManager does not manage"])
def test_the_summary_says_offline_only_without_any_address(panel, devices, pills):
    seg = panel(_view(can="unmanaged", devices=devices))
    assert [p.text for p in seg.within(seg.find("summary")[0]).find("span")] == pills


@pytest.mark.parametrize("can, says", [("none", "without a Wi-Fi card"), ("unmanaged", "NetworkManager does not manage"),
                                       ("blocked", "switched off"), ("no-ap", "cannot be an access point")])
def test_a_box_whose_card_cannot_be_an_access_point_shows_why_and_no_action(panel, csrf, can, says):
    seg = panel(_view(can=can, devices=[_row("cable", "eth0", "192.168.1.9/24")]))
    assert says in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert seg.find("form") == []
    c = panel.client
    for op in ("scan", "connect", "prefer", "forget", "retry", "ap", "ap-cidr"):
        assert c.post(f"/network/{op}", data={"_csrf": csrf(c)}).status_code == 404, op


HOTSPOT = {"ap": "lhpc-hotspot", "ap_ssid": "shack-pc"}


@pytest.mark.parametrize("over, says, forms, button", [
    ({}, "not set up yet", ["ap"], "Switch access point on…"),
    ({**HOTSPOT}, "Off · name shack-pc", ["ap", "ap-cidr"], "Switch access point on…"),
    ({**HOTSPOT, "mode": "ap", "active": {"name": "lhpc-hotspot", "device": "wlan0", "address": "10.42.0.1/24"}},
     "On · name shack-pc · 10.42.0.1/24", ["ap-cidr"], None),
    ({**HOTSPOT, "mode": "ap", "ap_restart": {"old": "10.42.0.0/24", "new": "10.43.0.0/24"}},
     "still runs on 10.42.0.0/24", ["ap", "ap-cidr"], "Restart the AP on 10.43.0.0/24…"),
], ids=["not made yet", "off", "on", "on another subnet"])
def test_a_pc_whose_card_can_be_an_access_point_offers_it(panel, csrf, over, says, forms, button):
    seg = panel(_view(devices=[_row("wifi", "wlan0")], **over))
    assert says in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert sorted(f["action"].rpartition("/")[2] for f in seg.find("form")) == forms
    assert [b.text for b in seg.find("button", value="slot-net-ap")] == ([button] if button else [])
    for op in ("scan", "connect", "prefer", "forget", "retry"):
        assert panel.client.post(f"/network/{op}", data={"_csrf": csrf(panel.client)}).status_code == 404, op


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
                "cuts": {}, **plan})
        monkeypatch.setattr(ControllerService, "network_ap_now", ap_now)
        panel(_view(devices=[_row("wifi", "wlan0")]))
        return panel.client.post("/network/ap", data={"_csrf": csrf(panel.client), **(form or {})})
    post.done = done
    return post


def _inputs(doc):
    return {i["name"]: i for i in doc.find("input") if i["name"] in ("ssid", "psk", "allow_console")}


def test_the_question_asks_for_name_and_password_once(ask):
    doc = parse(ask(cuts={"network": "HomeWiFi", "joins": True}).get_data(as_text=True))
    fields = _inputs(doc)
    assert (fields["ssid"]["value"], fields["psk"]["value"], fields["allow_console"].has_attr("checked")) == ("shack-pc", "", True)
    assert "cuts HomeWiFi, the only connection" in " ".join(doc.by_id("network-cuts").text.split()) and ask.done == []
    doc = parse(ask(make=False).get_data(as_text=True))                    # an access point that is there already
    assert list(_inputs(doc)) == ["allow_console"] and doc.by_id("network-cuts") is None


def test_the_answer_switches_with_the_given_name_and_password(ask):
    r = ask({"confirmed": "yes", "ssid": " Shack ", "psk": "a pass word", "allow_console": "1"})
    assert r.status_code in (302, 303) and ask.done == [{"ssid": "Shack", "psk": "a pass word", "allow_console": True}]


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


NET = {"type": "802-11-wireless", "autoconnect": False, "priority": "0", "preferred": False}
HOME = {"home": True, "ap_ssid": "zero2w-ref", "devices": [_row("wifi", "wlan0")],
        "stored": [{**NET, "uuid": "U1", "name": "HomeNet"}, {**NET, "uuid": "U2", "name": "Club", "preferred": True}],
        "preferred": {"uuid": "U2", "ssid": "Club"}, "scan": [{"ssid": "Other", "signal": 60, "security": "WPA2"}]}
STORED = [("connect", ("uuid",)), ("prefer", ("on", "uuid")), ("forget", ("uuid",))]


@pytest.mark.parametrize("mode, only_here", [
    ("ap", [("retry", ())]),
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


def test_without_the_authorization_a_box_with_its_own_access_point_shows_the_command(panel):
    seg = panel(_view(**HOME, authorized=False, install="sudo install the-rule"))
    assert "sudo install the-rule" in seg.text and seg.find("form") == []
