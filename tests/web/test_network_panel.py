"""The Network panel on every box: its device table and its texts per box, and the actions a box with its own access
point has (docs/wifi-access-point.md)."""

from __future__ import annotations

import pytest
from htmlq import parse

from lhpc.core import config
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _row(kind, device, address="", link="1", network="", label=""):
    return {"kind": kind, "label": label or {"cable": "Cable", "wifi": "Wi-Fi", "vpn": "VPN"}[kind], "device": device,
            "address": address, "link": link, "network": network, "can_ap": True}


def _view(**over):
    return {"home": False, "authorized": True, "mode": "off", "active": {}, "ethernet": {}, "stored": [], "preferred": {},
            "hostname": "shack-pc", "outcome": {}, "scan": [], "pending": False, "devices": [], "card": "wlan0", "can": "ok",
            "uplink": None, "ap_ssid": "", "ap_cidr": "10.42.0.0/24", "ap_cidr_confirm": "change-ap-subnet", **over}


@pytest.fixture
def panel(tmp_path, web, monkeypatch):
    """panel(view): the panel as the Apps page shows it on a console open to the network, and the client."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24"])
    c = web(service_factory=lambda: svc)

    def show(view):
        monkeypatch.setattr(svc, "network_view", lambda: view)
        monkeypatch.setattr(svc, "network_supported", lambda: view["home"])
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
                                       ("blocked", "switched off"), ("no-ap", "cannot be an access point"),
                                       ("ok", "not set up yet")])
def test_a_box_without_its_own_access_point_shows_the_panel_and_no_action(panel, csrf, can, says):
    seg = panel(_view(can=can, devices=[_row("cable", "eth0", "192.168.1.9/24")]))
    assert says in " ".join(seg.within(seg.by_id("network-ap")).text.split())
    assert seg.find("form") == []
    c = panel.client
    for op in ("scan", "connect", "prefer", "forget", "retry", "ap", "ap-cidr"):
        assert c.post(f"/network/{op}", data={"_csrf": csrf(c)}).status_code == 404, op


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
