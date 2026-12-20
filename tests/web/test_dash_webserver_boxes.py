"""Every entry of the Webserver card (a line with its name: Firewall, LHPC, each page or
address) is its own box (div.wsgroup); the Firewall entry's follow-up lines (the not-set-up note, or the two command
boxes) sit inside the Firewall box; nothing in the body is outside a box. Rendered GET of Home."""
import pytest

from htmlq import parse
from lhpc.core import firewall_auto
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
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


@pytest.mark.parametrize("asks_itself, script, says, command", [
    (True, True, "LHPC asks for it in its next maintenance pass", False),
    (False, True, "Run the apply command once", True),
    (False, False, "Do not run the apply command yet", False),
], ids=["LHPC applies it", "the command is needed", "its script is old"])
def test_home_says_what_the_firewall_panel_says_and_shows_the_command_only_when_it_is_needed(
        web, tmp_path, monkeypatch, asks_itself, script, says, command):
    """An installed firewall whose rules are not verified: a change is saved and not applied."""
    real = ControllerService.firewall_status
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {**real(self), "installed": True, "config_ok": False, "live_ok": False})
    monkeypatch.setattr(firewall_auto, "ready", lambda svc: asks_itself)
    client = web()
    if script:
        svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
        assert svc.firewall_render().ok
    doc = parse(client.get("/").get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    home = box.within(box.find("div", class_="wsgroup")[0])
    panel = parse(client.get("/stacks").get_data(as_text=True))
    said, = [p.text for p in panel.within(panel.by_id("firewall-row")).find("p", class_="muted") if says in p.text]
    assert said in home.text
    assert ("firewall-apply.sh" in home.text, "lhpc webserver apply" in home.text) == (command, command)
