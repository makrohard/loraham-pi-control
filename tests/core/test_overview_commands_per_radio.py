"""K8f S4-3 (D2-CTX B4, D3 B2): the radio overview's launch commands are each radio's own. Two radios on one band are
two cards; an interactive app shown on both, and an interactive component of a stack both cards list, carry one
command per radio (its own config dir and daemon sockets), never one band value written for every card."""
import re

import pytest
import radios_fixture

from lhpc.core.commands import Instance
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from htmlq import parse
from seams import seed_installed

READY = b"STATUS RADIO=READY TXMODE=MANAGED CADWAIT=1500 CADIDLE=250\n"


def _svc(tmp_path):
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))          # r1 and r2, both on 433
    fake = FakeSystem(unix_replies={f"/fake/state/loraham/loraconf-{r}.sock": READY for r in ("r1", "r2")},
                      paths=seed_installed(tmp_path, "chat", "voice", "meshtastic"))        # the apps these cards list
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))


def _card(page, rid):
    """The HTML of radio `rid`'s dashboard card (from its id to the next card)."""
    start = page.index(f'id="radio-{rid}"')
    nxt = page.find('<div class="card', start + 1)
    return page[start:nxt if nxt != -1 else len(page)]


def _boxes(html):
    """The text of every command box in `html`."""
    return re.findall(r'<pre class="next" id="[^"]*">(.*?)</pre>', html, re.S)


def test_an_app_shown_on_two_radios_of_one_band_shows_each_card_its_own_command(tmp_path, web):
    # chat shown on r1 and on r2 (both 433, both daemons ready): r2's card runs chat@r2 (r2's config dir and sockets).
    # red on f6c9fe2c: both cards show r1's command (one entry["command"] for the band column)
    svc = _svc(tmp_path)
    for rid in ("r1", "r2"):
        assert svc.mark_shown("chat", Instance(rid, band="433"))
    page = web(service_factory=lambda: svc).get("/").get_data(as_text=True)
    r1, r2 = (" ".join(_boxes(_card(page, rid))) for rid in ("r1", "r2"))
    assert "/state/loraham/lora-r2.sock" in r2 and "/config/files/r2/" in r2, r2
    assert "/state/loraham/lora-r1.sock" not in r2, r2
    assert "/state/loraham/lora-r1.sock" in r1 and "/state/loraham/lora-r2.sock" not in r1, r1


def test_a_copy_button_copies_its_own_cards_command(tmp_path, web):
    # each command box id is its card's, so the copy button on r2's card copies r2's command (copy.js: getElementById).
    # red on f6c9fe2c: both cards' boxes have id "cmd-chat"; the first (r1's) is what r2's button copies
    svc = _svc(tmp_path)
    for rid in ("r1", "r2"):
        assert svc.mark_shown("chat", Instance(rid, band="433"))
    page = web(service_factory=lambda: svc).get("/").get_data(as_text=True)
    for rid in ("r1", "r2"):
        ids = re.findall(r'data-copy="([^"]*)"', _card(page, rid))
        assert ids, rid
        for i in ids:
            box = re.search(rf'<pre class="next" id="{re.escape(i)}">(.*?)</pre>', page, re.S)
            assert box and f"/state/loraham/lora-{rid}.sock" in box.group(1), (rid, i)


def _component_command(comp, rid):
    """The command a card of radio `rid` shows for `comp` (the per-radio map; the old scalar on the base)."""
    return comp.get("commands", {}).get(rid, comp.get("command"))


def test_an_interactive_component_carries_a_command_per_radio(tmp_path):
    # voice is listed on r1's and r2's cards; its terminal client (loraham-voice-cli) reads its radio's sockets, so each
    # card's component row is its radio's. red on f6c9fe2c: components[].command is one value, r1's, on both cards
    svc = _svc(tmp_path)
    for card in svc.radio_overview():
        voice = next(x for x in card["startable"] + card["interactive"] if x["id"] == "voice")
        cli = next(c for c in voice["components"] if c["id"] == "loraham-voice-cli")
        rid = card["rid"]
        other = "r1" if rid == "r2" else "r2"
        cmd = _component_command(cli, rid)
        assert f"/state/loraham/lora-{rid}.sock" in cmd and f"/state/loraham/lora-{other}.sock" not in cmd, (rid, cmd)


# A stack settings file that does not read (as the settings-save rows of tests/core/test_listener_ports_per_instance.py):
# that instance's command says why instead of raising, so every other card and the dashboard still render.
UNREADABLE = pytest.mark.parametrize("body, error", [
    (b"node_name = \n", r"Invalid value \(at line 1, column 13\)"),
    (b"\xff\n", "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte")], ids=["malformed", "not-utf-8"])


def _unreadable(tmp_path, body):
    bad = tmp_path / "config/stacks/meshtastic@r2.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(body)
    return bad


def _cli_commands(svc, rid):
    """{rid: command} of meshtastic's interactive component (meshtastic-cli) on radio `rid`'s card."""
    [card] = [e for e in svc.radio_overview() if e["rid"] == rid]
    [stack] = [s for s in card["startable"] if s["id"] == "meshtastic"]
    [comp] = [c for c in stack["components"] if c["id"] == "meshtastic-cli"]
    return comp["commands"]


@UNREADABLE
def test_an_instance_whose_settings_file_does_not_read_says_so_instead_of_its_command(tmp_path, body, error):
    control = _cli_commands(_svc(tmp_path), "r2")
    bad = _unreadable(tmp_path, body)
    svc = _svc(tmp_path)
    got = _cli_commands(svc, "r2")
    assert got["r1"] == control["r1"]                                     # the other radio's command as before
    assert re.fullmatch(rf"\(no run command: {re.escape(str(bad))}: {error}\)", got["r2"]), got["r2"]
    assert svc.stray_daemons() == []


def _r2_boxes(c):
    r = c.get("/")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    return [b.text for b in doc.within(doc.by_id("radio-r2")).find("pre", class_="next")]


def test_the_dashboard_renders_while_a_stack_settings_file_does_not_read(tmp_path, web):
    # chat shown on r2; meshtastic-cli@r2's command box shows only while meshtastic runs there (none here)
    svc = _svc(tmp_path)
    assert svc.mark_shown("chat", Instance("r2", band="433"))
    control = _r2_boxes(web(service_factory=lambda: svc))
    assert sum("/state/loraham/lora-r2.sock" in b for b in control) == 1, control          # anchor: chat's command box
    _unreadable(tmp_path, b"node_name = \n")
    svc = _svc(tmp_path)
    c = web(service_factory=lambda: svc)
    assert _r2_boxes(c) == control
    r = c.get("/stacks/meshtastic/body?radio=r2")                             # that instance's own settings: repair
    assert r.status_code == 409 and "Repair or remove it" in r.get_data(as_text=True)
