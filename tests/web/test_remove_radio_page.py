"""DEC-W39 through the console: each radio card has "Remove radio…" (greyed with what to stop first while it runs,
the same answer the refusal gives); GET /hardware/remove/<rid> is the confirm page (what goes, what stays, the
restore items); POST /hardware/remove removes only with the phrase, else changes nothing. Asserted on rendered
pages and on the saved hardware list."""
import html
import re

import radios_fixture

from lhpc.core import radio_daemon, radio_start, radios
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService

ROWS = (radios.Radio("r1", "low", "loraham", "433"), radios.Radio("r2", "high", "loraham", "868"),
        radios.Radio("r3", "spare", "meshstick-1262", "868", enabled=False, usb_port="1-1.9"))


def _box(web, tmp_path, monkeypatch, procs=(), running=()):
    radios_fixture.write(tmp_path, ROWS)
    monkeypatch.setattr(radio_start, "_daemon_procs", lambda svc: list(procs))
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, sid: sid in running)
    monkeypatch.setattr(ControllerService, "launch_band", lambda self, sid, default="": "868")
    return web()


def _text(page):
    return " ".join(page.replace("<code>", "").replace("</code>", "").split())


def _file(tmp_path):
    return (tmp_path / "config" / "radios.toml").read_bytes()


def test_each_radios_page_links_its_confirm_page(web, tmp_path, monkeypatch):
    # Redesign (W257): Remove lives on the radio's own page, which the list links.
    c = _box(web, tmp_path, monkeypatch)
    listing = c.get("/hardware").get_data(as_text=True)
    for rid in ("r1", "r2", "r3"):
        assert f'href="/hardware/radio/{rid}"' in listing, rid
        assert f'href="/hardware/remove/{rid}"' in c.get(f"/hardware/radio/{rid}").get_data(as_text=True), rid


def test_a_running_radios_button_is_greyed_with_what_to_stop(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch, procs=[radio_daemon.DaemonProc(4242, "id", rid="r1", band="433")])
    page = _text(c.get("/hardware/radio/r1").get_data(as_text=True))                   # its own page (W257)
    assert 'href="/hardware/remove/r1"' not in page and 'data-remove-blocked="r1"' in page
    assert "stop its daemon, then remove r1" in page


def test_the_confirm_page_is_one_question(web, tmp_path, monkeypatch, csrf):
    # W252: "Too wordy": one line "Remove rN (<model>)?" with Remove and Cancel; the detail is the CLI's.
    c = _box(web, tmp_path, monkeypatch)
    page = _text(c.get("/hardware/remove/r3").get_data(as_text=True))
    assert "Remove r3 (meshstick-1262)?" in page and 'name="confirm_phrase" value="remove-r3"' in page
    assert "What goes" not in page and "What stays" not in page
    assert ">Cancel</a>" in page


def test_the_confirm_page_warns_and_lists_what_is_deleted(web, tmp_path, monkeypatch):
    (tmp_path / "logs" / "r3").mkdir(parents=True)
    (tmp_path / "state" / "r3").mkdir(parents=True)
    page = _box(web, tmp_path, monkeypatch).get("/hardware/remove/r3").get_data(as_text=True)
    warning = _text(re.search(r'<p class="depnote depnote-bad">.*?</p>', page, re.S).group(0))
    assert "deletes everything of r3" in warning and "disable it instead" in warning and "lhpc backup before" in warning
    facts = re.search(r'<dl[^>]*id="remove-facts".*?</dl>', page, re.S).group(0)
    items = [html.unescape(x) for x in re.findall(r"<li>(.*?)</li>", facts)]
    assert items[0].startswith("its row in the hardware list") and items[1:] == ["logs/r3", "state/r3"]
    assert "State disabled Binding port 1-1.9 (no serial)" in _text(re.sub(r"<[^>]+>", " ", facts))


def test_a_page_older_than_the_hardware_list_removes_nothing(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch)
    (tmp_path / "logs" / "r3").mkdir(parents=True)
    old = re.search(r'name="revision" value="([^"]+)"', c.get("/hardware/remove/r3").get_data(as_text=True)).group(1)
    radios_fixture.write(tmp_path, (radios.Radio("r1", "new name", "loraham", "433"), *ROWS[1:]))
    before = _file(tmp_path)
    r = c.post("/hardware/remove", data={"_csrf": csrf(c), "rid": "r3", "confirm_phrase": "remove-r3", "revision": old})
    assert r.headers["Location"].endswith("/hardware/remove/r3")
    assert "The hardware list changed after this page was opened. Nothing was deleted." in c.get("/hardware/remove/r3").get_data(as_text=True)
    assert _file(tmp_path) == before and (tmp_path / "logs" / "r3").is_dir()


def test_the_web_answer_names_the_apply_of_a_page_nginx_has(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch)
    (tmp_path / "config" / "nginx").mkdir()
    (tmp_path / "config" / "nginx" / "lhpc.conf").write_text("    # meshcore@r3 web UI -> 127.0.0.1:8446\n")
    r = c.post("/hardware/remove", data=_form(c, csrf), follow_redirects=True)
    assert "nginx may still have a web page of r3. Press Apply on the Webserver page" in html.unescape(r.get_data(as_text=True))


def _form(c, csrf, rid="r3", phrase=""):
    """The confirm page's own form, as its button sends it."""
    page = c.get(f"/hardware/remove/{rid}").get_data(as_text=True)
    return {"_csrf": csrf(c), "rid": rid, "confirm_phrase": phrase or f"remove-{rid}",
            "revision": re.search(r'name="revision" value="([^"]+)"', page).group(1)}


def test_the_hardware_page_lists_old_data_only_when_there_is_some(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch)

    def line():
        m = re.search(r'<p[^>]*id="hardware-old-data".*?</p>', c.get("/hardware").get_data(as_text=True), re.S)
        return _text(re.sub(r"<[^>]+>", " ", html.unescape(m.group(0)))) if m else ""
    assert line() == ""
    for rid in ("r3", "r4", "r10"):                                    # r3 is in the list
        (tmp_path / "logs" / rid).mkdir(parents=True)
    assert line() == "Old data of removed radios: r4 Remove , r10 Remove"
    links = re.findall(r'href="(/hardware/remove/[^"]+)"', re.search(
        r'<p[^>]*id="hardware-old-data".*?</p>', c.get("/hardware").get_data(as_text=True), re.S).group(0))
    assert links == ["/hardware/remove/r4", "/hardware/remove/r10"]
    page = _text(c.get(links[0]).get_data(as_text=True))
    assert "Remove the old data of r4?" in page and "r4 is no longer in the hardware list" in page
    assert "<li>logs/r4</li>" in page and "disable it" not in page
    r = c.post("/hardware/remove", data=_form(c, csrf, "r4"), follow_redirects=True)
    assert "All old data of r4 removed." in r.get_data(as_text=True)
    assert line() == "Old data of removed radios: r10 Remove"
    (tmp_path / "config" / "local.toml").write_text("[stackweb\n")
    assert "cannot be read" in line() and "local.toml" in line()


def test_the_post_removes_with_the_phrase_only(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch)
    before = _file(tmp_path)
    r = c.post("/hardware/remove", data=_form(c, csrf, phrase="wrong"))
    assert r.status_code in (302, 303) and _file(tmp_path) == before
    r = c.post("/hardware/remove", data=_form(c, csrf))
    assert r.status_code in (302, 303)
    state = radios.load(Paths(runtime_root=tmp_path))
    assert [x.id for x in state.radios] == ["r1", "r2"]


def test_the_post_is_refused_while_it_runs(web, tmp_path, monkeypatch, csrf):
    c = _box(web, tmp_path, monkeypatch, running={"meshcore"})
    before = _file(tmp_path)
    r = c.post("/hardware/remove", data={"_csrf": csrf(c), "rid": "r2", "confirm_phrase": "remove-r2",
                                        "revision": radios.revision(Paths(runtime_root=tmp_path))})
    assert r.status_code in (302, 303) and _file(tmp_path) == before
    assert "r2 cannot be removed while it runs: stop meshcore, then remove r2" in _text(
        c.get("/hardware").get_data(as_text=True))


def test_the_post_needs_csrf(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch)
    before = _file(tmp_path)
    assert c.post("/hardware/remove", data={"rid": "r3", "confirm_phrase": "remove-r3"}).status_code == 400
    assert _file(tmp_path) == before


def test_the_confirm_page_of_a_running_radio_shows_the_refusal(web, tmp_path, monkeypatch):
    c = _box(web, tmp_path, monkeypatch, running={"meshcore"})
    page = _text(c.get("/hardware/remove/r2").get_data(as_text=True))
    assert "stop meshcore, then remove r2" in page and 'name="confirm_phrase"' not in page
