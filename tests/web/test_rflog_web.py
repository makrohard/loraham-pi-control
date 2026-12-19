"""The RF log page — radio row (W4), stack row, the switches at the bottom, the scoped Clear and
Clear all — and the dashboard's RF-log links: all driven by the registry, authorized by nothing
else."""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit

import launch_band_fixture
import pytest

from htmlq import parse
from lhpc.core import config as cfgmod, instances, radios, rflog
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _logs(tmp_path, name, text=""):
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "logs" / name).write_text(text)
    return tmp_path / "logs" / name


def _links(doc, target, job, radio=""):
    """The links to one RF log, by their parsed URL (query order is nobody's contract)."""
    want = {"job": [job], **({"radio": [radio]} if radio else {})}
    return [a for a in doc.find("a") if a["href"] and urlsplit(a["href"]).path == f"/logs/{target}"
            and parse_qs(urlsplit(a["href"]).query) == want]


def _rfline(doc, band):
    """The daemon row's RF-log line of the radio card on `band` (each running stack's heading links its own file too)."""
    card = doc.within(doc.find("div", **{"data-radio-band": band})[0])
    return doc.within(card.find("span", class_="rfline")[0])


def _row(doc, label):
    return doc.within(doc.find("nav", **{"aria-label": label})[0])


def _owner_values(paths):
    # K6 (DEC-W384k): each instance's own switch, (owner, rid) -> value
    from lhpc.core.commands import stack_instances
    from lhpc.core.manifest import load_manifest
    stacks = {s.id: s for s in load_manifest()}
    return {(e.owner, i.rid): cfgmod.load_stack_config(paths, e.owner, inst=i).get(e.key)
            for e in rflog.REGISTRY for i in stack_instances(stacks[e.owner], paths)}


def _scripts(doc):
    return [(s["src"] or "").split("?")[0] for s in doc.find("script")]      # the path, without the version query


# ---- the switches at the bottom of the page ---------------------------------------------------

def test_the_stack_switch_saves_one_key_on_the_owner_and_returns_to_the_page(tmp_path, web, csrf):
    c = web()
    paths = Paths(runtime_root=tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=paths)
    from lhpc.core.commands import Instance          # K6: kiss@r1's own file (the default list's 433 radio)
    r1 = Instance("r1")
    assert svc.save_config_bundle("kiss", values={"rx_only": "on"}).ok
    before = cfgmod.load_stack_config(paths, "kiss", inst=r1)
    r = c.post("/stacks/graywolf/rflog", data={"_csrf": csrf(c), "value": "off", "from": "logs",
                                               "job": "rf-kiss.log"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/logs/loraham-kiss-tnc?job=rf-kiss.log")
    after = cfgmod.load_stack_config(paths, "kiss", inst=r1)
    assert after["rf_log"] == "off" and {k: v for k, v in after.items() if k != "rf_log"} == before
    assert cfgmod.load_stack_config(paths, "kiss", inst=Instance("r2"))["rf_log"] == "off"   # every instance
    assert all("rf_log" not in cfgmod.load_stack_config(paths, "graywolf", inst=i) for i in (None, r1))
    doc = parse(c.get("/logs/loraham-kiss-tnc?job=rf-kiss.log").get_data(as_text=True))
    form = doc.within(doc.by_id("rflog-switch"))
    assert form.field_default("value") == "off" and form.field_default("from") == "logs"
    assert form.field_default("job") == "rf-kiss.log"
    # Without `from=logs` (another page's form) the save lands on the owner's Settings.
    r = c.post("/stacks/graywolf/rflog", data={"_csrf": csrf(c), "value": "on"})
    assert r.status_code == 302 and "/stacks?open=graywolf#stack-settings-graywolf" in r.headers["Location"]


def test_switch_requires_csrf_and_a_known_stack(tmp_path, web, csrf):
    c = web()
    assert c.post("/stacks/graywolf/rflog", data={"value": "off"}).status_code == 400
    assert c.post("/stacks/nope/rflog", data={"_csrf": csrf(c), "value": "off"}).status_code == 404
    r = c.post("/stacks/chat/rflog", data={"_csrf": csrf(c), "value": "off"})   # no RF log
    assert r.status_code == 302
    assert not (tmp_path / "config" / "stacks").exists()


def test_the_page_says_restart_required_after_a_live_change(monkeypatch, web, csrf):
    from lhpc.core import instances                      # K6: kiss@r1 runs (its own process)
    monkeypatch.setattr(instances, "instance_runs",
                        lambda svc, c, i, b="": getattr(i, "rid", "") == "r1" and svc.stack_of(c.id) == "kiss")
    c = web()
    url = "/logs/loraham-kiss-tnc?job=rf-kiss.log"
    assert not parse(c.get(url).get_data(as_text=True)).present("rflog-restart")
    assert c.post("/stacks/graywolf/rflog", data={"_csrf": csrf(c), "value": "off"}).status_code == 302
    # The typed flag (`rflog_switch(...)["restart_required"]`) is owned by tests/core; the page
    # renders it only as this phrase, so the phrase is asserted inside the stack form.
    doc = parse(c.get(url).get_data(as_text=True))
    assert doc.within(doc.by_id("rflog-switch")).present("rflog-restart")


def test_logging_sets_every_owner_at_once_and_shows_mixed(tmp_path, web, csrf):
    c = web()
    paths = Paths(runtime_root=tmp_path)
    url = "/logs/loraham-kiss-tnc?job=rf-kiss.log"
    r = c.post("/rflog/all", data={"_csrf": csrf(c), "value": "off", "job": "rf-kiss.log"})
    assert r.status_code == 302 and r.headers["Location"].endswith(url)
    assert set(_owner_values(paths).values()) == {"off"}
    doc = parse(c.get(url).get_data(as_text=True))
    assert doc.by_id("rflog-all-state")["data-state"] == "off"
    assert doc.within(doc.by_id("rflog-all")).field_default("value") == "off"
    assert c.post("/stacks/graywolf/rflog", data={"_csrf": csrf(c), "value": "on"}).status_code == 302
    doc = parse(c.get(url).get_data(as_text=True))
    assert doc.by_id("rflog-all-state")["data-state"] == "mixed"
    # A bad value changes nothing; without a CSRF token the route refuses outright.
    assert c.post("/rflog/all", data={"_csrf": csrf(c), "value": "maybe", "job": "rf-kiss.log"}).status_code == 302
    assert c.post("/rflog/all", data={"value": "on", "job": "rf-kiss.log"}).status_code == 400
    doc = parse(c.get(url).get_data(as_text=True))
    assert doc.by_id("rflog-all-state")["data-state"] == "mixed" and _owner_values(paths)[("daemon", "r1")] == "off"


# ---- the page ----------------------------------------------------------------------------------

@pytest.mark.parametrize("rid, band", [("r1", "433"), ("r2", "868")])
def test_the_page_has_a_radio_row_and_the_stack_row_of_that_radio(tmp_path, rid, band, web):
    """W4: both rows are plain links. The radio row lists every enabled radio and marks the shown one; the stack row
    is the registry's answer for that radio (owned by tests/core), rendered complete, each pill carrying the radio so
    the next page opens on the same one."""
    c = web()
    doc = parse(c.get(f"/logs/loraham-kiss-tnc?job=rf-kiss.log&radio={rid}").get_data(as_text=True))
    radios_row = _row(doc, "RF log radios")
    assert [a.text for a in radios_row.find("a")] == ["r1 · 433", "r2 · 868"]
    assert [a.text for a in radios_row.find("a", **{"aria-current": "page"})] == [f"{rid} · {band}"]
    for r in ("r1", "r2"):   # #75: each pill opens that radio's own file, also from the band-less file's page
        assert len(_links(radios_row, "loraham-kiss-tnc", f"{r}/rf-kiss.log", r)) == 1
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    expected = svc.rflog_switcher("rf-kiss.log", rid)["stacks"]
    stacks = _row(doc, "RF logs")
    assert len(stacks.find("a")) == len(expected) > 1
    for st in expected:
        assert len(_links(stacks, st["target"], st["job"], rid)) == 1, st
    assert [a.text for a in stacks.find("a", **{"aria-current": "page"})] == ["graywolf"]
    assert doc.within(doc.by_id("rflog-clear")).field_default("job") == "rf-kiss.log"
    assert doc.within(doc.by_id("rflog-clear")).field_default("radio") == rid


@pytest.mark.no_default_hardware   # a box without a list (per-radio files: below)
def test_without_a_list_a_typed_013x_band_file_is_a_plain_job_log(web):
    # LEGACY-RFLOG (his word 11-18): the 0.13.x band file is no RF log: no RF view, switcher or Clear
    c = web()
    r = c.get("/logs/loraham-daemon?job=rf-daemon-868.log")
    doc = parse(r.get_data(as_text=True))
    assert r.status_code == 200 and not doc.by_id("rfview") and not doc.by_id("rflog-clear")
    assert not doc.find("nav", **{"aria-label": "RF logs"})


def test_a_rid_that_is_no_radio_of_the_list_is_refused_by_name(web):
    c = web()
    r = c.get("/logs/loraham-kiss-tnc?job=rf-kiss.log&radio=r9")
    assert (r.status_code, "r9" in r.get_data(as_text=True)) == (404, True)
    assert c.get("/logs/loraham-kiss-tnc?job=rf-kiss.log&radio=").status_code == 400
    assert c.get("/api/logs/loraham-kiss-tnc?radio=r9").status_code == 404


@pytest.mark.parametrize("url", ["/logs/loraham-kiss-tnc?job=rf-made-up.log",
                                 "/logs/loraham-daemon?job=rf-kiss.log",       # not this writer's
                                 "/logs/loraham-kiss-tnc"])
def test_other_logs_get_neither_switcher_nor_clear(url, web):
    r = web().get(url)
    doc = parse(r.get_data(as_text=True))
    assert r.status_code == 200 and doc.present("log-card")              # anchor: the log page itself rendered
    assert not doc.find("nav", **{"aria-label": "RF logs"}) and not doc.find("nav", **{"aria-label": "RF log radios"})
    assert not doc.find("input", name="job") and not doc.find("form", action="/rflog/all")


def test_page_and_api_show_both_segments(tmp_path, web):
    _logs(tmp_path, "rf-kiss.log.1", "old\n")
    _logs(tmp_path, "rf-kiss.log", "new\n")
    c = web()
    assert c.get("/api/logs/loraham-kiss-tnc?job=rf-kiss.log").get_json()["lines"] == ["old", "new"]
    absent = c.get("/api/logs/loraham-daemon?job=rf-daemon-433.log").get_json()   # no file yet
    assert absent["lines"] == [] and absent["path"] == "" and absent["running"] is False


def test_clear_empties_only_the_shown_log(tmp_path, web, csrf):
    a = _logs(tmp_path, "rf-kiss.log", "a\n")
    a1 = _logs(tmp_path, "rf-kiss.log.1", "old\n")
    b = _logs(tmp_path, "rf-meshcom.log", "b\n")
    c = web()
    r = c.post("/logs/loraham-kiss-tnc/clear", data={"_csrf": csrf(c), "job": "rf-kiss.log"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/logs/loraham-kiss-tnc?job=rf-kiss.log")
    assert a.read_text() == "" and not a1.exists() and b.read_text() == "b\n"


@pytest.mark.parametrize("target,job,status", [
    ("loraham-kiss-tnc", "rf-made-up.log", 404),     # absent from the registry, whatever its name
    ("loraham-daemon", "rf-kiss.log", 404),          # registered, but not this writer's
    ("loraham-kiss-tnc", "../rf-kiss.log", 404),
    ("loraham-kiss-tnc", "rf-kiss.txt", 404),
    ("bogus", "rf-kiss.log", 404),
])
def test_clear_refuses_everything_outside_the_registry(tmp_path, target, job, status, web, csrf):
    keep = [_logs(tmp_path, n, "keep\n") for n in ("rf-kiss.log", "rf-made-up.log", "rf-kiss.txt")]
    c = web()
    assert c.post(f"/logs/{target}/clear", data={"_csrf": csrf(c), "job": job}).status_code == status
    assert all(p.read_text() == "keep\n" for p in keep)


def test_clear_requires_csrf_and_refuses_a_symlink(tmp_path, web, csrf):
    outside = tmp_path / "outside.log"
    outside.write_text("precious\n")
    (tmp_path / "logs").mkdir()
    os.symlink(outside, tmp_path / "logs" / "rf-meshcom.log")
    c = web()
    assert c.post("/logs/meshcom-bridge/clear", data={"job": "rf-meshcom.log"}).status_code == 400
    assert c.post("/logs/meshcom-bridge/clear",
                  data={"_csrf": csrf(c), "job": "rf-meshcom.log"}).status_code == 302
    assert outside.read_text() == "precious\n"


def test_clear_all_empties_every_registered_log_and_nothing_else(tmp_path, web, csrf):
    jobs = [j for e in rflog.REGISTRY for _b, j in e.jobs]
    live = [_logs(tmp_path, j, "x\n") for j in jobs]
    prev = [_logs(tmp_path, j + ".1", "old\n") for j in jobs]
    keep = [_logs(tmp_path, n, "keep\n") for n in ("rf-made-up.log", "start-loraham-daemon-433.log")]
    c = web()
    assert c.post("/rflog/clear-all", data={"job": "rf-kiss.log"}).status_code == 400   # no CSRF
    assert all(p.read_text() == "x\n" for p in live)
    r = c.post("/rflog/clear-all", data={"_csrf": csrf(c), "job": "rf-kiss.log"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/logs/loraham-kiss-tnc?job=rf-kiss.log")
    assert all(p.read_text() == "" for p in live) and not any(p.exists() for p in prev)
    assert all(p.read_text() == "keep\n" for p in keep)
    doc = parse(c.get("/logs/loraham-kiss-tnc?job=rf-kiss.log").get_data(as_text=True))
    assert doc.by_id("rflog-clear-all")["data-confirm"] and doc.by_id("rflog-clear")["data-confirm"]
    assert doc.by_id("rflog-clear-all")["data-confirm"] != doc.by_id("rflog-clear")["data-confirm"]


# ---- the dashboard's second line -----------------------------------------------------------------

def test_the_dashboard_links_the_bands_rf_logs(tmp_path, web, monkeypatch, daemon_record):
    """In each radio card's daemon row: the daemon's file for that band, then the file of
    every running stack the registry knows — on its own band only. No file exists yet: the links
    still lead to a page (200), and its viewer data reports no file (the page itself carries no
    structural empty-state marker to assert)."""
    # Stage L5 (W7-8a): the daemon's links are its radios' files; the hardware list holds r1 (433) and r2 (868).
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "radios.toml").write_text(radios.render(
        (radios.Radio("r1", "low", "loraham", "433"), radios.Radio("r2", "high", "loraham", "868"))))

    def factory():
        svc = ControllerService(
            system=FakeSystem(cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["meshtasticd"]},
                              # Q16: the hardware list resolves 433 to r1, so the fake answers on its socket
                              unix_replies={"/fake/state/loraham/loraconf-r1.sock":
                                            b"STATUS RADIO=READY ID=r1 BOUND=- TXMODE=MANAGED\n"}).system,
            paths=Paths(runtime_root=tmp_path))
        # The band a running instance gives (K6: no band marker; a real start needs a radio)
        launch_band_fixture.set_launch_band(svc, "meshtastic", "868")   # K6: its running band (13.12.5: no marker)
        return svc
    real = instances.recorded_bands
    monkeypatch.setattr(instances, "recorded_bands",   # #75: meshtastic@r2's launch record (868): its link is its file
                        lambda svc, sid: {"r2": "868"} if sid == "meshtastic" else real(svc, sid))
    daemon_record("r1", "433")                   # a card's RF links sit in its recorded daemon's row
    daemon_record("r2", "868")
    c = web(service_factory=factory)
    doc = parse(c.get("/").get_data(as_text=True))
    col433, col868 = _rfline(doc, "433"), _rfline(doc, "868")
    # Every link carries the card's radio (W4), so the page opens on it (the stack's running band, not
    # its manifest default).
    assert len(_links(col433, "loraham-daemon", "r1/rf-daemon.log", "r1")) == 1
    assert not _links(col433, "meshtastic", "r1/rf-meshtastic.log", "r1")
    assert len(_links(col868, "loraham-daemon", "r2/rf-daemon.log", "r2")) == 1
    assert len(_links(col868, "meshtastic", "r2/rf-meshtastic.log", "r2")) == 1
    assert not _links(col868, "meshtastic", "rf-meshtastic.log", "r2")    # #75: never the band-less file
    assert not _links(col868, "loraham-kiss-tnc", "r2/rf-kiss.log", "r2")    # not running
    r = c.get(_links(col868, "meshtastic", "r2/rf-meshtastic.log", "r2")[0]["href"])
    assert r.status_code == 200
    # The empty state as a typed field: the page's viewer data reports no file (the empty path).
    d = c.get("/api/rflog/meshtastic?job=rf-meshtastic.log").get_json()
    assert d["path"] == "" and d["records"] == []


@pytest.mark.parametrize("url,data", [("/stacks/reticulum/rflog", {"value": "on", "from": "logs"}),
                                      ("/rflog/all", {"value": "on"}), ("/logs/rns/clear", {}),
                                      ("/rflog/clear-all", {})])
def test_the_radio_follows_from_the_dashboard_through_the_page_and_its_bottom_forms(tmp_path, web, csrf,
                                                                                    url, data, daemon_record, monkeypatch):
    """W4: Reticulum runs on 868 only (r2 on the default list). Running on r2, its RF-log link on r2's card, the page
    it opens, and every bottom action's redirect stay on r2 — the radio is carried."""
    def factory():
        svc = ControllerService(
            system=FakeSystem(cmdlines_data={100: ["loraham_daemon", "--radio", "868", "--id", "r2"], 200: ["loraham-rns-node", "--config", "x"]},
                              unix_replies={"/fake/state/loraham/loraconf-r2.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"}).system,
            paths=Paths(runtime_root=tmp_path))
        # The band a running instance gives (K6: no band marker; a real start needs a radio)
        svc.launch_band = lambda sid, d="": "868" if sid == "reticulum" else d   # K6: its running band (13.12.5: no marker)
        return svc
    daemon_record("r2", "868")                   # the RF link sits in r2's recorded daemon row
    real = instances.recorded_bands               # B3b: r2's launch record (868): its link is its file, like meshtastic's
    monkeypatch.setattr(instances, "recorded_bands", lambda svc, sid: {"r2": "868"} if sid == "reticulum" else real(svc, sid))
    c = web(service_factory=factory)
    link = _links(_rfline(parse(c.get("/").get_data(as_text=True)), "868"), "rns", "r2/rf-reticulum.log", "r2")   # B3b: RF log per radio (plan reti v21 §1)
    assert len(link) == 1
    doc = parse(c.get(link[0]["href"]).get_data(as_text=True))
    assert [a.text for a in _row(doc, "RF log radios").find("a", **{"aria-current": "page"})] == ["r2 · 868"]
    assert doc.within(doc.by_id("rflog-switch")).field_default("radio") == "r2"
    r = c.post(url, data={"_csrf": csrf(c), "job": "r2/rf-reticulum.log", "radio": "r2", **data})   # B3b: RF log per radio (plan reti v21 §1)
    loc = urlsplit(r.headers["Location"])
    assert r.status_code == 302 and loc.path == "/logs/rns"
    assert parse_qs(loc.query) == {"job": ["r2/rf-reticulum.log"], "radio": ["r2"]}   # B3b: RF log per radio (plan reti v21 §1)


# ---- the viewer's records and the Decrypt toggle -----------------------------------------------

KISS_LINE = '2026-09-12T16:05:01.020Z RX rssi=-71.00 snr=9.75 len=3 hex=010203 ascii="..."'


def test_the_records_api_parses_both_segments_and_is_registry_authorized(tmp_path, web):
    _logs(tmp_path, "rf-kiss.log.1", "old junk\n")
    _logs(tmp_path, "rf-kiss.log", KISS_LINE + "\n")
    c = web()
    d = c.get("/api/rflog/loraham-kiss-tnc?job=rf-kiss.log").get_json()
    assert d["target"] == "loraham-kiss-tnc" and d["path"].endswith("/logs/rf-kiss.log")
    assert [r["raw"] for r in d["records"]] == ["old junk", KISS_LINE]
    assert d["records"][1]["rssi"] == -71.0 and d["records"][1]["hex"] == "010203"
    assert set(d["records"][0]) == {"key", "raw"}
    for url in ("/api/rflog/loraham-kiss-tnc?job=rf-made-up.log", "/api/rflog/loraham-daemon?job=rf-kiss.log",
                "/api/rflog/loraham-kiss-tnc", "/api/rflog/bogus?job=rf-kiss.log"):
        assert c.get(url).status_code == 404


def test_the_decoded_api_exists_only_for_encrypted_logs_and_is_never_cached(tmp_path, monkeypatch, web):
    _logs(tmp_path, "rf-meshtastic.log", '{"timestamp":1789228997,"rssi":-67,"snr":11.25,"from":1,"to":2,"size":4,"bytes":"01020304"}\n')
    calls = []

    def fake(self, target, job, records):
        calls.append((target, job, len(records)))
        return {"records": [{**r, "status": "ok", "kind": "text", "peer": "!00000001", "decoded": "<b>hi</b>"}
                            for r in records], "error": ""}
    monkeypatch.setattr(ControllerService, "rflog_decode", fake)
    c = web()
    r = c.get("/api/rflog/meshtastic/decoded?job=rf-meshtastic.log")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    d = r.get_json()
    assert calls == [("meshtastic", "rf-meshtastic.log", 1)]
    assert d["error"] == "" and d["records"][0]["decoded"] == "<b>hi</b>" and d["records"][0]["kind"] == "text"


@pytest.mark.parametrize("url", [
    "/api/rflog/loraham-kiss-tnc/decoded?job=rf-kiss.log",         # plaintext: nothing to decode
    "/api/rflog/meshcom-bridge/decoded?job=rf-meshcom.log",        # plaintext
    "/api/rflog/loraham-daemon/decoded?job=rf-daemon-433.log",     # plaintext
    "/api/rflog/meshtastic/decoded?job=rf-kiss.log",               # registered, but not this writer's
    "/api/rflog/meshtastic/decoded?job=rf-made-up.log",            # absent from the registry
    "/api/rflog/meshtastic/decoded",                               # no job at all
])
def test_the_decoded_api_refuses_what_the_registry_cannot_decode(tmp_path, monkeypatch, url, web):
    """The registry-authorization boundary of the decoder route: 404, and the decoder never
    runs. The plaintext files exist, so the refusal is the registry's, not a missing file's."""
    for name in ("rf-kiss.log", "rf-meshcom.log", "rf-daemon-433.log", "rf-meshtastic.log"):
        _logs(tmp_path, name, KISS_LINE + "\n")
    monkeypatch.setattr(ControllerService, "rflog_decode",
                        lambda self, *a, **k: pytest.fail(f"the decoder ran for {url}"))
    assert web().get(url).status_code == 404


def test_a_decoder_level_error_is_reported_with_the_records_intact(tmp_path, monkeypatch, web):
    _logs(tmp_path, "rf-reticulum.log", KISS_LINE + "\n")
    monkeypatch.setattr(ControllerService, "rflog_decode",
                        lambda self, t, j, recs: {"records": [{**r, "status": "", "kind": "", "peer": "", "decoded": ""} for r in recs],
                                                  "error": "reticulum is not built — nothing to decode with"})
    d = web().get("/api/rflog/rns/decoded?job=rf-reticulum.log").get_json()
    assert d["error"] == "reticulum is not built — nothing to decode with" and d["records"][0]["raw"] == KISS_LINE


@pytest.mark.parametrize("url,encrypted", [
    ("/logs/meshtastic?job=rf-meshtastic.log", True),
    ("/logs/meshcore-node?job=rf-meshcore.log", True),
    ("/logs/rns?job=rf-reticulum.log", True),
    ("/logs/loraham-kiss-tnc?job=rf-kiss.log", False),
    ("/logs/loraham-daemon?job=r1/rf-daemon.log", False),
    ("/logs/meshcom-bridge?job=rf-meshcom.log", False),
])
def test_the_page_carries_the_table_and_decrypt_only_where_keys_can_open_it(url, encrypted, web):
    doc = parse(web().get(url).get_data(as_text=True))
    assert doc.by_id("rfview") and doc.by_id("rf-cols") and doc.by_id("rf-raw")
    assert not doc.find("input", type="search") and not doc.find("select", id="rf-dir")   # no filter
    assert doc.by_id("log-card")["data-decoder"] == ("1" if encrypted else "0")
    assert bool(doc.by_id("rf-decrypt")) == encrypted
    assert bool(doc.find("th", **{"data-col": "decoded"})) == encrypted
    assert bool(doc.find("input", value="decoded")) == encrypted
    if encrypted:
        # its own row, below the switcher, off by default
        nav = doc.find("nav", **{"aria-label": "RF logs"})[0]
        assert doc.index(nav) < doc.index(doc.by_id("rf-decrypt")) < doc.index(doc.by_id("rf-cols"))
        assert doc.by_id("rf-decrypt")["aria-pressed"] == "false"
    scripts = _scripts(doc)
    assert any(s.endswith("/rflog.js") for s in scripts) and not any(s.endswith("/logs.js") for s in scripts)


def test_a_run_log_page_keeps_the_plain_viewer(web):
    doc = parse(web().get("/logs/loraham-kiss-tnc").get_data(as_text=True))
    assert not doc.by_id("rfview") and not doc.by_id("rf-decrypt") and doc.by_id("logbox")
    scripts = _scripts(doc)
    assert any(s.endswith("/logs.js") for s in scripts) and not any(s.endswith("/rflog.js") for s in scripts)


def test_a_running_stacks_rf_log_link_and_page_name_the_radio_it_runs_on(tmp_path, web, monkeypatch):
    """W4 (moved from the dashboard's card, W250): Reticulum declares both bands; its instance runs on r2 (its launch
    record), so its Apps row's RF-log link carries r2 and opens r2's own file (B3b: each interface its own radio's), and
    that file's page without a radio opens on r2, never on the first radio."""
    from lhpc.core import instances
    monkeypatch.setattr(instances, "recorded", lambda svc, sid: {"r2"} if sid == "reticulum" else set())

    def factory():
        return ControllerService(
            system=FakeSystem(cmdlines_data={100: ["loraham_daemon", "--radio", "868", "--id", "r2"],
                                             200: ["loraham-rns-node", "--config", "x"]}).system,
            paths=Paths(runtime_root=tmp_path))
    c = web(service_factory=factory)
    doc = parse(c.get("/stacks/reticulum/body").get_data(as_text=True))
    assert len(_links(doc, "rns", "r2/rf-reticulum.log", "r2")) == 1   # B3b: RF log per radio (plan reti v21 §1)
    page = parse(c.get("/logs/rns?job=r2/rf-reticulum.log").get_data(as_text=True))   # B3b: RF log per radio (plan reti v21 §1)
    assert [a.text for a in _row(page, "RF log radios").find("a", **{"aria-current": "page"})] == ["r2 · 868"]


@pytest.mark.parametrize("url,data", [("/stacks/meshtastic/rflog", {"value": "on", "from": "logs"}),
                                      ("/rflog/all", {"value": "on"}), ("/logs/meshtastic/clear", {}),
                                      ("/rflog/clear-all", {})])
def test_a_stack_on_its_non_default_band_keeps_its_radio_through_the_page_and_its_bottom_forms(tmp_path, web, csrf,
                                                                                               url, data,
                                                                                               daemon_record,
                                                                                               monkeypatch):
    """W4: Meshtastic declares both bands and defaults to 868. Running on 433 (r1), its RF-log link on r1's card,
    the page it opens, and every bottom action's redirect stay on r1 — the radio is carried, never re-guessed toward
    the stack default (the case Reticulum carried before it ran on 868 only)."""
    def factory():
        svc = ControllerService(
            system=FakeSystem(cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["meshtasticd"]},
                              unix_replies={"/fake/state/loraham/loraconf-r1.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"}).system,
            paths=Paths(runtime_root=tmp_path))
        launch_band_fixture.set_launch_band(svc, "meshtastic", "433")   # K6: its running band (13.12.5: no marker)
        return svc
    real = instances.recorded_bands
    monkeypatch.setattr(instances, "recorded_bands",   # meshtastic@r1's launch record (433): its link is its file
                        lambda svc, sid: {"r1": "433"} if sid == "meshtastic" else real(svc, sid))
    daemon_record("r1", "433")                   # the RF link sits in r1's recorded daemon row
    c = web(service_factory=factory)
    link = _links(_rfline(parse(c.get("/").get_data(as_text=True)), "433"), "meshtastic", "r1/rf-meshtastic.log", "r1")
    assert len(link) == 1
    doc = parse(c.get(link[0]["href"]).get_data(as_text=True))
    assert [a.text for a in _row(doc, "RF log radios").find("a", **{"aria-current": "page"})] == ["r1 · 433"]
    assert doc.within(doc.by_id("rflog-switch")).field_default("radio") == "r1"
    r = c.post(url, data={"_csrf": csrf(c), "job": "r1/rf-meshtastic.log", "radio": "r1", **data})
    loc = urlsplit(r.headers["Location"])
    assert r.status_code == 302 and loc.path == "/logs/meshtastic"
    assert parse_qs(loc.query) == {"job": ["r1/rf-meshtastic.log"], "radio": ["r1"]}
