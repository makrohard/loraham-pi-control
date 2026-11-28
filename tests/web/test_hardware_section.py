"""B5 minimum: the Hardware section (GET /hardware, POST /hardware/bind) and the per-radio cards on the dashboard,
asserted on rendered pages and on the saved hardware list."""
import re
import radios_fixture
import repo_paths
from htmlq import parse

from lhpc.core import radios, usb_access
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.usb_access import Probe

STICKS = repo_paths.REPO / "tests" / "data" / "usb_sysfs" / "meshstick"     # the Meshstick on 1-1.3, no serial
REAL_SCAN = usb_access.scan
ROWS = (radios.Radio("r1", "low", "loraham", "433"),
        radios.Radio("r2", "stick", "meshstick-1262", "868", usb_port="1-1.9"))      # the stick moved to 1-1.3


def _box(web, tmp_path, monkeypatch, rows=ROWS, access=Probe.PRESENT):
    radios_fixture.write(tmp_path, rows)
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: REAL_SCAN(STICKS))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: access)
    monkeypatch.setattr(usb_access, "rule_state", lambda *a, **k: usb_access.RuleState.MISSING)   # stub: not the host's /etc
    monkeypatch.setattr(usb_access, "plugdev", lambda *a, **k: usb_access.Membership.ABSENT)      # stub: not the host's groups
    return web()


def _text(page):
    return " ".join(page.replace("<code>", "").replace("</code>", "").split())


def test_the_section_lists_each_radio_and_a_usb_radios_sticks(web, tmp_path, monkeypatch):
    # Redesign (W257): the list names each radio; a radio's binding and its re-bind are on its own page.
    c = _box(web, tmp_path, monkeypatch)
    page = _text(c.get("/hardware").get_data(as_text=True))
    assert 'data-rid="r1"' in page and 'data-rid="r2"' in page
    detail = _text(re.sub(r"<[^>]+>", " ", c.get("/hardware/radio/r2").get_data(as_text=True)))
    assert "r2 — stick" in detail and "Stick port 1-1.9 (no serial)" in detail
    assert 'name="port" value="1-1.3"' in c.get("/hardware/radio/r2").get_data(as_text=True)   # the Meshstick, selectable
    assert 'id="usb-copybox"' in page and "sha256sum -c -" in page     # the USB setup is offered
    # What it says it writes is what usb_flow.usb_setup_text writes: no module blacklist (W226).
    assert "Once per box, as root: the udev rule and the plugdev group for this account." in page
    assert "blacklist" not in page
    assert (tmp_path / "state" / "usb-setup" / "usb-setup.sh").is_file()


def test_an_spi_only_list_offers_no_usb_setup(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch, rows=ROWS[:1])
    page = c.get("/hardware").get_data(as_text=True)
    detail = c.get("/hardware/radio/r1").get_data(as_text=True)
    assert 'data-rid="r1"' in page and 'id="usb-setup"' not in page and 'action="/hardware/bind"' not in detail   # no bind, no setup
    assert 'id="hw-add"' in page and 'data-add-port="1-1.3"' in c.get("/hardware/add").get_data(as_text=True)  # B: addable


def test_binding_saves_the_port_of_a_serialless_stick(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch)
    r = c.post("/hardware/bind", data={"_csrf": csrf(c), "rid": "r2", "port": "1-1.3"})
    assert r.status_code in (302, 303)
    row = next(x for x in radios.load(Paths(runtime_root=tmp_path)).radios if x.id == "r2")
    assert (row.usb_port, row.usb_serial) == ("1-1.3", "")
    assert "Stick port 1-1.3 (no serial)" in _text(re.sub(r"<[^>]+>", " ", c.get("/hardware/radio/r2").get_data(as_text=True)))


def test_binding_without_access_points_at_the_usb_setup(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch, access=Probe.ABSENT)
    r = c.post("/hardware/bind", data={"_csrf": csrf(c), "rid": "r2", "port": "1-1.3"})
    assert r.headers["Location"].endswith("/hardware#usb-setup")
    page = _text(re.sub(r"<[^>]+>", " ", c.get("/hardware").get_data(as_text=True)))   # the redesign's wording (W257)
    assert "r2 bound to the stick on port 1-1.3 — run the USB setup on the Hardware page to give this account access" in page


def test_a_bind_to_a_port_with_no_stick_is_refused_and_nothing_saved(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch)
    before = (tmp_path / "config" / "radios.toml").read_bytes()
    c.post("/hardware/bind", data={"_csrf": csrf(c), "rid": "r2", "port": "1-1.9"})
    assert (tmp_path / "config" / "radios.toml").read_bytes() == before
    assert "no stick of meshstick-1262 is listed on port 1-1.9" in _text(c.get("/hardware").get_data(as_text=True))


def test_a_bind_without_the_token_is_refused(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch)
    assert c.post("/hardware/bind", data={"rid": "r2", "port": "1-1.3"}).status_code == 400


def test_the_dashboard_has_a_card_per_radio_in_its_band(web, tmp_path, monkeypatch):
    # W285/W286, DEC-W384bu: one Home card per radio ("<name> (<rid>, <band> MHz)"), its band a property of the radio.
    from lhpc.core.services import ControllerService
    radios_fixture.write(tmp_path)
    monkeypatch.setattr(ControllerService, "radio_bands", lambda self: ["433", "868"])
    doc = parse(web().get("/").get_data(as_text=True))
    cards = doc.find("div", class_="radio-col")
    assert [(c["data-radio-rid"], c["data-radio-band"]) for c in cards] == [("r1", "433"), ("r2", "868")]
    assert [doc.within(c).find("h2")[0].text.strip() for c in cards] == ["low (r1, 433 MHz)", "high (r2, 868 MHz)"]


def test_the_page_names_the_shared_band_rule_in_the_refusals_words(web, tmp_path, monkeypatch):
    # PKT-D20 item 5 / item 16: the Hardware page says what a band-addressed refusal of a shared band says, rendered,
    # and the command it names exists (`lhpc stack stop daemon@rN`, DEC-W384ci: the canonical form;
    # tests/core/test_radio_daemon_stop.py).
    import html
    page = html.unescape(_text(_box(web, tmp_path, monkeypatch).get("/hardware").get_data(as_text=True)))
    assert ("Two radios on one band each run their own daemon: address one by its radio id "
            "(lhpc stack stop daemon@rN).") in page


def test_the_hardware_list_has_a_row_per_radio_naming_its_band(web, tmp_path, monkeypatch):
    # Redesign (W250/W257): the radio cards left Home; the Hardware list has one row per radio, naming its band.
    from lhpc.core.services import ControllerService
    radios_fixture.write(tmp_path)
    monkeypatch.setattr(ControllerService, "radio_bands", lambda self: ["433", "868"])
    page = web().get("/hardware").get_data(as_text=True)
    rows = re.findall(r'<tr class="hwrow"[^>]*data-rid="(r\d+)".*?</tr>', page, re.S)
    assert rows == ["r1", "r2"]
    for band, rid in (("433", "r1"), ("868", "r2")):
        row = re.search(rf'<tr class="hwrow"[^>]*data-rid="{rid}".*?</tr>', page, re.S).group(0)
        assert f"{band} MHz" in _text(re.sub(r"<[^>]+>", " ", row))


# ---- U5 (PLAN-UI-v5 §3 U5, MOCK-HW-v1): the list inline in the daemon row's Hardware submenu --------------------

SETUP = ("state", "usb-setup", "usb-setup.sh")


def _inline(c, path="/stacks?open=daemon"):
    """The daemon row's Hardware submenu as the Stacks page renders it (200 asserted)."""
    r = c.get(path)
    assert r.status_code == 200, r.status_code
    doc = parse(r.get_data(as_text=True))
    return doc, doc.within(doc.by_id("stack-hardware-daemon"))


def _rows(scope):
    return [(tr["data-rid"], tr.text) for tr in scope.find("tr", class_="hwrow")]


def test_the_daemon_rows_hardware_submenu_lists_the_same_rows_as_the_hardware_page(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch)
    _doc, inline = _inline(c)
    page = parse(c.get("/hardware").get_data(as_text=True))
    assert [rid for rid, _ in _rows(inline)] == ["r1", "r2"]
    assert _rows(inline) == _rows(page.within(page.by_id("hw-list")))
    assert [a["href"] for a in inline.find("a", id="hw-add")] == ["/hardware/add"]       # Add Hardware, as on /hardware
    # no new control: each row's one Disable/Enable, no Detect (it stays on the radio's detail page)
    assert [b.text for b in inline.find("button")] == ["Disable", "Disable"]
    assert "Detect" not in inline.text and not inline.find("input", name="kind")


def test_the_submenu_prepares_the_usb_setup_as_the_hardware_page_does(web, tmp_path, monkeypatch):
    # His word D on /hardware (keep today's behaviour): the submenu reads the same view as /hardware
    # (radio_start.hardware_view), so its GET prepares the same setup file the "USB setup ›" link leads to.
    c = _box(web, tmp_path, monkeypatch)
    setup = tmp_path.joinpath(*SETUP)
    assert not setup.exists()
    _doc, inline = _inline(c)
    assert [rid for rid, _ in _rows(inline)] == ["r1", "r2"] and inline.present("hw-usb-setup")
    assert setup.exists()
    written = setup.read_bytes()
    setup.unlink()
    assert c.get("/hardware").status_code == 200 and setup.read_bytes() == written       # the same file /hardware writes


def test_the_inline_list_links_the_usb_setup_while_it_is_needed(web, tmp_path, monkeypatch):
    # A clean state, a USB radio listed, no setup file: the inline list links the setup on /hardware.
    c = _box(web, tmp_path, monkeypatch)
    assert not tmp_path.joinpath(*SETUP).exists()
    _doc, inline = _inline(c)
    assert [(a.text, a["href"]) for a in inline.find("a", id="hw-usb-setup")] == [("USB setup ›", "/hardware#usb-setup")]
    assert not inline.present("usb-copybox")                                   # the setup itself stays on /hardware
    monkeypatch.setattr(usb_access, "rule_state", lambda *a, **k: usb_access.RuleState.CURRENT)
    monkeypatch.setattr(usb_access, "plugdev", lambda *a, **k: usb_access.Membership.MEMBER)
    _doc, inline = _inline(c)
    assert not inline.present("hw-usb-setup") and [rid for rid, _ in _rows(inline)] == ["r1", "r2"]


def test_an_spi_only_inline_list_has_no_usb_setup_link(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch, rows=ROWS[:1])
    _doc, inline = _inline(c)
    assert not inline.present("hw-usb-setup") and [rid for rid, _ in _rows(inline)] == ["r1"]


def test_an_invalid_list_says_so_inline_as_on_the_hardware_page(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch)
    tmp_path.joinpath("config", "radios.toml").write_text("not = [valid\n")
    _doc, inline = _inline(c)
    page = parse(c.get("/hardware").get_data(as_text=True))
    line = page.by_id("hardware-list-state").text
    assert line.partition(":")[0] == "The hardware list is invalid" and inline.present("hardware-list-state")
    assert inline.by_id("hardware-list-state").text == line
    assert inline.present("hw-add")                                            # anchor: the rest of the block


def test_the_add_page_offers_the_sticks_of_the_services_sysfs_root(web, tmp_path, monkeypatch):
    # The page lists the sticks the service's System sees (its sysfs root), never this host's: the Meshstick tree
    # offers 1-1.3; the default fake (no USB bus) offers no stick on the same page.
    # (the rule and the groups come from the same fake System too: nothing here reads this host)
    radios_fixture.write(tmp_path, ROWS[:1])
    tree = parse(web(system=_sysfs(STICKS)).get("/hardware/add").get_data(as_text=True))
    r = web().get("/hardware/add")
    bare = parse(r.get_data(as_text=True))
    assert [f["data-add-port"] for f in tree.find("form", class_="hw-addrow") if f.has_attr("data-add-port")] == ["1-1.3"]
    assert r.status_code == 200 and bare.present("hw-addhat")                    # the page, with its HAT row ...
    assert not [f for f in bare.find("form", class_="hw-addrow") if f.has_attr("data-add-port")]   # ... and no stick


def _sysfs(root):
    """A fake whose USB probes read the sysfs tree `root` (set on the instance)."""
    fake = FakeSystem()
    fake.sys_root = str(root)
    return fake.system
