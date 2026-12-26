"""The System card body is four sections that fold, in order: Health (CPU..Power, the only one open by default), Managed
(Time, Net, GNSS), Autostart, its texts before the Turn on / off button (the button last), and Restart & shut down, only
when one of its buttons is offered (no empty section); the host info line stays below them. Rendered GET of Home."""
import pytest
from htmlq import parse

from lhpc.core import system_box
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


@pytest.mark.parametrize("power", [True, False])
def test_the_system_card_is_four_folding_sections(web, monkeypatch, power):
    monkeypatch.setattr(ControllerService, "power_supported", lambda self, kind: power)
    monkeypatch.delenv("INVOCATION_ID", raising=False)                      # a foreground console
    doc = parse(web().get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("sysbox"))
    body = box.find("div", class_="body")[0]
    groups = box.find("details", class_="sysgroup")
    ids = ["sys-health", "sys-managed", "sys-autostart"] + (["sys-restart"] if power else [])
    assert [g["id"] for g in groups] == ids
    assert [g["id"] for g in groups if g.has_attr("open")] == ["sys-health"]
    assert all(body.index < g.index <= body.end for g in groups)
    first, managed, auto = (box.within(g) for g in groups[:3])
    assert [t.text.split()[0] for t in first.find("th")] == ["CPU", "MEM", "Swap", "Net", "Disk", "Data", "Temp", "Power"]
    assert [t.text for t in managed.find("th")] in (["Time", "GNSS"], ["Time", "Net", "GNSS"])
    sec = auto.find("section", class_="sysautostart")[0]
    kids = [e for e in auto.find("p") + auto.find("form") if sec.index < e.index <= sec.end]
    last = max(kids, key=lambda e: e.index)
    assert last.tag == "form" and auto.within(last).find("button")                 # the button last
    assert [p.text for p in auto.find("p") if p.text == "Applies at the next boot."]
    if power:
        assert box.within(groups[3]).find("div", class_="sys-power-actions")
    else:
        assert not box.find("div", class_="sys-power-actions")
    info = doc.by_id("sys-info")
    assert info.index > groups[-1].end


@pytest.mark.parametrize("on, text, cls", [(True, "on", "pill pill-ok"), (False, "off", "pill pill-off")])
def test_the_autostart_line_shows_its_state(tmp_path, web, on, text, cls):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.set_boot_restore(on).ok
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    summary = doc.within(doc.by_id("sys-autostart")).find("summary")[0]
    pills = doc.within(summary).find("span", class_="pill")
    assert [(p.text, p["class"]) for p in pills] == [(text, cls)]


@pytest.mark.parametrize("view, pins", [
    (None, ["Time", "GNSS"]),                         # the network could not be read: no row, no pin
    ({"supported": False}, ["Time", "none", "GNSS"]),
    ({"supported": True, "mode": "client", "active": {"name": "n", "address": "a", "device": "wlan0"}},
     ["Time", "Wi-Fi", "GNSS"]),
])
def test_the_managed_line_has_a_pin_for_each_of_its_rows(tmp_path, web, monkeypatch, view, pins):
    """Plain names until system.js has asked; and every "Net" label links to the Network panel, which every box has."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(svc, "network_view", lambda: view)
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    summary = doc.within(doc.by_id("sys-managed")).find("summary")[0]
    got = doc.within(summary).find("span", class_="pill")
    assert [p.text for p in got] == pins and {p["class"] for p in got} == {"pill sys-folded"}
    links = [a["href"] for a in doc.within(doc.by_id("sysbox")).find("a") if a.text == "Net"]
    assert links == ["/stacks?open=network#controller-network"] * (2 if len(pins) == 3 else 1)


def test_the_two_light_requests(web, monkeypatch):
    calls = []
    monkeypatch.setattr(system_box, "folded", lambda svc, pins: (calls.append(pins), {"health": None})[1])
    monkeypatch.setattr(system_box, "gnss", lambda svc: {"state": "3d", "label": "3D fix"})
    client = web()
    assert client.get("/api/health").get_json() == client.get("/api/health?pins=1").get_json() == {"health": None}
    assert calls == [False, True] and client.get("/api/gps/state").get_json() == {"state": "3d", "label": "3D fix"}


@pytest.mark.parametrize("power", [True, False])
def test_restart_console_comes_first_in_the_action_box(web, monkeypatch, power):
    """On the managed console the box renders even with no power action allowed, and Restart console
    is its first button, before Reboot… and Shut down…."""
    monkeypatch.setattr(ControllerService, "power_supported", lambda self, kind: power)
    monkeypatch.setenv("INVOCATION_ID", "x")                                # the managed web unit
    doc = parse(web().get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("sysbox"))
    row = box.find("div", class_="sys-power-actions")
    assert len(row) == 1
    labels = [b.text for b in box.within(row[0]).find("button")]
    assert labels == (["Restart console", "Reboot…", "Shut down…"] if power else ["Restart console"])
    form = [f for f in box.within(row[0]).find("form")][0]
    assert form.attrs["action"] == "/console/restart" and form.attrs["method"] == "post"
    tokens = [i for i in box.within(form).find("input") if i.attrs.get("name") == "_csrf"]
    assert len(tokens) == 1 and tokens[0].attrs.get("value")             # the form carries its own token


def test_no_restart_console_on_a_foreground_console(web, monkeypatch):
    monkeypatch.setattr(ControllerService, "power_supported", lambda self, kind: True)
    monkeypatch.delenv("INVOCATION_ID", raising=False)                      # a foreground console
    doc = parse(web().get("/").get_data(as_text=True))
    labels = [b.text for b in doc.within(doc.find("div", class_="sys-power-actions")[0]).find("button")]
    assert labels == ["Reboot…", "Shut down…"]                       # anchor: the power buttons render
