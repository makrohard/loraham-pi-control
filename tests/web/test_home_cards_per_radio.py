"""DEC-W384bu/bv/cl: Home is one card per enabled radio, labelled "<name> (<rid>, <band> MHz)", every value and control
its radio's own (radio_overview), then the §6 stray band daemons (stray_daemons). No link carries a band. With radios
listed but none enabled the banner says so (the former per-band card hint, DEC-W384cl); without a radio the "No radio
configured" card says it, alone. Driven through the rendered page."""
import dataclasses
import re
from urllib.parse import parse_qs, urlsplit

import pytest
import radios_fixture
from htmlq import parse

from lhpc.core import radios
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from seams import seed_installed

TWO_433 = (radios.Radio("r1", "left", "uputronics", "433", ce="ce0"), radios.Radio("r2", "right", "uputronics", "433", ce="ce1"))
STATUS = "STATUS ID={} BOUND=- RADIO=READY TX=0 TXMODE={} CADWAIT=1500 CADRSSI=-90\n"


def _page(web, tmp_path, rows=TWO_433, replies=None, sys_root=None, installed=()):
    if rows is not None:
        radios_fixture.write(tmp_path, rows)
    fake = FakeSystem(unix_replies=replies or {}, sys_root=sys_root, paths=seed_installed(tmp_path, *installed))
    r = web(service_factory=lambda: ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))).get("/")
    return r, parse(r.get_data(as_text=True))


def test_each_radio_of_one_band_has_its_own_labelled_card_and_daemon_view(web, tmp_path):
    replies = {f"/fake/state/loraham/loraconf-{rid}.sock": STATUS.format(rid, mode).encode() for rid, mode in (("r1", "MANAGED"), ("r2", "DIRECT"))}
    r, doc = _page(web, tmp_path, replies=replies, installed=("kiss",))
    assert r.status_code == 200
    cards = doc.find("div", class_="radio-col")
    assert [doc.within(c).find("h2")[0].text.strip() for c in cards] == ["left (r1, 433 MHz)", "right (r2, 433 MHz)"]
    assert (doc.by_id("rd-txmode-r1").text, doc.by_id("rd-txmode-r2").text) == ("MANAGED", "DIRECT")   # each its own
    for rid in ("r1", "r2"):
        card = doc.within(doc.by_id(f"radio-{rid}"))
        # "Radio config" / "Daemon log" left the card (the daemon row's config / logs, its radio's own)
        assert not [a for a in card.find("a") if a.text in ("Radio config", "Daemon log")]
        assert [a["href"] for a in card.find("a") if a.text == "Hardware"] == [f"/hardware/radio/{rid}"]
        targets = {card.within(f).field_default("target") for f in card.find("form", action="/action")}
        assert targets and all(t.endswith(f"@{rid}") for t in targets)       # every control names its own instance


def test_no_link_or_form_on_home_carries_a_band(web, tmp_path):
    replies = {f"/fake/state/loraham/loraconf-{rid}.sock": STATUS.format(rid, "MANAGED").encode() for rid in ("r1", "r2")}
    _r, doc = _page(web, tmp_path, replies=replies)
    hrefs = [a["href"] for a in doc.find("a") if a["href"]]
    assert hrefs and not [h for h in hrefs if "band" in parse_qs(urlsplit(h).query)]
    assert not doc.find("input", name="band")                      # only a stray band daemon's Stop names a band


def test_a_conflict_and_the_high_power_note_name_the_radio(web, tmp_path, monkeypatch):
    real = ControllerService.radio_overview

    def overview(self, strays=None):
        out = real(self, strays)
        out[1]["conflict"] = ["kiss@r2", "chat@r2"]
        out[1]["daemon"] = dict(out[1]["daemon"], high_power={"warn": True, "mismatch": "saved on, running off"})
        return out
    monkeypatch.setattr(ControllerService, "radio_overview", overview)
    _r, doc = _page(web, tmp_path)
    card = doc.within(doc.by_id("radio-r2")).text
    assert "Radio conflict on r2 (433 MHz):" in card and "Run only one at a time on this radio." in card
    assert "enabled on r2 (433 MHz)." in doc.by_id("rd-hp-r2").text
    assert "High-power switch, r2 (433 MHz): saved on, running off" in doc.by_id("rd-hp-mismatch-r2").text
    assert "Radio conflict" not in doc.within(doc.by_id("radio-r1")).text


NO_HW = pytest.mark.no_default_hardware


@pytest.mark.parametrize("case", [pytest.param("no-list", marks=NO_HW), "empty-list",
                                  pytest.param("old-radio", marks=NO_HW), "all-disabled", "unreadable"])
def test_home_without_a_radio_shows_the_card_alone_and_other_cases_their_banner(web, tmp_path, case):
    # DEC-W384cl: one truthful hint per case. His word: on a box with no radio the "No radio configured" card stays and
    # the banners that repeated it go; radios none enabled or an unreadable list keep their banner (no card there).
    rows = {"no-list": None, "old-radio": None, "empty-list": (), "unreadable": None,
            "all-disabled": tuple(dataclasses.replace(x, enabled=False) for x in TWO_433)}[case]
    if case == "old-radio":                             # W12: an old [radio] table and no hardware list
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "local.toml").write_text('[radio]\nmode = "dual"\n')
    if case == "unreadable":
        (p := radios.path(Paths(runtime_root=tmp_path))).parent.mkdir(parents=True, exist_ok=True)
        p.write_text("[[radio]\nnot toml", encoding="utf-8")
    r, doc = _page(web, tmp_path, rows=rows)
    page = " ".join(doc.text.split())
    assert r.status_code == 200
    card = case in ("no-list", "empty-list", "old-radio")
    assert [c["id"] for c in doc.find("div", class_="radio-col")] == (["radio-none"] if card else [])
    assert ("No radio hardware is set up yet." in page) is (case == "unreadable")
    assert "none is enabled" not in page or case == "all-disabled"
    if card:
        assert doc.by_id("no-list-notice") is None
        assert doc.within(doc.by_id("radio-none")).find("a", href="/hardware/add")
        assert (doc.by_id("old-radio-notice") is not None) is (case == "old-radio")
    elif case == "all-disabled":
        assert "Radios are set up, but none is enabled." in page and doc.find("a", href="/hardware")


@pytest.mark.parametrize("rows", [TWO_433[:1], TWO_433, TWO_433 + (radios_fixture.R3,)], ids=["one", "two", "three"])
def test_every_radio_count_is_the_same_wide_grid(web, tmp_path, rows):
    # dash-narrow is gone; one card is one 484 px column of the same grid
    r, doc = _page(web, tmp_path, rows=rows)
    assert r.status_code == 200 and len(doc.find("div", class_="radio-col")) == len(rows)
    assert not doc.find("body")[0].has_class("dash-narrow")


def _cards(scope):
    return [c["data-card"] for c in scope.find("div") if c.has_attr("data-card")]


def test_home_renders_its_cards_in_rows_by_card_id(web, tmp_path):
    # the default layout: the radio cards, then Webserver and System; the container carries what dash.js polls by
    r, doc = _page(web, tmp_path)
    box = doc.by_id("dashcards")
    assert r.status_code == 200 and box is not None, "no #dashcards container"
    assert box.has_attr("data-dash-sig") and box["data-pending-interactive"] == "0"
    rows = doc.within(box).find("div", class_="dash-sec")
    assert [_cards(doc.within(row)) for row in rows] == [["radio-r1", "radio-r2"], ["card-ws", "card-sys"]]
    assert _cards(doc) == ["radio-r1", "radio-r2", "card-ws", "card-sys"]           # no card outside the rows
    assert not any(row.has_attr("data-dash-sig") for row in rows)


def test_every_movable_card_has_one_move_button_outside_its_details(web, tmp_path):
    # the keyboard path of moving a card: a Move button the card keeps while folded (not inside <details>)
    r, doc = _page(web, tmp_path)
    for card in doc.find("div", class_="card"):
        if not card.has_attr("data-card"):
            continue
        scope = doc.within(card)
        assert len(scope.find("button", class_="dnd-move")) == 1, card["data-card"]
        assert not any(doc.within(d).find("button", class_="dnd-move") for d in scope.find("details")), card["data-card"]
    srcs = [s["src"] for s in doc.find("script") if (s["src"] or "").split("?")[0].endswith("/dashdnd.js")]
    assert len(srcs) == 1 and re.fullmatch(r"/static/dashdnd\.js\?v=[0-9a-f]{12}", srcs[0]), srcs   # rule-10: a versioned URL: the fixed path and a generated file hash


def _none_card(doc):
    return [c for c in doc.find("div", class_="radio-col") if c["id"] == "radio-none"]


@pytest.mark.no_default_hardware
def test_without_a_radio_the_home_shows_one_card_pointing_at_the_hardware_setup(web, tmp_path):
    # red-before (7ceeaf31, his 0.14.1 hotfix): a box with no radio showed no card at all, only the banners
    r, doc = _page(web, tmp_path, rows=None)
    assert r.status_code == 200
    (card,) = _none_card(doc)
    body = doc.within(card)
    assert " ".join(body.text.split()) == "No radio configured yet. Configure Hardware"
    assert [(a.text, a["href"]) for a in body.find("a")] == [("Configure Hardware", "/hardware/add")]
    assert body.find("br")                                            # the link on its own line


def test_with_a_radio_the_no_radio_card_is_not_shown(web, tmp_path):
    r, doc = _page(web, tmp_path, rows=TWO_433[:1])
    assert r.status_code == 200 and not _none_card(doc) and "No radio configured yet." not in doc.text


@pytest.mark.no_default_hardware
def test_without_a_radio_a_stray_band_daemon_keeps_its_card_after_the_no_radio_card(web, tmp_path, monkeypatch):
    monkeypatch.setattr(ControllerService, "_daemon_installed", lambda self, dstat: True)
    r, doc = _page(web, tmp_path, rows=None,
                   replies={"/fake/state/loraham/loraconf433.sock": b"STATUS RADIO=READY TX=0 TXMODE=MANAGED\n"})
    assert r.status_code == 200
    assert [c["id"] for c in doc.find("div", class_="radio-col")] == ["radio-none", "radio-433"]
    assert _cards(doc.within(doc.by_id("dashcards"))) == ["radio-433", "card-ws", "card-sys"]  # the no-radio card is fixed
    assert not doc.within(doc.by_id("radio-none")).find("button", class_="dnd-move")


@pytest.mark.no_default_hardware
def test_a_hardware_list_that_cannot_be_read_shows_no_no_radio_card(web, tmp_path):
    # red-before (5715df27, G2 B1): an invalid list loads with no radios, so it showed "No radio configured yet." too;
    # only a list that reads fine and is empty (or none at all) is "no radio configured"
    p = radios.path(Paths(runtime_root=tmp_path))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[[radio]\nnot toml", encoding="utf-8")
    assert radios.load(Paths(runtime_root=tmp_path)).kind == radios.INVALID
    r, doc = _page(web, tmp_path, rows=None)
    assert r.status_code == 200 and not _none_card(doc) and "No radio configured yet." not in doc.text


HAT_AND_STICK = (TWO_433[0], radios_fixture.R3)                     # r1 on the Pi's pins, r3 a USB stick (MSTICK01)


def _sysfs(tmp_path, sticks):
    """A sysfs root listing each USB device `port: serial` of `sticks` (the service's System reads it)."""
    base = tmp_path / "sys" / "bus" / "usb" / "devices"
    base.mkdir(parents=True, exist_ok=True)
    for old in base.iterdir():
        (old / "serial").unlink()
        old.rmdir()
    for port, serial in sticks.items():
        (base / port).mkdir()
        (base / port / "serial").write_text(serial + "\n")
    return str(tmp_path / "sys")


@pytest.mark.parametrize("plugged", [True, False], ids=["plugged", "unplugged"])
def test_a_usb_radios_card_marks_its_stick_before_the_daemon_badge(web, tmp_path, plugged):
    # his word: a USB radio's card shows whether its stick is connected (green) or not (red), before the daemon badge;
    # the hover is its port, or why a start would be refused; a board on the Pi's pins has no mark
    root = _sysfs(tmp_path, {"1-1.3": "MSTICK01"} if plugged else {})
    r, doc = _page(web, tmp_path, rows=HAT_AND_STICK, sys_root=root)
    pin = doc.by_id("rd-usb-r3")
    assert r.status_code == 200 and pin is not None and pin.text.strip() == "USB"
    assert pin.has_class("badge-running" if plugged else "badge-failed")
    assert pin["title"] == ("USB stick on port 1-1.3" if plugged else "no stick with serial MSTICK01 is plugged in")
    badges = [b["id"] for b in doc.within(doc.by_id("radiobox-r3")).find("span") if (b["id"] or "").startswith("rd-")]
    assert badges[:2] == ["rd-usb-r3", "rd-badge-r3"]                 # the pin comes first in the card's summary
    assert doc.by_id("rd-usb-r1") is None                             # the HAT radio's card has none


def test_the_dash_signature_changes_when_a_usb_radios_stick_is_plugged_moved_or_pulled(web, tmp_path):
    # the pin is not live-updated by dash.js: a plug, a move to another port or a pull changes the signature, so Home
    # reloads once; nothing changed -> the same signature
    radios_fixture.write(tmp_path, HAT_AND_STICK)
    fake = FakeSystem(sys_root=_sysfs(tmp_path, {}))
    client = web(service_factory=lambda: ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path)))

    def sig(sticks):
        _sysfs(tmp_path, sticks)
        return client.get("/api/dash-signature").get_json()["sig"]
    absent = sig({})
    plugged = sig({"1-1.3": "MSTICK01"})
    assert plugged != absent
    assert sig({"1-1.3": "MSTICK01"}) == plugged
    moved = sig({"1-1.4": "MSTICK01"})
    assert moved not in (plugged, absent)
    assert sig({}) != moved
