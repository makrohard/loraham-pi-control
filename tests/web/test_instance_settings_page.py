"""Item 7f, DEC-W40 and DEC-W60 on the console: a stack's Settings chooser has one entry per radio of its bands
("rN · band"); a listed instance opens its own settings (`radio=rN`), says it starts from the defaults, and its
Save and Reset write and clear config/stacks/<stack>@<rid>.toml alone; a band caller's radio keeps `band=`. A
fixed-band stack's second radio is its copy (K4ac: the hardware list's; no "add instance" entry, DEC-W344). Through
the console's routes; the saved files are read back."""
import tomllib

import pytest
import radios_fixture
from htmlq import parse

from lhpc.core.commands import Instance
from lhpc.core import config as cfgmod
from lhpc.core import radios
from lhpc.core.paths import Paths

ROWS = (radios.Radio("r1", "a", "uputronics", "433", ce="ce0"), radios.Radio("r3", "b", "uputronics", "433", ce="ce1"))


@pytest.fixture
def box(web, tmp_path, csrf):
    radios_fixture.write(tmp_path, ROWS)
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "chat", {"file_call": "DL2XYZ"})          # the bare stack's
    c = web()
    token = csrf(c, "/stacks?cfg=chat")

    def post(path, **form):
        return c.post(path, data={"_csrf": token, **form})
    return c, post, tmp_path


def _stored(tmp_path, name):
    p = tmp_path / "config" / "stacks" / name
    return tomllib.loads(p.read_text()) if p.exists() else {}


def _section(page, sid="chat"):
    return _block(page, f"stack-settings-{sid}")


def _block(page, el_id):
    s = page[page.index(f'id="{el_id}"'):]
    return s[:s.index("</details>")]


def test_the_chooser_names_each_radio_by_its_radio(box):
    # K6: every instance's settings are its own file, so every entry opens `radio=`; a band caller's page shows
    # its band's instance (r1), whose form names it
    c, _post, _tmp = box
    s = _section(c.get("/stacks?cfg=chat").get_data(as_text=True))
    doc = parse(s)
    links = {a["href"]: (a.text, a["aria-current"]) for a in doc.find("a")}
    assert links["/stacks?radio=r1&cfg=chat#stack-settings-chat"] == ("r1 · 433", "page")
    assert links["/stacks?radio=r3&cfg=chat#stack-settings-chat"] == ("r3 · 433", None)
    assert doc.find("input", type="hidden", name="radio", value="r1")


def test_an_instances_settings_show_its_own_value_and_say_it_starts_from_defaults(box):
    c, _post, tmp_path = box
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "chat", {"file_call": "DL1ABC"}, inst=Instance("r3"))
    s = _section(c.get("/stacks?cfg=chat&radio=r3").get_data(as_text=True))
    assert "chat@r3 starts from the defaults" in s
    assert 'value="DL1ABC"' in s and 'value="DL2XYZ"' not in s
    assert parse(s).find("input", type="hidden", name="radio", value="r3")


def test_an_instances_save_writes_its_own_file_alone(box):
    _c, post, tmp_path = box
    before = (tmp_path / "config" / "stacks" / "chat.toml").read_bytes()
    r = post("/stacks/chat/config", radio="r3", f_call="DL1ABC")
    assert r.status_code == 302 and "radio=r3" in r.headers["Location"]
    assert _stored(tmp_path, "chat@r3.toml").get("file_call") == "DL1ABC"
    assert (tmp_path / "config" / "stacks" / "chat.toml").read_bytes() == before


def test_an_instances_reset_clears_its_own_file_alone(box):
    _c, post, tmp_path = box
    post("/stacks/chat/config", radio="r3", f_call="DL1ABC")
    post("/stacks/chat/config/reset", radio="r3")
    assert "file_call" not in _stored(tmp_path, "chat@r3.toml")
    assert _stored(tmp_path, "chat.toml").get("file_call") == "DL2XYZ"


def test_a_form_naming_a_radio_without_an_instance_is_refused_and_writes_nothing(box):
    _c, post, tmp_path = box
    before = sorted(p.name for p in (tmp_path / "config" / "stacks").iterdir())
    # K4b: every enabled radio of chat's band has an instance (chat@r1 too), so only a radio of no list row is refused
    assert post("/stacks/chat/config", radio="r9", f_call="DL1ABC").status_code == 404
    assert sorted(p.name for p in (tmp_path / "config" / "stacks").iterdir()) == before


def test_a_fixed_band_stacks_second_radio_is_its_copy_with_no_instance_adding_entry(web, tmp_path):
    # K4ac (DEC-W344): the hardware list gives the copies; r4, 868's second radio, is meshcore@r4's own config, and
    # the greyed "add instance" entry is gone with the registry.
    radios_fixture.write(tmp_path, (radios.Radio("r2", "a", "uputronics", "868", ce="ce0"),
                                    radios.Radio("r4", "b", "uputronics", "868", ce="ce1")))
    page = web().get("/stacks?cfg=meshcore").get_data(as_text=True)
    s = page[page.index('id="stack-settings-meshcore"'):]
    s = s[:s.index("</details>")]
    assert 'href="/stacks?radio=r4&amp;cfg=meshcore#stack-settings-meshcore">r4 · 868</a>' in s
    assert "add instance" not in s and "add one to use it" not in s


def test_an_instances_page_shows_its_own_value_of_every_field(box):
    c, _post, tmp_path = box
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "chat", {"file_tx_freq": "433.900"}, inst=Instance("r3"))
    assert 'value="433.900"' in _section(c.get("/stacks?cfg=chat&radio=r3").get_data(as_text=True))
    assert 'value="433.900"' not in _section(c.get("/stacks?cfg=chat").get_data(as_text=True))


def test_an_instances_save_writes_its_own_file_with_its_auto_start_ticks(web, tmp_path, csrf):
    # K6 + Q-09 C: the instance's save writes its own settings (rf_log included) and its auto-start ticks to its own
    # file; the remotes stay global, offered on its page too
    radios_fixture.write(tmp_path, (*ROWS, radios.Radio("r2", "c", "meshstick-1262", "868", usb_serial="MSTICK01")))
    c = web()
    token = csrf(c, "/stacks?cfg=kiss")
    body = c.get("/stacks?cfg=kiss&radio=r3").get_data(as_text=True)
    page = _section(body, "kiss")
    assert 'name="c_autostart_' in page and 'name="remote_' not in page      # UI-REORG c3: remotes in Install
    assert 'name="remote_' in _block(body, "stack-install-kiss--repositories")
    r = c.post("/stacks/kiss/config", data={"_csrf": token, "radio": "r3", "c_kiss_port": "8003", "c_rf_log": "",
                                           "c_autostart_loraham-kiss-serial": "on"})
    assert r.status_code == 302
    own = _stored(tmp_path, "kiss@r3.toml")
    assert own.get("__r__loraham-kiss-tnc__kiss_port", own.get("kiss_port")) in (8003, "8003")
    assert own.get("autostart_loraham-kiss-serial") == "on"
    # one tick per radio: the stack's kiss.toml gains none, and no per-band file appears
    assert not any(k[:10] == "autostart_" for k in _stored(tmp_path, "kiss.toml"))
    assert not (tmp_path / "config" / "stacks" / "kiss@433.toml").exists()


def test_13_12_1_the_global_controls_are_on_every_instances_page(box):
    c, _post, _tmp = box
    for url in ("/stacks?cfg=kiss", "/stacks?cfg=kiss&radio=r3"):
        body = c.get(url).get_data(as_text=True)
        assert "Optional components" in _section(body, "kiss"), url
        assert "Source remotes (GitHub)" in _block(body, "stack-install-kiss--repositories"), url   # c3: Install


def test_an_instances_page_shows_its_own_run_command(box):
    c, _post, tmp = box
    page, run = c.get("/stacks?cfg=chat&radio=r3").get_data(as_text=True), f"{tmp}/state/loraham"
    assert f"--data-socket {run}/lora-r3.sock --conf-socket {run}/loraconf-r3.sock" in page
    assert "lora-r1.sock" not in page


# ---- Meshtastic's backend (plan MT v6 §3.3, T5e): unsaved, a save stores it only when it differs from the static
# default; once stored, every posted backend is kept (A1e) ----

SPI_ROWS = radios_fixture.RADIOS                         # r1 LoRaHAM 433, r2 LoRaHAM 868: SPI models, unsaved = spi


def _form(c, sid, rid):
    """Every field the instance's Config form posts as rendered (checkboxes only when ticked): a browser's round trip."""
    import htmlq
    doc = htmlq.parse(c.get(f"/stacks?cfg={sid}&radio={rid}").get_data(as_text=True))
    form = next(f for f in doc.find("form") if f["action"] == f"/stacks/{sid}/config")
    scope = doc.within(form)
    names = [e["name"] for e in scope.find("select")] + [
        e["name"] for e in scope.find("input") if e["type"] != "checkbox" or e.has_attr("checked")]
    return {n: scope.field_default(n) or "" for n in names if n and n != "_csrf"}


@pytest.mark.parametrize("binary", [None, b"... TransparentDevice ..."], ids=["no-build", "transparent-build"])
def test_a_full_form_round_trip_of_an_unsaved_spi_radio_stores_no_backend(web, tmp_path, csrf, binary):
    # the round trip stores no backend; the first start then decides it
    from lhpc.core import instances
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    radios_fixture.write(tmp_path, SPI_ROWS)
    if binary:
        (tmp_path / "build" / "tools" / "meshtasticd").mkdir(parents=True)
        (tmp_path / "build" / "tools" / "meshtasticd" / "meshtasticd").write_bytes(binary)
    c = web()
    token = csrf(c, "/stacks?cfg=meshtastic")
    form = _form(c, "meshtastic", "r2")
    assert form.get("c_backend") == "spi", form                    # the view shows the static default
    import htmlq
    resp = c.get("/stacks?cfg=meshtastic&radio=r2")
    page = htmlq.parse(resp.get_data(as_text=True))
    mt = page.within(next(f for f in page.find("form") if f["action"] == "/stacks/meshtastic/config"))
    assert resp.status_code == 200 and mt.find("select", name="c_backend") and mt.find(   # its form, then the absence
        "input", name="c_autostart_meshtastic-bridge") == []                    # no tick: the backend admits the bridge
    notes = [e.text for e in mt.find("em") if "next start" in e.text]            # what it takes is said beside the value
    assert (len(notes), all("takes daemon" in n for n in notes)) == (1 if binary else 0, True), notes
    r = c.post("/stacks/meshtastic/config", data={**form, "_csrf": token, "c_node_name": "Field", "c_node_short": "F1"})
    assert r.status_code == 302
    own = _stored(tmp_path, "meshtastic@r2.toml")
    assert own and not [k for k in own if k.endswith("backend")], own
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    with instances.first_start(svc, "meshtastic", instances.copy_of(svc, "meshtastic", "r2")[0], True) as refused:
        pass
    # the first start decides it (D3): daemon on a transparent build, else it stays unsaved and runs spi
    assert (_stored(tmp_path, "meshtastic@r2.toml").get("backend"), refused) == ("daemon" if binary else None, None)


def test_a_posted_backend_other_than_the_static_default_is_stored_and_kept(web, tmp_path, csrf):
    radios_fixture.write(tmp_path, SPI_ROWS)
    c = web()
    token = csrf(c, "/stacks?cfg=meshtastic")
    post = {**_form(c, "meshtastic", "r2"), "_csrf": token, "c_node_name": "Field", "c_node_short": "F1"}
    assert c.post("/stacks/meshtastic/config", data={**post, "c_backend": "daemon"}).status_code == 302
    assert _stored(tmp_path, "meshtastic@r2.toml").get("backend") == "daemon"
    again = _form(c, "meshtastic", "r2")
    assert again["c_backend"] == "daemon"
    assert c.post("/stacks/meshtastic/config", data={**again, "_csrf": token}).status_code == 302
    assert _stored(tmp_path, "meshtastic@r2.toml").get("backend") == "daemon"       # a second round trip keeps it


def test_spi_posted_over_a_saved_daemon_is_stored_and_a_round_trip_keeps_it(web, tmp_path, csrf):
    # A1e T5g (an operator's backend choice persists): a stored backend has no default in the save canon, so `spi`
    # equal to the static default is stored over a saved daemon
    radios_fixture.write(tmp_path, SPI_ROWS)
    c = web()
    token = csrf(c, "/stacks?cfg=meshtastic")
    post = {**_form(c, "meshtastic", "r2"), "_csrf": token, "c_node_name": "Field", "c_node_short": "F1"}
    assert c.post("/stacks/meshtastic/config", data={**post, "c_backend": "daemon"}).status_code == 302
    assert c.post("/stacks/meshtastic/config", data={**post, "c_backend": "spi"}).status_code == 302
    assert _stored(tmp_path, "meshtastic@r2.toml").get("backend") == "spi"
    again = _form(c, "meshtastic", "r2")
    assert again["c_backend"] == "spi"
    assert c.post("/stacks/meshtastic/config", data={**again, "_csrf": token}).status_code == 302
    assert _stored(tmp_path, "meshtastic@r2.toml").get("backend") == "spi"          # the round trip keeps it
