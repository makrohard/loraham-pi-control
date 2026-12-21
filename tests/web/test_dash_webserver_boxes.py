"""Every entry of the Webserver card (a line with its name: Firewall, LHPC, each page or
address) is its own box (div.wsgroup); the Firewall entry's follow-up lines (the not-set-up note, or the two command
boxes) sit inside the Firewall box; nothing in the body is outside a box. Rendered GET of Home."""
import pytest

from htmlq import parse
from lhpc.core import firewall_auto
from lhpc.core.services import ControllerService


def test_one_box_per_webserver_entry(web):
    doc = parse(web().get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    body = box.find("div", class_="body")[0]
    groups = box.find("div", class_="wsgroup")
    assert len(groups) >= 2
    tops = [g for g in groups if not [o for o in groups if o is not g and o.index < g.index <= o.end]]
    assert tops == groups                                                             # no box inside a box
    names = [[a.text for a in box.within(g).find("a", class_="wsname")] for g in groups]
    assert all(len(n) == 1 for n in names) and names[0] == ["Firewall"], names
    lines = box.find("div", class_="wsline")
    assert lines and all(any(g.index < ln.index <= g.end for g in groups) for ln in lines)   # every line in a box
    fw = box.within(groups[0])
    assert "Not set up yet" in fw.text or fw.find("div", class_="cmdbox") or fw.find("pre")  # its follow-up inside it
    assert all(body.index < g.index <= body.end for g in groups)


@pytest.mark.parametrize("applied, asks_itself, says, command", [
    (False, True, "LHPC asks for it in its next maintenance pass", False),
    (False, False, "Run the apply command once", True),
    (True, True, "LHPC removes the old openings and blocks itself", False),
], ids=["LHPC applies it", "the command is needed", "only the cleanup is left"])
def test_home_says_what_the_firewall_panel_says_and_shows_the_command_only_when_it_is_needed(
        web, monkeypatch, applied, asks_itself, says, command):
    """An installed firewall: a change is saved and not applied, or applied with old ports kept."""
    real = ControllerService.firewall_status
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {**real(self), "installed": True, "config_ok": applied, "live_ok": applied,
                                      "transitional": applied})
    monkeypatch.setattr(firewall_auto, "ready", lambda svc: asks_itself)
    client = web()
    doc = parse(client.get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    home = box.within(box.find("div", class_="wsgroup")[0])
    panel = parse(client.get("/stacks").get_data(as_text=True))
    said, = [p.text for p in panel.within(panel.by_id("firewall-row")).find("p", class_="muted") if says in p.text]
    assert said in home.text
    assert ("firewall-apply.sh" in home.text, "lhpc webserver apply" in home.text) == (command, command)


def test_home_says_an_incomplete_operation_with_its_command_not_setup(web, monkeypatch):
    """An operation at work or interrupted (not installed, operation pending): Home shows the status line, the advice
    and the apply command, not "Not set up yet"."""
    real = ControllerService.firewall_status
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {**real(self), "installed": False, "operation_pending": True, "live_ok": False,
                                      "line": "Firewall: Operation incomplete — check again in a minute"})
    doc = parse(web().get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    home = box.within(box.find("div", class_="wsgroup")[0])
    assert "Operation incomplete" in home.text and "in progress or was interrupted" in home.text, home.text
    assert "firewall-apply.sh" in home.text and "Not set up yet" not in home.text, home.text
