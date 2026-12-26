"""W17 NA through the console: the Network panel's AP subnet field posts to /network/ap-cidr, the one apply
(network_set_ap_cidr). The right phrase stores the setting; a missing or wrong phrase stores nothing; the panel
shows the effective subnet. Network support is forced (as the CO-16 panel tests do); nmcli is never run."""
from __future__ import annotations

import json
from unittest.mock import patch

import htmlq
import pytest

from lhpc.core import config as cfgmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core import net_devices
from lhpc.core.services import ActionResult, ControllerService


@pytest.fixture
def box(tmp_path, web):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    no_wifi_on = {("nmcli", *ControllerService._NM_ACTIVE): CommandResult(0, "", ""),
                  ("nmcli", "-t", "-f", net_devices._NM_FIELDS, "device", "show"): CommandResult(0, "", ""),
                  ("nmcli", "-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"):
                      CommandResult(0, "U1:lhpc-ap:802-11-wireless:yes:0\n", ""),
                  ("nmcli", "-g", "connection.interface-name", "connection", "show", "U1"): CommandResult(0, "\n", ""),
                  ("nmcli", "-g", "connection.interface-name,ipv4.method,ipv4.addresses", "connection", "show", "lhpc-ap"):
                      CommandResult(0, "\nshared\n\n", "")}
    svc = ControllerService(system=FakeSystem(files={"/proc/uptime": "100.0 200.0\n"}, commands=no_wifi_on).system,
                            paths=Paths(runtime_root=tmp_path))
    with patch.object(ControllerService, "_ap_profile", lambda self: "lhpc-ap"), \
            patch.object(ControllerService, "_network_authorized", lambda self: True):
        yield svc, web(service_factory=lambda: svc)


def _stored(svc):
    svc._invalidate_config()
    return cfgmod.load_config(svc._paths).network.ap_cidr


@pytest.mark.parametrize("phrase, stored", [(None, "10.43.0.0/24"), ("", "10.42.0.0/24"), ("wrong", "10.42.0.0/24")],
                         ids=["right-phrase", "no-phrase", "wrong-phrase"])
def test_the_panel_post_stores_only_with_the_phrase(box, csrf, phrase, stored):
    svc, c = box
    if phrase is None:                                     # the service's own phrase, read at run time
        phrase = type(svc).AP_CIDR_CONFIRM
    r = c.post("/network/ap-cidr", data={"_csrf": csrf(c), "ap_cidr": "10.43.0.0/24", "confirm_phrase": phrase})
    assert r.status_code in (302, 303)
    assert _stored(svc) == stored


def test_the_panel_post_needs_csrf(box):
    svc, c = box
    assert c.post("/network/ap-cidr", data={"ap_cidr": "10.43.0.0/24",
                                            "confirm_phrase": "change-ap-subnet"}).status_code == 400
    assert _stored(svc) == "10.42.0.0/24"


def test_the_panel_shows_the_effective_subnet(box):
    svc, c = box
    cfgmod.set_network(svc._paths, ap_cidr="192.168.77.16/28")
    view = {**svc.network_view(), "authorized": True}
    with patch.object(ControllerService, "network_view", lambda self: view):
        doc = htmlq.parse(c.get("/stacks").get_data(as_text=True))
    form = doc.by_id("network-ap-cidr")
    assert form is not None, "no AP subnet form on the Network panel"
    assert doc.within(form).find("input", name="ap_cidr")[0]["value"] == "192.168.77.16/28"


def _panel(c, view, **changed):
    with patch.object(ControllerService, "network_view", lambda self: {**view, "authorized": True, **changed}):
        return htmlq.parse(c.get("/stacks").get_data(as_text=True))


def _ap_buttons(doc):
    return [b.text.strip() for b in doc.find("button", value="slot-net-ap")]


@pytest.mark.parametrize("mode, due, button", [
    ("ap", {"old": "10.42.0.0/24", "new": "10.43.0.0/24"}, "Restart the AP on 10.43.0.0/24…"),
    ("ap", {}, None), ("client", {}, "Start it now…")], ids=["ap-elsewhere", "ap-in-place", "client"])
def test_the_ap_restarts_from_the_panel_only_while_it_runs_on_another_subnet(box, mode, due, button):
    svc, c = box
    gap = {"saved": True, "live": True, "line": "restart it", "commands": []} if due else None
    doc = _panel(c, svc.network_view(), mode=mode, ap_auto=True, ap_restart=due, ap_firewall=gap, active={"name": "HomeNet"})
    assert doc.by_id("network-ap-cidr") is not None                    # the panel is there: its form is always shown
    assert _ap_buttons(doc) == ["On", *([button] if button else [])]
    note = doc.by_id("network-ap-restart")
    assert (due["old"] in note.text) if due else note is None
    assert doc.by_id("network-ap-firewall") is None                    # the note and the button say it already


@pytest.mark.parametrize("restart, says", [(True, "restart the AP"), (False, "start it now")])
def test_the_question_page_names_a_restart_or_a_switch(box, csrf, restart, says):
    _, c = box
    asked = ActionResult(True, "Sure?", data={"restart": restart})
    with patch.object(ControllerService, "network_ap_now", lambda self, apply=False, **_kw: asked):
        doc = htmlq.parse(c.post("/network/ap", data={"_csrf": csrf(c)}).get_data(as_text=True))
    assert [says in b.text for b in doc.find("button", class_="warnbtn")] == [True]


@pytest.mark.parametrize("op, says, never", [("ap", "Last AP start", "Last join"), ("connect", "Last join", "Last AP start"),
                                             (None, "Last join", "Last AP start")], ids=["ap", "join", "older-record"])
def test_the_last_ap_start_is_not_shown_as_a_join(box, op, says, never):
    svc, c = box
    out = {"ok": True, "uuid": "U", "address": "10.43.0.1/24", "cidr": "10.43.0.0/24", "ssid": "X", "console": "off",
           **({"op": op} if op else {})}
    for outcome in (out, {**out, "ok": False, "error": "device busy"}):
        doc = _panel(c, svc.network_view(), outcome=outcome)
        [note] = [div for div in doc.find("div", class_="depnote") for title in doc.within(div).find("strong")[:1]
                  if title.text.strip() in ("Last AP start:", "Last join:")]
        text = note.text
        assert says in text and never not in text
        assert "device busy" in text if not outcome["ok"] else "10.43.0.1/24" in text
        assert not (op == "ap" and "router" in text)


@pytest.mark.parametrize("name, op, says", [("lhpc-ap", None, "Last AP start"), ("Home", None, "Last join"), (None, None, "Last join"),
                                            ("lhpc-ap", "look", "Last look")], ids=["its AP", "its join", "a failed join", "now"])
def test_what_an_older_lhpc_did_last_keeps_its_name_after_the_update(box, name, op, says):
    svc, c = box                                                  # 0.17.5 and older wrote no "op"
    out = {"ok": bool(name), "uuid": "U1" if name == "lhpc-ap" else "U", "address": "10.42.0.1/24", "cidr": "10.42.0.0/24", "console": "off", "ssid": name, "op": op}
    path = svc._net_outcome_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({k: v for k, v in out.items() if v is not None}), encoding="utf-8")
    path.chmod(0o600)
    view = svc.network_view()
    notes = [d.text for d in _panel(c, view, outcome=view["outcome"]).find("div", class_="depnote") if says + ":" in d.text]
    assert len(notes) == 1 and ("did not open itself" in notes[0]) is (name == "Home")


def test_the_panel_post_of_default_recovers_from_a_bad_stored_value(box, csrf):
    svc, c = box
    token = csrf(c)                 # the page was open before the value went bad: every page now answers 409
    p = svc._paths.runtime_root / "config" / "local.toml"
    p.write_text('[network]\nap_cidr = "8.8.8.0/24"\n', encoding="utf-8")
    p.chmod(0o600)
    r = c.post("/network/ap-cidr", data={"_csrf": token, "ap_cidr": "default",
                                         "confirm_phrase": type(svc).AP_CIDR_CONFIRM})
    assert r.status_code in (302, 303)
    assert _stored(svc) == "10.42.0.0/24"


@pytest.mark.parametrize("stored, hint", [('[network]\nap_cidr = "8.8.8.0/24"\n', True),
                                          ('[network]\nap_cidr = 42\n', True),
                                          ('network = "x"\n', False),       # the clear refuses a non-table [network]: no hint to it
                                          (None, False)],
                         ids=["public-net", "wrong-type", "not-a-table", "other-config-error"])
def test_the_409_names_the_cli_recovery_only_for_a_bad_ap_subnet(box, stored, hint):
    svc, c = box
    if stored is None:              # any other stored-config failure keeps the plain 409
        def _broken(self):
            raise cfgmod.ConfigError("secrets.toml is readable beyond its owner")
        with patch.object(ControllerService, "config", _broken):
            r = c.get("/stacks")
    else:
        p = svc._paths.runtime_root / "config" / "local.toml"
        p.write_text(stored, encoding="utf-8")
        p.chmod(0o600)
        r = c.get("/stacks")
    assert r.status_code == 409
    line = f"lhpc network --ap-cidr default --confirm-phrase {type(svc).AP_CIDR_CONFIRM}"
    assert (line in r.get_data(as_text=True)) is hint


def test_the_panel_post_without_the_network_authorization_stores_nothing(box, csrf):
    # G1-C10: the gate of every network write (a supported box whose operator NetworkManager does not authorize)
    svc, c = box
    token = csrf(c)
    with patch.object(ControllerService, "_network_authorized", lambda self: False):
        r = c.post("/network/ap-cidr", data={"_csrf": token, "ap_cidr": "10.43.0.0/24",
                                             "confirm_phrase": type(svc).AP_CIDR_CONFIRM})
    assert r.status_code in (302, 303)
    assert _stored(svc) == "10.42.0.0/24"
