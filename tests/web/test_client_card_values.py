"""A client stack's card ("Daemon radio parameters" on the Apps page and on its own page): its form carries what it showed, so
a card left open saves only what was typed on it; the rows the stack sets itself cannot be typed over; and it says when the
installed program is older than this LHPC."""
import pytest
import radios_fixture
from htmlq import parse

from lhpc.core import commands, radios, stackupdates
from lhpc.core import config as cfgmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

OLDER = "may not take every value"
PAGES = {"apps-page": "/stacks?dp={sid}&radio=r1", "own-page": "/stacks/{sid}/menu/stack-daemon-params-{sid}?radio=r1"}


@pytest.fixture
def box(web, tmp_path):
    def make(band):
        radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", band),))
        return web(system=FakeSystem().system)
    return make


def _put(tmp_path, sid, **stored):
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), sid, stored, inst=commands.Instance("r1"))


def _stored(tmp_path, sid):
    stored = cfgmod.load_stack_config(Paths(runtime_root=tmp_path), sid, inst=commands.Instance("r1"))
    return {k: str(v) for k, v in stored.items() if str(v)}


def _card(client, sid, page):
    """(the page's text, the fields a browser posts from the card's form)."""
    text = client.get(PAGES[page].format(sid=sid)).get_data(as_text=True)
    doc = parse(text)
    form = doc.within(doc.find("form", action=f"/stacks/{sid}/daemon-params")[0])
    names = {e["name"] for tag in ("input", "select") for e in form.find(tag) if e["name"] and not e.has_attr("disabled")}
    return text, {n: form.field_default(n) for n in names}


@pytest.mark.parametrize("page", PAGES)
def test_a_card_left_open_saves_only_what_was_typed_and_returns_to_its_page(box, tmp_path, page):
    c = box("868")
    _put(tmp_path, "meshcore", file_preset="eu_uk_long")
    _text, fields = _card(c, "meshcore", page)
    assert fields["dp_SF"] == "11"
    _put(tmp_path, "meshcore", file_preset="eu_uk_narrow")
    res = c.post("/stacks/meshcore/daemon-params", data={**fields, "dp_CADWAIT": "900"})
    assert _stored(tmp_path, "meshcore") == {"file_preset": "eu_uk_narrow", "dp_CADWAIT": "900"}
    assert ("/menu/stack-daemon-params-meshcore" in res.headers["Location"]) is (page == "own-page")


def test_apply_live_of_a_card_left_open_stores_only_what_was_typed(box, tmp_path):
    c = box("868")
    _put(tmp_path, "meshcore", file_preset="eu_uk_long")
    _text, fields = _card(c, "meshcore", "apps-page")
    _put(tmp_path, "meshcore", file_preset="eu_uk_narrow")
    c.post("/stacks/meshcore/daemon-params/apply", data={**fields, "dp_CADWAIT": "900"})
    assert _stored(tmp_path, "meshcore") == {"file_preset": "eu_uk_narrow", "dp_CADWAIT": "900"}


def test_the_rows_a_stack_sets_itself_cannot_be_typed_over(box):
    text, fields = _card(box("433"), "meshcom", "apps-page")
    assert {n for n in fields if n.startswith("dp_")} == {
        "dp_POWER", "dp_CADMONITOR", "dp_CADRSSI", "dp_CADWAIT", "dp_CADIDLE", "dp_CADTXAFTERTIMEOUT"}
    doc = parse(text)
    panel = doc.within(doc.by_id("stack-daemon-params-meshcom"))
    greyed = {panel.within(tr).find("th")[0].text for tr in panel.find("tr") if tr.has_class("greyed")}
    assert greyed == {"MODE", "FREQ", "SF", "BW", "CR", "CRC", "LDRO", "PREAMBLE", "SYNC", "TXMODE", "TXQUEUE"}
    assert "MeshCom's node sets the greyed values" in " ".join(panel.text.split())


@pytest.mark.parametrize("button", ["", "/reset"], ids=["save", "reset"])
def test_the_page_names_no_greyed_row_after_save_or_reset(box, button):
    c = box("433")
    _text, fields = _card(c, "meshcom", "apps-page")
    text = c.post(f"/stacks/meshcom/daemon-params{button}", data={**fields, "dp_CADWAIT": "900"}, follow_redirects=True).get_data(as_text=True)
    assert "saved the daemon settings of meshcom@r1" in text and "not saved" not in text


@pytest.mark.parametrize("older", ["rebuild-pending", "update-available"])
@pytest.mark.parametrize("page", PAGES)
def test_the_card_says_that_the_installed_program_is_older(box, monkeypatch, page, older):
    c = box("868")
    assert OLDER not in _card(c, "meshcore", page)[0]
    if older == "rebuild-pending":
        monkeypatch.setattr(ControllerService, "start_readiness", lambda self, *a, **k: ([], ["meshcore-node"]))
    else:
        verdicts = stackupdates.verdicts
        monkeypatch.setattr(stackupdates, "verdicts", lambda *a: {
            cid: ("behind" if cid == "meshcore-node" else v[0], *v[1:]) for cid, v in verdicts(*a).items()})
    doc = parse(_card(c, "meshcore", page)[0])
    panel = doc.within(doc.by_id("stack-daemon-params-meshcore"))
    assert OLDER in " ".join(panel.text.split())
    codes = {" ".join(e.text.split()) for e in panel.find("code")}
    assert "lhpc update meshcore" in codes and "lhpc build meshcore" not in codes      # a prebuilt stack refuses a build
