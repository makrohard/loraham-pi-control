"""UI-REORG c4 (plan v7 s3): the daemon's Settings tree. The Settings switch shows ONE radio's levels (High-power,
Monitor, Daemon radio parameters), addressed by ?radio=; the page reads only the selected radio's daemon. Both are always
present: daemon not running -> the Monitor paused, the parameters with the saved values and grey Apply buttons. High-power
follows the SAVED chip family."""
from __future__ import annotations

import re

import pytest
from htmlq import parse

from lhpc.core import config as cfgmod
from lhpc.core import radio_start, radios
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from seams import every_stack, seed_installed
from lhpc.core.services import ControllerService

_STATUS = (b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=0 RXREADY=1 "
           b"HIGHPOWER=0 CHIPFAMILY=SX127x\n")


def _box(web, tmp_path, live=("r1", "r2"), setup="uputronics", installed=()):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    p = Paths(runtime_root=tmp_path)
    assert radio_start.setup_radios(p, setup)[0]
    cfgmod.save_hardware_setup(p, setup)
    fs = FakeSystem(paths=seed_installed(tmp_path, *installed), unix_replies={f"/fake/state/loraham/loraconf-{r}.sock": _STATUS for r in live})
    svc = ControllerService(system=fs.system, paths=p)
    return web(service_factory=lambda: svc), svc, fs


def _doc(c, path):
    r = c.get(path)
    assert r.status_code == 200, (path, r.status_code)
    return parse(r.get_data(as_text=True))


def _hidden(scope, form_id_part):
    return [i["value"] for f in scope.find("form") if form_id_part in (f["action"] or "")
            for i in scope.within(f).find("input", type="hidden") if i["name"] in ("radio", "rid")]


@pytest.mark.parametrize("rid", ["r1", "r2"])
def test_the_switch_shows_one_radio_and_every_level_of_it_has_its_page(web, tmp_path, rid):
    c, _svc, _fs = _box(web, tmp_path, installed=every_stack())
    doc = _doc(c, f"/stacks/daemon/body?radio={rid}")
    s = doc.within(doc.by_id("stack-settings-daemon"))
    hp = doc.by_id("high-power-daemon")                                     # High-power: the selected radio's
    assert s.within(hp).find("summary")[0].text.strip() == f"High-power +20 dBm permission · {rid}"
    assert _hidden(s.within(hp), "/hardware/high-power") == [rid]
    assert doc.by_id("stack-settings-daemon--monitor")["data-rid"] == rid    # F7: ONE Monitor, on the selected radio
    dp = doc.by_id("stack-daemon-params-daemon")                             # Daemon radio parameters: in Settings
    assert dp is not None and s.within(dp).find("form") and _hidden(s.within(dp), "daemon-params") == [rid]
    tree = c.get("/stacks/menus").get_data(as_text=True)
    assert not re.findall(r"stack-settings-daemon--r\d", tree)               # no level of one radio alone
    mon = _doc(c, f"/stacks/daemon/menu/stack-settings-daemon--monitor?radio={rid}")     # F7: the page radio
    assert mon.by_id("stack-settings-daemon--monitor")["data-rid"] == rid
    assert c.get(f"/stacks/daemon/menu/stack-settings-daemon--{rid}-live?radio={rid}").status_code == 404   # the old page
    for mid in ("high-power-daemon", "stack-daemon-params-daemon"):          # no radio in the id: the page radio
        page = _doc(c, f"/stacks/daemon/menu/{mid}?radio={rid}")
        assert rid in _hidden(page.within(page.by_id(mid)), "/"), mid


def test_a_page_reads_only_the_selected_radios_daemon(web, tmp_path):
    # UI-REORG s3: the other radios' levels carry only their rid: one passive read of the shown radio (red before c4:
    # every radio's high-power state read its own daemon)
    _c, svc, fs = _box(web, tmp_path)
    paths = []
    real = fs.request
    fs.request = lambda path, *a, **k: (paths.append(path), real(path, *a, **k))[1]
    svc.config_view("daemon", rid="r2")
    assert paths and set(paths) == {"/fake/state/loraham/loraconf-r2.sock"}, paths


def test_parameters_and_monitor_of_a_radio_whose_daemon_never_answered(web, tmp_path):
    c, svc, _fs = _box(web, tmp_path, live=("r1",))
    doc = _doc(c, "/stacks/daemon/body?radio=r2")
    block = doc.by_id("stack-daemon-params-daemon")
    down = doc.within(block)
    assert block["data-up"] == "0" and not down.find("p", class_="dstate-down")[0].has_attr("hidden")
    buttons = down.find("button", class_="dpapply")
    assert len(buttons) == 21 and all(b.has_attr("disabled") for b in buttons)     # 17 + 3 rows, Apply live
    assert down.field_default("dp_FREQ") == svc._daemon_param_applies("daemon", "r2")["FREQ"]      # the saved values shown
    mon = doc.by_id("stack-settings-daemon--monitor")                        # F7: the Settings radio's (r2)
    assert mon["data-rid"] == "r2" and mon["data-up"] == "0" and "Daemon not running" in doc.within(mon).text
    d1 = _doc(c, "/stacks/daemon/body?radio=r1")
    block = d1.by_id("stack-daemon-params-daemon")
    up = d1.within(block)
    assert block["data-up"] == "1" and up.find("p", class_="dstate-down")[0].has_attr("hidden")
    assert not [b["aria-label"] for b in up.find("button", class_="dpapply") if b.has_attr("disabled") and b.text == "Apply"]


@pytest.mark.parametrize("setup, unknown, off, note", [("uputronics", False, False, ""),
                                                      ("waveshare-433", False, True, "Not needed on an SX1262"),
                                                      ("uputronics", True, False, "chip unknown: only SX127x uses this")])
def test_high_power_follows_the_saved_chip_family(web, tmp_path, monkeypatch, setup, unknown, off, note):
    if unknown:                                     # a model whose preset names no family (hw_preset_family "")
        monkeypatch.setattr(ControllerService, "radio_chip_family", lambda self, rid: "")
    c, _svc, _fs = _box(web, tmp_path, setup=setup)
    doc = _doc(c, "/stacks?open=daemon&cfg=daemon&radio=r1")
    hp = doc.within(doc.by_id("high-power-daemon"))
    ctrl = hp.find("select") + hp.find("button")
    assert ctrl and all(x.has_attr("disabled") == off for x in ctrl), setup
    assert (note in hp.text) if note else ("Not needed" not in hp.text and "chip unknown" not in hp.text)
    assert "running daemon:" in hp.text                                      # saved vs running kept


def test_the_meshsticks_high_power_switch_is_live_and_no_other_sx1262s(web, tmp_path):
    # daemon 1.5.0: the Meshstick's switch admits 21-22; the PineDio (an SX1262 without one) keeps it disabled
    c, _svc, _fs = _box(web, tmp_path, live=("r4", "r5"))
    rows = (radios.Radio("r1", "loraham 433", "loraham", "433"),
            radios.Radio("r4", "pine64 868", "pinedio-usb-1262", "868", usb_port="1-1"),
            radios.Radio("r5", "mstick 868", "meshstick-1262", "868", usb_serial="MS123456"))
    (tmp_path / "config" / "radios.toml").write_text(radios.render(rows))
    for rid, off in (("r5", False), ("r4", True)):
        doc = _doc(c, f"/stacks?open=daemon&cfg=daemon&radio={rid}")
        hp = doc.within(doc.by_id("high-power-daemon"))
        ctrl = hp.find("select") + hp.find("button")
        assert ctrl and all(x.has_attr("disabled") == off for x in ctrl), rid
        assert ("Not needed on an SX1262" in hp.text) == off, rid


def test_no_duplicate_badge_ids_on_the_daemon_body(web, tmp_path):
    c, _svc, _fs = _box(web, tmp_path)
    body = c.get("/stacks/daemon/body?radio=r1").get_data(as_text=True)
    ids = re.findall(r'id="(hw-badge-[^"]+)"', body)
    assert ids and len(ids) == len(set(ids))
    badges = parse(body).find("span", class_="dbadge", **{"data-rid": "r1"})
    assert [b.has_class("badge") for b in badges] == [True, True]                        # Monitor + Live, no id


@pytest.mark.parametrize("path", ["/stacks/daemon/body", "/stacks/daemon/menu/stack-settings-daemon"])
def test_the_daemon_radio_parameters_take_the_settings_radio_without_a_page_radio(web, tmp_path, path):
    # UI-REORG c4: the lowest rid on the higher band (r1 868, r2 433): Settings shows the first active band's radio
    # (r2); the panel inside it shows and saves THAT radio (was: view_radios[0] = r1, a radio the page did not name)
    import radios_fixture

    from lhpc.core import radios
    radios_fixture.write(tmp_path, (radios.Radio("r1", "a", "uputronics", "868", ce="ce1"),
                                    radios.Radio("r2", "b", "uputronics", "433", ce="ce0")))
    c = web(system=FakeSystem(unix_replies={f"/fake/state/loraham/loraconf-{r}.sock": _STATUS for r in ("r1", "r2")}).system,
            paths=Paths(runtime_root=tmp_path))
    doc = _doc(c, path)
    s = doc.within(doc.by_id("stack-settings-daemon"))
    sel = [a.text.strip() for a in s.within(s.find("nav", class_="rswitch")[0]).find("a", class_="sel")]
    dp = doc.by_id("stack-daemon-params-daemon")
    assert sel == ["r2 · 433"] and _hidden(s.within(dp), "daemon-params") == ["r2"], sel
def test_the_parameters_page_has_the_switch_to_the_other_radios_page(web, tmp_path):
    c, _svc, _fs = _box(web, tmp_path)
    mid = "stack-daemon-params-daemon"
    doc = _doc(c, f"/stacks/daemon/menu/{mid}?radio=r1")
    [switch] = doc.find("nav", class_="rswitch")
    links = {a.text.strip(): (a["href"], a.has_class("sel")) for a in doc.within(switch).find("a")}
    assert links == {"r1 · 433": (f"/stacks/daemon/menu/{mid}?radio=r1", True),
                     "r2 · 868": (f"/stacks/daemon/menu/{mid}?radio=r2", False)}, links
    assert not doc.find("div", class_="menupage")[0].has_attr("data-fullpage")          # the Monitor's page alone
    assert _doc(c, "/stacks/daemon/menu/stack-settings-daemon--monitor").find("div", class_="menupage")[0]["data-fullpage"] == "1"


def test_the_monitors_and_the_parameters_header_pins_are_rendered_hidden_once(web, tmp_path):
    # F11: a closed node never shows the load-time state: the header pin is rendered hidden (dash.js shows it on a live
    # answer while its node is open)
    c, _svc, _fs = _box(web, tmp_path)
    doc = _doc(c, "/stacks/daemon/body?radio=r1")
    for node_id in ("stack-settings-daemon--monitor", "stack-daemon-params-daemon"):
        node = doc.by_id(node_id)
        [pin] = doc.within(doc.within(node).find("summary")[0]).find("span", class_="dbadge")
        assert pin.has_attr("hidden"), node_id
        doc1 = _doc(c, f"/stacks/daemon/menu/{node_id}?radio=r1")                   # on its own page: the same one pin
        [pin] = doc1.find("span", class_="dbadge")
        assert pin.has_attr("hidden") and pin["data-rid"] == "r1", node_id
