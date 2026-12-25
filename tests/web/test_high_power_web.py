"""Web: the per-band +20 dBm permission control on the daemon's Hardware settings, and the
SX127x hazard banner that keys on the RUNNING daemon's STATUS (never on the saved switch)."""

import re

import pytest
from htmlq import parse

from lhpc.core import config as cfgmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem

DAEMON_PAGE = "/stacks?open=daemon&cfg=daemon"


def _status(family="SX127x", highpower="0"):
    return (f"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90 RXREADY=1 "
            f"HIGHPOWER={highpower} CHIPFAMILY={family}\n").encode()


def _page(c, path=DAEMON_PAGE):
    return parse(c.get(path).get_data(as_text=True))


def _client(web, tmp_path, setup, status):
    p = Paths(runtime_root=tmp_path)
    from lhpc.core import radio_start
    assert radio_start.setup_radios(p, setup)[0]        # S2: the list `lhpc hardware <setup>` writes decides the board
    cfgmod.save_hardware_setup(p, setup)
    fs = FakeSystem(unix_replies={f"/fake/state/loraham/loraconf-{r}.sock": status for r in ("r1", "r2")})
    return web(system=fs.system, paths=p), p


@pytest.mark.contract
def test_control_saves_through_the_form_and_refuses_junk(web, csrf, tmp_path):
    c, p = _client(web, tmp_path, "uputronics", _status("SX127x", "0"))
    doc = _page(c)
    assert doc.present("high-power-daemon") and doc.find("form", action="/hardware/high-power")
    assert "warranty void" in doc.text.lower() and "1 %" in doc.text
    tok = csrf(c, DAEMON_PAGE)
    r = c.post("/hardware/high-power", data={"_csrf": tok, "rid": "r1", "value": "on"})     # K2: per radio
    assert r.status_code in (302, 303)
    doc = _page(c)
    assert doc.present("hp-mismatch-r1") and "restart the daemon" in doc.text    # granted, running off
    assert not doc.present("hp-warn-r1")                                          # running says OFF
    # Junk never becomes ON.
    r = c.post("/hardware/high-power", data={"_csrf": tok, "rid": "r2", "value": "banana"})
    assert r.status_code in (302, 303)
    assert not _page(c).present("hp-mismatch-r2")
    # No CSRF token -> refused.
    assert c.post("/hardware/high-power", data={"rid": "r1", "value": "off"}).status_code == 400


@pytest.mark.parametrize("start", [DAEMON_PAGE + "&radio=r2", "/stacks/daemon/menu/high-power-daemon?radio=r2"],
                         ids=["apps_page", "own_page"])
def test_a_save_shows_the_radio_it_was_made_for(web, tmp_path, start):
    """The panel holds one radio's switch: back on another radio's, the save looks undone and the next one is that
    radio's."""
    c, _ = _client(web, tmp_path, "uputronics", _status("SX127x", "0"))
    doc = _page(c, start)
    sent = {i["name"]: i["value"] for i in doc.within(doc.by_id("high-power-daemon")).find("input", type="hidden")}
    assert sent["rid"] == "r2"
    r = c.post("/hardware/high-power", data={**sent, "value": "on", "_slot": "slot-hp-r2"})
    doc = _page(c, r.headers["Location"].partition("#")[0])
    panel = doc.within(doc.by_id("high-power-daemon"))
    assert [i["value"] for i in panel.find("input", name="rid")] == ["r2"]
    assert [o["value"] for o in panel.find("option") if "selected" in o.attrs] == ["on"]
    assert panel.find("div", class_="panel-result")                                   # the result, beside it


@pytest.mark.parametrize("rid, value, radio", [("r9", "on", []), ("r2", "banana", ["r2"])], ids=["unknown_radio", "junk"])
def test_a_refused_save_goes_back_to_its_radio_when_there_is_one(web, csrf, tmp_path, rid, value, radio):
    c, _ = _client(web, tmp_path, "uputronics", _status("SX127x", "0"))
    r = c.post("/hardware/high-power", data={"_csrf": csrf(c, DAEMON_PAGE), "rid": rid, "value": value})
    assert r.status_code == 302 and re.findall(r"radio=(\w+)", r.headers["Location"]) == radio
    wrong = "banana" if radio else rid
    assert wrong in _page(c, r.headers["Location"].partition("#")[0]).text             # the refusal names it


@pytest.mark.contract
def test_banner_keys_on_the_running_sx127x_permission(web, tmp_path):
    c, _ = _client(web, tmp_path, "uputronics", _status("SX127x", "1"))
    doc = _page(c)
    assert doc.present("hp-warn-r1")                      # running ON, not granted: banner stays
    assert doc.present("hp-mismatch-r1") and "not granted" in doc.text
    assert _page(c, "/").present("rd-hp-r1")              # the dashboard card is r1's (433 on the list)
    assert doc.present("dp-hp-daemon")                    # the daemon-params panel too


@pytest.mark.contract
def test_no_sx127x_banner_on_an_sx1262(web, tmp_path):
    c, _ = _client(web, tmp_path, "waveshare-433", _status("SX1262", "1"))
    doc = _page(c)
    assert not doc.present("hp-warn-433") and not doc.present("dp-hp-daemon")
    assert not _page(c, "/").present("rd-hp-433")
    assert doc.present("high-power-daemon")               # the same control exists on every preset


def _radio_page(web, tmp_path, model, status):
    """Radio r1's page (the redesign's place of the radio card's banner, W257) with r1 of `model` on 433 whose daemon
    answers `status`."""
    import radios_fixture

    from lhpc.core import radios
    radios_fixture.write(tmp_path, (radios.Radio("r1", "a", model, "433", **({"ce": "ce0"} if model == "uputronics" else {})),))
    fs = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": status.replace(b"STATUS ", b"STATUS ID=r1 BOUND=- ", 1)})
    return parse(web(system=fs.system, paths=Paths(runtime_root=tmp_path)).get("/hardware/radio/r1").get_data(as_text=True))


def test_the_radio_page_warns_on_the_running_sx127x_permission(web, tmp_path):
    # Moved from Home's radio card (rd-hp-433, W250/W257): the radio's own page carries the banner.
    assert _radio_page(web, tmp_path, "uputronics", _status("SX127x", "1")).present("hw-hp-warn")


@pytest.mark.contract
def test_no_sx127x_warning_on_an_sx1262_radio_page(web, tmp_path):
    # Moved from Home's radio card (W250/W257).
    assert not _radio_page(web, tmp_path, "waveshare-sx1262", _status("SX1262", "1")).present("hw-hp-warn")
