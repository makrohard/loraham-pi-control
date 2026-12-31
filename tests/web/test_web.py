"""Tests for the Flask web console: rendering, escaping, 404/405, security
headers, loopback binding, and proof that page loads are read-only."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys

import marker_fixture


import pytest

from htmlq import parse
from read_only_guard import ReadOnlyGuard
from seams import every_stack
from lhpc.adapters.web.app import _LOOPBACK_HOSTS, run_server
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService, _proc_start_time

import repo_paths
import launch_band_fixture


def _autostart(doc):
    """The dashboard's Autostart block: the section that carries the boot-restore toggle."""
    secs = [sec for sec in doc.find("section") if doc.within(sec).field_default("restore")]
    assert len(secs) == 1, "exactly one Autostart block"
    return secs[0]


def _metrics_table(doc):
    """The System box's table of the managed rows: the one holding the Time row."""
    return next(t for t in doc.find("table") if doc.within(t).present("sys-time-row"))


def test_dashboard_autostart_section_shows_state_and_last_result(tmp_path, web):
    # Autostart is plain configuration (no privilege), so the System box always carries the
    # switch — unlike the power actions beside it, which render only when logind allows them.
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.set_boot_restore(True).ok
    def autostart():
        doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
        return doc.within(_autostart(doc))

    sec = autostart()
    assert sec.text.startswith("Autostart stacks on boot: on")  # rule-10: a sentence for people (rule B2); the toggle's typed default is asserted beside it
    assert "no boot restore has run yet" in sec.text        # nothing has run on a fresh root
    assert sec.field_default("restore") == "off"            # toggle offers the flip
    assert [b.text for b in sec.find("button")] == ["Turn off"]

    assert svc.set_boot_restore(False).ok
    sec = autostart()
    assert sec.text.startswith("Autostart stacks on boot: off")  # rule-10: a sentence for people (rule B2); the toggle's typed default is asserted beside it
    assert sec.field_default("restore") == "on"
    assert [b.text for b in sec.find("button")] == ["Turn on"]


def test_dashboard_autostart_toggle_flips_the_setting_and_returns_to_the_dashboard(tmp_path, web, csrf):
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.set_boot_restore(False).ok
    c = web(service_factory=lambda: svc)
    token = csrf(c, "/")
    r = c.post("/boot-restore", data={"_csrf": token, "restore": "on", "from": "dash"})
    assert r.status_code in (302, 303) and r.headers["Location"].endswith("/")
    assert svc.boot_restore_enabled()[0] is True         # persisted, not just flashed


def test_dashboard_autostart_toggle_requires_csrf(tmp_path, web):
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.set_boot_restore(False).ok
    c = web(service_factory=lambda: svc)
    assert c.post("/boot-restore", data={"restore": "on", "from": "dash"}).status_code == 400
    assert svc.boot_restore_enabled()[0] is False        # unchanged


@pytest.mark.contract
def test_dashboard_ok_and_headers(web):
    resp = web(guard=ReadOnlyGuard).get("/")
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    csp = resp.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "script-src 'self'" in csp
    assert "connect-src 'self'" in csp   # allows the live-monitor fetch polling
    assert b"LoRaHAM Pi Control" in resp.data


_STATIC_REF = re.compile(r'(?:src|href)="(/static/[^"]*)"')
_VERSIONED = re.compile(r"/static/[\w./-]+\?v=[0-9a-f]{12}")
_IMMUTABLE = "public, max-age=31536000, immutable"


@pytest.mark.parametrize("url", ["/", "/stacks?open=kiss"])
def test_every_static_ref_on_a_page_is_versioned(web, url):
    # cache policy: a script, style or icon URL names its file's version, so the browser may keep it until it changes
    refs = _STATIC_REF.findall(web(guard=ReadOnlyGuard).get(url).get_data(as_text=True))
    assert refs and [r for r in refs if not _VERSIONED.fullmatch(r)] == [], refs


def test_a_versioned_static_url_is_cached_until_it_changes(web):
    client = web(guard=ReadOnlyGuard)
    [ref] = {r for r in _STATIC_REF.findall(client.get("/").get_data(as_text=True)) if "/style.css?" in r}
    resp = client.get(ref)
    assert resp.status_code == 200 and resp.headers["Cache-Control"] == _IMMUTABLE
    assert resp.headers["X-Content-Type-Options"] == "nosniff"                     # the other headers stay


@pytest.mark.parametrize("query", ["", "?v=000000000000"])
def test_a_static_url_without_the_current_version_revalidates(web, query):
    resp = web(guard=ReadOnlyGuard).get("/static/style.css" + query)
    assert resp.status_code == 200 and resp.headers["Cache-Control"] == "no-cache"


@pytest.mark.parametrize("url, status", [("/", 200), ("/api/system", 200), ("/stacks/nope", 404),
                                         ("/static/nope.js", 404)])
def test_pages_data_and_errors_stay_no_store(web, url, status):
    resp = web(guard=ReadOnlyGuard).get(url)
    assert resp.status_code == status and resp.headers["Cache-Control"] == "no-store"


def test_a_static_file_changed_on_disk_gets_a_new_version(web, tmp_path):
    client = web(guard=ReadOnlyGuard)
    static = tmp_path / "static"
    shutil.copytree(client.application.static_folder, static)
    client.application.static_folder = str(static)

    def style_ref():
        [ref] = {r for r in _STATIC_REF.findall(client.get("/").get_data(as_text=True)) if "/style.css?" in r}
        return ref
    before = style_ref()
    (static / "style.css").write_text((static / "style.css").read_text() + "\n/* changed */\n")
    after = style_ref()
    assert after != before                                                         # no restart needed
    assert client.get(after).headers["Cache-Control"] == _IMMUTABLE
    assert client.get(before).headers["Cache-Control"] == "no-cache"               # the old version revalidates


def test_stack_detail_ok(web):
    resp = web(guard=ReadOnlyGuard).get("/stacks?open=kiss")   # DIRECT lives in a stack body (now lazy-loaded)
    assert resp.status_code == 200
    assert b"DIRECT" in resp.data  # the corrected 433 DIRECT requirement is shown


def test_unknown_stack_404(web):
    assert web(guard=ReadOnlyGuard).get("/stacks/nope").status_code == 404


def test_non_get_405(web):
    assert web(guard=ReadOnlyGuard).post("/").status_code == 405
    assert web(guard=ReadOnlyGuard).post("/stacks/meshcom").status_code == 405


@pytest.mark.contract
@pytest.mark.safety("P0.6")
def test_stranded_get_on_action_url_redirects_home(web):
    """A browser reload of a POST-only action URL (the redirect got lost when an apply
    restarted nginx mid-response) must land on the overview, not an 'Error 405' dead end."""
    c = web(guard=ReadOnlyGuard)
    for url in ("/webserver/configure", "/webserver/verify", "/webserver/init", "/webserver/apply",
                "/stacks/meshcom/webserver"):
        resp = c.get(url)
        assert resp.status_code == 302, url
        assert resp.headers["Location"].endswith("/stacks"), url


def test_healthz(web):
    resp = web(guard=ReadOnlyGuard).get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_html_escaping(tmp_path, web):
    manifest = tmp_path / "m.toml"
    manifest.write_text(
        '[[stack]]\n'
        'id = "x"\n'
        'name = "<script>alert(1)</script>"\n'
        'summary = "s"\n'
        '[[stack.component]]\n'
        'id = "c"\n'
        'name = "c"\n'
        'kind = "service"\n'
    )
    resp = web(manifest=manifest, guard=ReadOnlyGuard).get("/stacks?open=x")      # x is not installed: named, listed
    assert resp.status_code == 200
    assert b"<script>alert(1)</script>" not in resp.data
    assert b"&lt;script&gt;" in resp.data


@pytest.mark.contract
@pytest.mark.safety("P0.6")
def test_page_load_is_read_only(web):
    # If any page handler called a mutating service method, ReadOnlyGuard would
    # raise and these requests would 500. 200 proves the load was read-only.
    client = web(guard=ReadOnlyGuard)
    assert client.get("/").status_code == 200
    assert client.get("/stacks").status_code == 200


_NET_GIT = {"ls-remote", "fetch", "clone", "pull", "push", "remote"}
_NET_CMD = {"curl", "wget", "nc", "ssh", "ping", "host", "dig", "nslookup"}


def _is_network(argv: list[str]) -> bool:
    if not argv:
        return False
    exe = argv[0].rsplit("/", 1)[-1]
    if exe in _NET_CMD:
        return True
    if exe == "git" and any(a in _NET_GIT for a in argv[1:]):
        return True
    return False


_GET_ARG_PATHS = ("/stacks/daemon", "/logs/loraham-daemon", "/api/daemon/r1", "/api/logs/loraham-daemon")


def _drive_get_surface(client):
    """Every GET rule without an argument plus the argument paths above; each answers below 500."""
    rules = sorted(r.rule for r in client.application.url_map.iter_rules()
                   if r.endpoint != "static" and "GET" in (r.methods or ()) and "<" not in r.rule)
    for path in (*rules, *_GET_ARG_PATHS):
        assert client.get(path).status_code < 500, path


@pytest.mark.contract
@pytest.mark.safety("P0.6")
def test_get_routes_make_no_network_calls(recording_system, web):
    """P0.6 — every GET route must run no network/git-remote command. A recording
    runner captures every subprocess invocation during each GET; none may be a
    network command (git ls-remote/fetch/clone/…, curl, ssh, DNS)."""
    sys_, calls = recording_system
    _drive_get_surface(web(system=sys_))
    offenders = [c for c in calls if _is_network(c)]
    assert not offenders, f"GET routes ran network commands: {offenders}"


def test_radio_dashboard_has_two_band_columns(web):
    body = web(guard=ReadOnlyGuard, installed=("kiss",)).get("/").get_data(as_text=True)
    doc = parse(body)
    assert doc.by_id("dashcards")
    assert doc.find("div", **{"data-radio-band": "433"}) and doc.find("div", **{"data-radio-band": "868"})
    assert "LoRaHAM 433 (r1, 433 MHz)" in body and "LoRaHAM 868 (r2, 868 MHz)" in body   # S2: one card per radio (W286)
    # per-band: a start-stack control and the daemon's state (no card "Radio config" link any more)
    assert 'name="op" value="start"' in body
    assert "daemon offline" in body and "Radio config" not in body


def test_config_page_route_gone_content_on_stack(web):
    # The standalone Config page (menu hub + per-stack GET) moved into the stack Settings section.
    c = web(guard=ReadOnlyGuard)
    assert c.get("/config").status_code == 404                         # config hub page gone
    assert c.get("/stacks/kiss/config").status_code == 302            # GET config page gone (POST save remains)
    body = c.get("/stacks?open=kiss").get_data(as_text=True)     # content now on the stack page (lazy body)
    assert 'id="stack-settings-kiss"' in body and ">Settings<" in body


def test_server_forced_open_marks_data_force_open(web):
    # A redirected/bookmarked URL forces the row open server-side and marks it data-force-open so the
    # JS restore can never close it. ?cfg forces the row AND its Settings.
    c = web(guard=ReadOnlyGuard)
    row = parse(c.get("/stacks?open=daemon").get_data(as_text=True)).by_id("stackrow-daemon")
    assert row.has_attr("open") and row["data-force-open"] == "1"
    cfg = parse(c.get("/stacks?cfg=daemon").get_data(as_text=True))
    panel = cfg.by_id("stack-settings-daemon")
    assert panel.has_attr("open") and panel["data-force-open"] == "1"     # ?cfg opens Settings…
    assert cfg.by_id("stackrow-daemon")["data-force-open"] == "1"         # …and forces the row


def test_inst_query_forces_and_scrolls_to_install_panel(web):
    # ?inst=<sid> opens the row AND that stack's Install panel, and marks it data-force-scroll so a
    # refused start lands ON the Install/Build buttons instead of the last saved scroll position.
    c = web(guard=ReadOnlyGuard)
    body = c.get("/stacks?inst=kiss").get_data(as_text=True)
    doc = parse(body)
    panel = doc.by_id("stack-install-kiss")
    assert panel.has_attr("open") and panel["data-force-open"] == "1"
    acts = doc.by_id("stack-install-kiss--actions")      # UI-REORG c3: Install AND its Actions open, the scroll on Actions
    assert acts.has_attr("open") and acts["data-force-open"] == "1" and acts["data-force-scroll"] == "1"
    assert doc.by_id("stackrow-kiss")["data-force-open"] == "1"          # the row is forced too
    # TARGET-SPECIFIC: no other stack's Install panel is forced or scrolled to. A non-targeted
    # (closed) stack's body is lazy-loaded, so its Install panel is absent from this response —
    # which is a fortiori not forced/scrolled.
    assert doc.by_id("stack-install-daemon") is None
    assert len(doc.find(panel.tag, **{"data-force-scroll": "1"})) == 1


def test_inst_non_matching_value_forces_nothing(web):
    # A value that is not a stack id must open/scroll nothing (cf. the ?dp=1 regression).
    body = web(guard=ReadOnlyGuard, installed=every_stack()).get("/stacks?inst=1").get_data(as_text=True)
    assert "data-force-scroll" not in body and "data-force-open" not in body


def test_install_panel_ids_unique(tmp_path, web):
    import re
    c = web(guard=ReadOnlyGuard)
    # Bodies are lazy-loaded, so no Install panel is inlined on the overview; collect the ids
    # across every stack's body partial and prove each is unique.
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    ids = []
    for s in svc.stacks():
        body = c.get(f"/stacks/{s.id}/body").get_data(as_text=True)
        ids += re.findall(r'id="(stack-install-[a-z0-9-]+)"', body)
    assert ids and len(ids) == len(set(ids))


def _anchors(body):
    import re
    return re.findall(r"<a\b[^>]*>", body)


def _log_anchors(body):
    """Anchors whose href targets a log VIEW (not the config link that shares the logslink class)."""
    return [a for a in _anchors(body)
            if 'href="/logs/' in a or "/controller/logs" in a or "/webserver/logs" in a]


def test_only_web_ui_links_open_a_new_tab(web):
    # /stacks (log links etc.) never opens a new tab — the nav chrome is the Home/Apps buttons.
    body = web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    found = _log_anchors(body)
    assert len(found) >= 2                  # LOGS-IN-TREE: the Logs entries' "page ›" (the row "logs" links went)
    for a in found:
        assert 'target="_blank"' not in a, a
    assert 'target="_blank"' not in body

    # The ONLY links that may open a new tab are the dashboard mc/mt web-UI links (they leave the console
    # for the stack's own web UI). Static invariant across every template.
    import re
    import pathlib
    from lhpc.adapters.web import app as _app
    tdir = pathlib.Path(_app.__file__).resolve().parent / "templates"
    offenders, web_ui = [], 0
    for f in sorted(tdir.glob("*.html")):
        for m in re.finditer(r'<a\b[^>]*target="_blank"[^>]*>', f.read_text()):
            # a web-UI link: a row's `iface-web`, or a Home component box's "Web UI ↗" pill (F22: the same web_href of
            # the row's web interface, in its header)
            if "iface-web" in m.group(0) or (f.name == "dashboard.html" and 'class="webpill"' in m.group(0)):
                web_ui += 1
            else:
                offenders.append(f"{f.name}: {m.group(0)[:80]}")
    assert not offenders, "non-web-UI links opening a new tab:\n" + "\n".join(offenders)
    assert web_ui >= 2                       # the exception exists (the two web-UI links)


def test_updating_page_is_static_no_script(monkeypatch, web, csrf):
    # The self-update "restarting" page brings no script of its own: the console stops itself, so
    # it can't reliably run/reload JS. It just shows a big "Return to the console" link. Driven
    # through the confirmed POST that renders it, with the trigger itself stubbed to succeed;
    # "no script of its own" = nothing beyond the shared scripts every page loads from base.
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(ControllerService, "self_update_repair_and_trigger",
                        lambda self, overwrite=False, **_k: ActionResult(True, "updater started"))
    c = web()

    def scripts(resp):
        els = parse(resp.get_data(as_text=True)).find("script")
        assert all(s["src"] for s in els)                    # external only, never inline
        return {s["src"] for s in els}

    shared = scripts(c.get("/")) & scripts(c.get("/stacks"))
    r = c.post("/self-update/apply", data={"_csrf": csrf(c), "confirmed": "yes"})
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    assert scripts(r) <= shared and not any(s.split("?")[0].endswith("updating.js") for s in shared)
    assert "Return to the console" in doc.text and doc.find("a", href="/")


def test_radiolib_dependency_has_source_and_build_actions(web):
    # RadioLib (git source + build_steps, no test) must expose Source (Install/Update) and Build in
    # its Dependencies row — the actions that actually work on a component target.
    doc = parse(web().get("/stacks?open=daemon").get_data(as_text=True))   # radiolib is a daemon dep (lazy body)
    block = doc.within(doc.by_id("comp-radiolib"))
    ops = {f["value"] for f in block.find("input", name="op")}
    assert {t["value"] for t in block.find("input", name="target")} == {"radiolib"}
    assert {"update", "build"} <= ops
    assert "test" not in ops                                     # no test (none defined)
    assert "uninstall" not in ops and "clean" not in ops


def test_radiolib_actions_use_working_dispatch_ops(tmp_path):
    # The buttons post op+target to /action -> service.run_action(op, target); prove that exact
    # dispatch plans successfully for radiolib (not an "unknown stack/component" error).
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.run_action("build", "radiolib", apply=False).ok    # buildable via build_steps
    assert svc.run_action("update", "radiolib", apply=False).ok   # source refresh/clone planned


def test_stack_rows_fold_in_detail_sections(web):
    # The former /stacks/<id> detail page is now collapsible sections under each stack row.
    body = web().get("/stacks?open=daemon").get_data(as_text=True)   # lazy body forced inline
    for s in (">Install</summary>", ">Info</summary>", ">Settings</summary>",
              ">System dependencies</summary>", ">Dependencies</summary>"):
        assert s in body, s
    # per-component actions live under Dependencies; the old detail URL redirects; the page is gone
    assert ">TX test</button>" in body or ">Build</button>" in body   # per-component actions present
    r = web(guard=ReadOnlyGuard).get("/stacks/daemon")
    assert (r.status_code, r.headers["Location"]) == (302, "/stacks?open=daemon#stackrow-daemon")
    assert web(guard=ReadOnlyGuard).get("/stacks/nope").status_code == 404
    base = repo_paths.REPO / "lhpc" / "adapters" / "web"
    assert not (base / "templates" / "stack.html").exists()


def test_no_inline_style_or_script_on_pages(web):
    # CSP is default-src 'self'; inline styles/scripts would be blocked. External
    # same-origin <script src> is CSP-compliant, but inline scripts/styles are not.
    docs = {}
    for path in ("/", "/stacks", "/stacks?open=meshcom", "/logs/meshtastic?job=rf-meshtastic.log"):
        r = web(guard=ReadOnlyGuard, installed=every_stack()).get(path)
        assert r.status_code == 200, path                    # a real page, not a redirect stub
        body = r.get_data(as_text=True)
        assert "style=" not in body.lower()
        assert "onclick=" not in body.lower()                # no inline handlers either
        doc = docs[path] = parse(body)
        assert all(s["src"] for s in doc.find("script")), path   # no inline <script> blocks
        assert not doc.find("style"), path                   # no <style> blocks
    # each page rendered its own content: dashboard cards, every stack row, the open row, the log card
    assert docs["/"].present("dashcards")
    assert all(docs["/stacks"].present("stackrow-" + s) for s in every_stack())
    assert docs["/stacks?open=meshcom"].by_id("stackrow-meshcom").has_attr("open")
    assert docs["/logs/meshtastic?job=rf-meshtastic.log"].present("log-card")


def _daemon_client(web, tmp_path, guard=False):
    reply = b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": reply})
    return web(system=fake.system, guard=ReadOnlyGuard if guard else None)


# (the /daemon/433 old-monitor-page absence check is now a case of
# test_retired_routes_remain_unavailable)


def test_daemon_api_json(tmp_path, web):
    r = _daemon_client(web, tmp_path).get("/api/daemon/r1")
    assert r.status_code == 200
    j = r.get_json()
    assert j["reachable"] and j["status"]["TXMODE"] == "MANAGED"


def test_daemon_api_channel_never_scans(tmp_path, web):
    """The dashboard polls /api/daemon/<rid> every 3 s, so it must stay passive.

    It used to call `GET CHANNEL`, whose CAD scan destroys a frame in flight — measured at 54 %
    delivery against 100 % with the poll stopped. A GET route is also contractually read-only
    (app.py: "GET = read-only"), which this now actually is."""
    seen: list[bytes] = []

    class Rec:
        def request(self, path, payload, timeout, maxb):
            seen.append(payload)
            return (b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
                    if payload == b"GET STATUS\n" else b"")
        def send(self, *a): ...

    sysobj = FakeSystem().system
    sysobj.unix = Rec()
    c = web(system=sysobj)
    assert c.get("/api/daemon/r1").status_code == 200
    assert b"GET CHANNEL\n" not in seen           # the scanning form must never be issued here
    assert b"GET CHANNEL NOSCAN\n" in seen


def test_daemon_feed_endpoint_does_not_read_the_radio(tmp_path, web):
    """The RX/TX activity window polls only the feed.

    It used to poll /api/daemon/<rid> and discard everything but `feed`, dragging a destructive
    CAD scan behind a text log every 3 s."""
    seen: list[bytes] = []

    class Rec:
        def request(self, path, payload, timeout, maxb):
            seen.append(payload)
            return b""
        def send(self, *a): ...

    sysobj = FakeSystem().system
    sysobj.unix = Rec()
    c = web(system=sysobj)
    r = c.get("/api/daemon/r1/feed")
    assert r.status_code == 200
    j = r.get_json()
    assert "feed" in j and j["band"] == "433"
    assert seen == []                             # no radio request at all: STATUS, STATS, CHANNEL
    assert c.get("/api/daemon/r9/feed").status_code == 404


def test_daemon_scan_is_post_and_requires_csrf(tmp_path, web, csrf):
    """"Scan now" changes radio state, so it is POST + CSRF — never a GET.

    It takes the radio mutex, enters CAD and can destroy an arriving frame. Encoded as a GET, a
    refresh, prefetch or retry could fire it — which is, in miniature, how a status read came to
    scan the channel in the first place."""
    seen: list[bytes] = []

    class Rec:
        def request(self, path, payload, timeout, maxb):
            seen.append(payload)
            return (b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
                    if payload == b"GET STATUS\n" else b"")
        def send(self, *a): ...

    sysobj = FakeSystem().system
    sysobj.unix = Rec()
    c = web(system=sysobj)
    r = c.get("/api/daemon/r1/scan")                  # GET must never reach it: the stray-GET
    assert r.status_code == 302 and seen == []         # redirect, and not one radio request
    assert c.post("/api/daemon/r1/scan", data={}).status_code == 400   # no CSRF -> refused
    r = c.post("/api/daemon/r1/scan", data={"_csrf": csrf(c)})
    assert r.status_code == 200
    assert c.post("/api/daemon/r9/scan", data={"_csrf": csrf(c)}).status_code == 404


def test_radio_set_requires_csrf(tmp_path, web):
    c = _daemon_client(web, tmp_path)
    r = c.post("/radio/r1/set/TXMODE", data={"shown_stack": "", "dp_TXMODE": "DIRECT"})
    assert r.status_code == 400


def test_config_path_cannot_escape_via_band_or_id(tmp_path):
    import pytest as _pytest
    from lhpc.core.config import _stack_config_path, save_stack_config
    from lhpc.core.validators import ValidationError
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    stacks = (tmp_path / "config" / "stacks").resolve()
    # A traversal radio id or stack id must be rejected, never resolve outside config/stacks/ (K6: the radio
    # id keys the store, the band is no key).
    from types import SimpleNamespace
    for sid, rid in [("daemon", "../../etc"), ("../../evil", "r1"), ("a/b", ""), ("daemon", "r1/../../x")]:
        with _pytest.raises(ValidationError):
            _stack_config_path(paths, sid, SimpleNamespace(rid=rid))
    # A legitimate write stays inside config/stacks/.
    p = save_stack_config(paths, "kiss", {"x": "1"}, "868")
    assert stacks in p.resolve().parents


@pytest.mark.contract
@pytest.mark.safety("P0.6")
def test_get_daemon_config_is_read_only(tmp_path, web):
    # ReadOnlyGuard refuses daemon_set (a marked writer); loading the daemon's Settings must never call it.
    r = _daemon_client(web, tmp_path, guard=True).get("/stacks?cfg=daemon")
    assert r.status_code == 200 and parse(r.get_data(as_text=True)).present("stack-settings-daemon")   # Settings rendered


def test_multi_band_config_stored_per_radio(web, csrf):
    # W3 (13.2): a Settings save names its radio (a band field is refused); kiss@r2's value is its own. Before K8d this
    # test posted band=868 (refused 400 since W3) and passed on kiss's 868 daemon-panel default 869.525 alone.
    c = web()
    token = csrf(c)     # kiss stays multi-band
    r = c.post("/stacks/kiss/config", data={"_csrf": token, "radio": "r2", "c_tx_freq": "869.600"})
    assert r.status_code in (302, 303)
    assert "869.600" in c.get("/stacks?radio=r2&open=kiss").get_data(as_text=True)   # kiss body lazy-loaded
    body_r1 = c.get("/stacks?radio=r1&open=kiss").get_data(as_text=True)
    assert "433.775" in body_r1 and "869.600" not in body_r1                        # kiss@r1 untouched


def test_actions_grouped_and_install_state_aware(web):
    # fresh runtime: sources missing -> not installed -> Install shown, Build hidden
    body = web().get("/stacks?open=daemon").get_data(as_text=True)   # actions live in the lazy body
    assert "grouplabel" in body and ">Install<" in body
    # Nothing installed -> stack_actions renders no Setup group (its stack-level Build/Test live there).
    assert 'grouplabel">Setup<' not in body


def _stub_binary_plan(monkeypatch):
    """Render the binary PLAN without touching the network (the plan branch fetches the
    index — see test_install_confirm_defaults_to_the_stacks_default_channel)."""
    from lhpc.core.service_base import ActionResult
    seen = {}

    def _plan(self, sid, apply=False, locked=False, **_k):
        seen["called"] = (sid, apply)
        return ActionResult(True, f"Binary install plan for {sid!r}.", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    monkeypatch.setattr(ControllerService, "binary_install", _plan)
    return seen


def _install_list(client, sid):
    """The lane list beside Install on the page of `sid`."""
    doc = parse(client.get(f"/stacks/{sid}/menu/stack-install-{sid}--actions").get_data(as_text=True))
    return doc.within(next(f for f in doc.find("form") if doc.within(f).find("input", name="op", value="install")))


def test_the_list_beside_install_offers_every_lane(monkeypatch, web):
    _stub_binary_plan(monkeypatch)
    form = _install_list(web(), "daemon")
    assert [" ".join(o.text.split()) for o in form.find("option")] == [
        "Binary (prebuilt)", "Known working", "Development", "Latest stable", "Manual (empty)"]
    assert form.field_default("source") == "binary"                 # never a build of hours that nobody asked for


def test_meshcoms_lane_legend_says_which_parts_the_lanes_move(monkeypatch, web):
    """An app's `lane_note` from the manifest ends the legend under its lane lists; an app without one shows none."""
    _stub_binary_plan(monkeypatch)

    def notes(sid):
        doc = parse(web().get(f"/stacks/{sid}/menu/stack-install-{sid}--actions").get_data(as_text=True))
        assert doc.find("select", name="source")                    # the anchor: the lane lists are on this page
        legend, = [p for p in doc.find("p") if "The list counts for the button beside it" in p.text]
        return [" ".join(n.text.split()) for n in doc.within(legend).find("span", **{"data-lane-note": sid})]

    found = notes("meshcom")
    assert len(found) == 1, found
    moved, _, kept = found[0].partition(";")
    assert "Development" in moved and "Latest stable" in moved and "Known working" not in moved and "Manual" not in moved
    assert "emulator" in moved and "bridge" in moved and "firmware" not in moved
    assert "firmware" in kept and "pin" in kept
    assert notes("daemon") == []


@pytest.mark.contract
def test_install_confirm_defaults_to_the_stacks_default_channel(monkeypatch, web, csrf):
    """A bare Install click must resolve the SAME channel the CLI would: binary wherever it is
    published. Defaulting to "dev" here started a multi-hour source compile nobody asked for
   ."""
    seen = _stub_binary_plan(monkeypatch)
    c = web()
    cf = c.post("/action", data={"_csrf": csrf(c), "op": "install",
                                 "target": "daemon"}).get_data(as_text=True)
    assert seen.get("called") == ("daemon", False)
    assert parse(cf).field_default("source") == "binary"


@pytest.mark.parametrize("on_binary,want", [(False, ""), (True, "binary")])
def test_bare_update_keeps_the_installed_channel_like_the_cli(monkeypatch, web, csrf, on_binary, want):
    """`lhpc update` without --source: a binary-installed target stays binary, any other passes "" (each source on
    its own recorded selector). A plain Update click must not plan a channel switch to the published binary."""
    from lhpc.core.service_base import ActionResult
    seen = []
    monkeypatch.setattr(ControllerService, "default_channel", lambda self, sid: "binary")
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: on_binary)

    def _spy(self, op, target, apply=False, source="pinned", **_k):
        seen.append((op, source))
        return ActionResult(False, "planned")
    monkeypatch.setattr(ControllerService, "run_action", _spy)
    c = web()
    c.post("/action", data={"_csrf": csrf(c), "op": "update", "target": "daemon"})
    assert seen and seen[0] == ("update", want)


def test_bare_update_of_a_component_uses_the_stack_channel(monkeypatch, web, csrf):
    from lhpc.core.service_base import ActionResult
    seen = []
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: sid == "daemon")

    def _spy(self, op, target, apply=False, source="pinned", **_k):
        seen.append((op, target, source))
        return ActionResult(False, "planned")
    monkeypatch.setattr(ControllerService, "run_action", _spy)
    c = web()
    c.post("/action", data={"_csrf": csrf(c), "op": "update", "target": "loraham-daemon"})
    assert seen and seen[0] == ("update", "loraham-daemon", "binary")


def test_the_update_of_a_stack_on_binary_starts_on_binary(monkeypatch, web, csrf):
    _stub_binary_plan(monkeypatch)
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: True)
    c = web()
    doc = parse(c.post("/action", data={"_csrf": csrf(c), "op": "update", "target": "daemon"}).get_data(as_text=True))
    assert doc.field_default("source") == "binary" and not doc.find("option", value="")


def test_install_starts_on_pinned_where_no_binary_is_published(monkeypatch, web):
    _stub_binary_plan(monkeypatch)
    # kiss declares no [stack.binary]: its list starts on the PINNED composition, and the branch tip stays an offered
    # choice the operator has to pick.
    doc = _install_list(web(), "kiss")
    assert doc.field_default("source") == "pinned"
    assert not doc.find("option", value="binary")
    assert doc.find("option", value="dev")


@pytest.mark.contract
def test_refused_binary_plan_offers_the_source_channel(monkeypatch, web, csrf):
    """A refused binary install must not be a dead end: the settled decision is an explicit
    "build from source instead?" — offered right here, never a silent fallback."""
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    monkeypatch.setattr(
        ControllerService, "binary_install",
        lambda self, sid, apply=False, locked=False, **_k: ActionResult(
            False, "Binary install of 'daemon' refused: could not download the index.",
            data={"binary_failed": True, "offer_source": True}))
    c = web()
    doc = parse(c.post("/action", data={"_csrf": csrf(c), "op": "install",
                                        "target": "daemon"}).get_data(as_text=True))
    assert "Build from source instead?" in doc.text
    assert doc.field_default("source") == "pinned" and doc.field_default("target") == "daemon"
    assert not doc.find("option", value="binary")   # the channel that just failed is not re-offered


def test_binary_install_apply_is_not_gated_on_build_dependencies(monkeypatch, web, csrf):
    """The Apply stage gates a SOURCE install on the build-dependency gate; a binary download
    needs no toolchain — the exact case the binary channel exists for."""
    spawned = []
    monkeypatch.setattr(ControllerService, "install_dep_gate",
                        lambda self, target, source="": {"block": [{"install": "sudo apt install -y g++"}], "warn": []})
    monkeypatch.setattr(ControllerService, "spawn_web_job",
                        lambda self, op, target, source="", **_k: (spawned.append((op, target, source)),
                                                             ("web-install-daemon.log", "admitted", ""))[1])
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": "install", "target": "daemon",
                                "source": "binary", "confirmed": "yes"})
    assert r.status_code == 302 and "/logs/" in r.headers["Location"]
    assert spawned == [("install", "daemon", "binary")]
    r = c.post("/action", data={"_csrf": csrf(c), "op": "install", "target": "daemon",
                                "source": "pinned", "confirmed": "yes"}, follow_redirects=True)
    assert "System dependencies missing" in r.get_data(as_text=True)
    assert spawned == [("install", "daemon", "binary")]                  # the source apply was gated


def test_action_requires_csrf(web):
    c = web()
    assert c.post("/action", data={"op": "start", "target": "daemon@r1"}).status_code == 400


def test_action_unknown_op_rejected(web, csrf):
    c = web()
    token = csrf(c)
    assert c.post("/action", data={"_csrf": token, "op": "evil", "target": "daemon"}).status_code == 400


@pytest.mark.contract
def test_start_uninstalled_stack_redirects_to_app_page(web, csrf):
    # Fresh runtime: kiss source absent -> starting it refuses and forwards to KISS's OWN Install
    # section (which has the Install button) with a warning — not to whatever row the page last had
    # open (the daemon's, restored from sessionStorage).
    c = web()
    token = csrf(c)
    r = c.post("/action", data={"_csrf": token, "op": "start", "target": "kiss@r1"})
    assert r.status_code == 302
    loc = r.headers["Location"]
    assert loc.endswith("#stack-install-kiss--actions")     # anchor + data-force-scroll land on Install › Actions (c3)
    assert "open=kiss" in loc and "inst=kiss" in loc   # force the row AND the Install panel


def test_install_confirm_shows_missing_system_deps(web, csrf):
    # FakeSystem fs reports the ncurses header absent -> chat install warns with apt cmd.
    c = web()
    token = csrf(c)
    cf = c.post("/action", data={"_csrf": token, "op": "install", "target": "chat"}).get_data(as_text=True)
    assert "Missing system dependencies" in cf and "libncurses-dev" in cf


@pytest.mark.needs_session  # spawns a real process; identity_complete needs sid>0 (skips under sid==0)
def test_install_runs_as_live_logged_job(web, csrf, monkeypatch, real_spawn):
    launched, admitted = [], []

    def spawn(self, argv, log_path, cwd=None, env=None):
        launched.append(argv)                       # a stand-in: the real child would install, and clone from the net
        return real_spawn(argv, log_path, cwd, env)

    def admit(self, log, attempt_id):
        admitted.append(attempt_id)
        return "admitted", ""
    monkeypatch.setattr(Lifecycle, "_real_spawn", spawn)
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", admit)
    c = web()
    token = csrf(c)
    r = c.post("/action", data={"_csrf": token, "op": "install",
                                "target": "kiss", "confirmed": "yes"})
    assert r.status_code == 302 and "/logs/" in r.headers["Location"]
    assert "job=" in r.headers["Location"]
    (argv,), (attempt_id,) = launched, admitted                             # the page waits for the run it started
    assert attempt_id and argv == [sys.executable, "-m", "lhpc", "install", "kiss", "--yes", "--source", "pinned",
                                   "--web-result", "install-kiss.log", "--attempt-id", attempt_id]


@pytest.mark.contract
def test_action_plan_then_confirm(web, csrf):
    c = web()
    token = csrf(c)
    # Stage 1: no ack -> confirm page (200, not applied)
    r1 = c.post("/action", data={"_csrf": token, "op": "stop", "target": "daemon@r1"})
    assert r1.status_code == 200 and b"Confirm: stop" in r1.data
    # Stage 2: ack -> applies, redirect
    r2 = c.post("/action", data={"_csrf": token, "op": "stop", "target": "daemon@r1", "confirmed": "yes"})
    assert r2.status_code == 302


def test_logs_view(web):
    assert web().get("/logs/loraham-daemon").status_code == 200


def test_logs_view_keeps_the_radio_for_the_live_poll(web):
    # logs.js rebuilds the API URL from the card's data attributes: a radio's page must keep
    # polling the same radio's log, not swap to another log two seconds later (W4).
    body = web().get("/logs/loraham-daemon?radio=r1").get_data(as_text=True)
    assert 'data-radio="r1"' in body and "data-band" not in body
    assert 'data-radio=""' in web().get("/logs/loraham-daemon").get_data(as_text=True)
    assert web().get("/logs/loraham-daemon?band=433").status_code == 400                # G1-W5: a band, by name
    assert web().get("/logs/bogus").status_code == 404


def test_log_api_returns_lines(web):
    j = web().get("/api/logs/loraham-daemon").get_json()
    assert "lines" in j and isinstance(j["lines"], list)


@pytest.mark.contract
@pytest.mark.safety("P0.6")
def test_system_api_is_read_only_json(web):
    # ReadOnlyGuard client: proves the GET touches no mutating service method; contract minimum
    # is a monotonic ts (raw counters are host-dependent and covered in test_sysstats.py).
    r = web(guard=ReadOnlyGuard).get("/api/system")
    assert r.status_code == 200
    j = r.get_json()
    assert isinstance(j["ts"], float)
    # Time row: always present (the clock is always readable, even when its sync state is not),
    # with a state the panel can pin. `unknown` is its own state and never folded into red.
    tm = j["time"]
    assert tm["state"] in ("green", "yellow", "red", "unknown")
    assert tm["local"] and tm["utc"] and tm["tz"]


def test_dashboard_system_box_collapsed_by_default(web):
    body = web(guard=ReadOnlyGuard).get("/").get_data(as_text=True)
    doc = parse(body)
    box = doc.by_id("sysbox")
    assert box is not None
    assert not box.has_attr("open")             # zero load while collapsed: no open attribute
    # the metrics table is labelled for assistive tech
    assert any(t["aria-label"] for t in doc.find("table", **{"class": "systab"}))


def test_dashboard_system_box_gnss_row_is_static_linked_and_after_network(web):
    # The GNSS row: the Time row's layout; "GNSS" links to the GPS Monitor's deep link; the pill
    # and the coordinates hold placeholders — the server renders NO GPS value and calls no GPS
    # probe (system.js fetches the Monitor's /api/gps only while its section is open).
    class NoGpsProbe(ReadOnlyGuard):
        def __getattr__(self, name):
            if name.startswith("gps_monitor") or name == "gps_nmea":
                raise AssertionError(f"dashboard render called {name}")
            return super().__getattr__(name)

    body = web(guard=NoGpsProbe).get("/").get_data(as_text=True)
    doc = parse(body)
    row = doc.by_id("sys-gps")
    assert row.tag == "tr"
    cells = doc.within(row)
    links = cells.find("a")
    assert [a.text for a in links] == ["GNSS"] and [th.text for th in cells.find("th")] == ["GNSS"]
    assert links[0]["href"] == "/stacks?open=gps#gps-row"   # opens Position + the Monitor
    pill = doc.by_id("sys-gps-state")
    assert pill["class"] == "pill" and pill.text == "…"      # plain until the first sample
    assert doc.by_id("sys-gps-lat").text == doc.by_id("sys-gps-lon").text == ""
    # order: Time, GNSS inside the metrics table, then Autostart (the Network row's place between
    # them is the next test's)
    table = _metrics_table(doc)
    assert doc.by_id("sys-time-row").index < row.index <= table.end < _autostart(doc).index


def test_dashboard_gnss_row_follows_the_network_row(tmp_path, web, monkeypatch):
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    # the Network row directly above the GNSS row
    monkeypatch.setattr(svc, "network_view", lambda: {
        "mode": "client",
        "active": {"name": "Suche", "address": "192.0.2.7/24"}})
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    assert doc.by_id("sys-link-val").text == "Suche (192.0.2.7/24)"
    assert doc.by_id("sys-link-row").index < doc.by_id("sys-gps").index < _autostart(doc).index


_CLIENT = {"name": "Suche...", "address": "192.168.178.106/24", "device": "wlan0"}
_UNMANAGED_CABLE = {"kind": "cable", "device": "eth0", "network": "", "address": "192.0.2.9/24"}


@pytest.mark.parametrize("view, pill, pill_class, text", [
    # wired uplink wins over Wi-Fi (and over the own AP)
    ({"mode": "client", "active": _CLIENT, "uplink": {**_UNMANAGED_CABLE, "network": "Wired"}},
     "Eth", "pill pill-ok", "Wired (192.0.2.9/24)"),
    ({"mode": "client", "active": _CLIENT},
     "Wi-Fi", "pill", "Suche... (192.168.178.106/24)"),
    ({"mode": "ap", "ap_ssid": "zero2w-ref",
      "active": {"name": "lhpc-ap", "address": "10.42.0.1/24", "device": "wlan0"}},
     "AP", "pill pill-ok", "zero2w-ref (10.42.0.1/24)"),
    ({"mode": "off", "active": {}},
     "none", "pill", "no active network"),
    # neither a cable nor Wi-Fi that NetworkManager knows: the devices themselves (net_devices.py)
    ({"mode": "off", "active": {}, "uplink": {"kind": "cable", "device": "eth0", "network": "", "address": "192.0.2.9/24"}},
     "Eth", "pill pill-ok", "eth0 (192.0.2.9/24)"),
    ({"mode": "off", "active": {}, "uplink": {"kind": "modem", "device": "wwan0", "network": "", "address": "10.64.3.7/30"}},
     "Modem", "pill pill-ok", "wwan0 (10.64.3.7/30)"),
    ({"mode": "off", "active": {}, "uplink": None,
      "devices": [{"kind": "wifi", "device": "wlan0", "network": "", "address": "192.0.2.5/24"}]},
     "Wi-Fi", "pill", "wlan0 (192.0.2.5/24)"),
    # a join that is not done yet: it can fail
    ({"mode": "client", "active": {**_CLIENT, "address": ""},
      "devices": [{"kind": "wifi", "device": "wlan0", "network": _CLIENT["name"], "address": "", "joining": True}]},
     "none", "pill", "joining Suche..."),
    # the order holds for the ones NetworkManager does not manage too
    ({"mode": "client", "active": _CLIENT, "uplink": _UNMANAGED_CABLE}, "Eth", "pill pill-ok", "eth0 (192.0.2.9/24)"),
    ({"mode": "ap", "active": _CLIENT, "uplink": _UNMANAGED_CABLE}, "Eth", "pill pill-ok", "eth0 (192.0.2.9/24)"),
    ({"mode": "off", "active": {}, "uplink": {**_UNMANAGED_CABLE, "kind": "modem", "device": "wwan0"},
      "devices": [{"kind": "wifi", "device": "wlan0", "network": "", "address": "192.0.2.5/24"}]},
     "Wi-Fi", "pill", "wlan0 (192.0.2.5/24)"),
    ({"mode": "off", "active": {}, "uplink": {**_UNMANAGED_CABLE, "kind": "bluetooth", "device": "bnep0"}},
     "Bluetooth", "pill pill-ok", "bnep0 (192.0.2.9/24)"),
])
def test_dashboard_network_row_pill_and_text(tmp_path, web, monkeypatch, view, pill, pill_class, text):
    # The Network row sits in the metrics table in the Time row's layout (label | pill | text),
    # after Time; exactly one pill. The Wi-Fi pill carries the device system.js reads the signal
    # for; Eth/AP are fixed green, none is plain.
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(svc, "network_view", lambda: view)
    body = web(service_factory=lambda: svc).get("/").get_data(as_text=True)
    doc = parse(body)
    row = doc.by_id("sys-link-row")
    assert row.tag == "tr"
    cells = doc.within(row)
    assert [th.text for th in cells.find("th")] == ["Net"]
    links = cells.find("a")                                  # the label links to the Network panel
    assert [a.text for a in links] == ["Net"]
    assert links[0]["href"] == "/stacks?open=network#controller-network"
    pills = cells.find("span", class_="pill")
    assert len(pills) == 1 and pills[0].text == pill and pills[0]["class"] == pill_class
    if pill == "Wi-Fi":
        assert pills[0]["id"] == "sys-wifi-pill" and pills[0]["data-dev"] == "wlan0"
    assert doc.by_id("sys-link-val").text == text
    assert doc.by_id("sys-time-row").index < row.index <= _metrics_table(doc).end
    assert "network: " not in body                          # the old line is gone


@pytest.mark.needs_session  # spawns a real process; identity_complete needs sid>0 (skips under sid==0)
def test_build_action_redirects_to_live_log(web, csrf):
    c = web()
    token = csrf(c)
    r = c.post("/action", data={"_csrf": token, "op": "build",
                                "target": "loraham-kiss-tnc", "confirmed": "yes"})
    assert r.status_code == 302 and "/logs/" in r.headers["Location"]
    assert "job=" in r.headers["Location"]


def test_log_api_rejects_path_traversal_job(web):
    # ?job is restricted to a bare filename.
    j = web().get("/api/logs/loraham-daemon?job=../../etc/passwd").get_json()
    assert "etc/passwd" not in (j["path"] or "")


def test_run_server_rejects_non_loopback(capsys):
    assert run_server(host="0.0.0.0", port=8770) == 1
    assert "loopback-only" in capsys.readouterr().out


def test_loopback_set_is_exactly_localhost():
    assert _LOOPBACK_HOSTS == {"127.0.0.1", "::1"}


# --- transient green start-note (meshcore-webui access hint) ---------------

def test_start_note_for_started_component(tmp_path):
    from lhpc.core.services import ControllerService, ActionResult
    from lhpc.core.outcomes import CompResult, Outcome
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    verified = ActionResult(True, "ok", results=(
        CompResult(component="meshcore-webui", action="start", outcome=Outcome.VERIFIED),))
    assert svc.start_notes(verified) == ["Open the MeshCore Web UI via the LHPC Webserver page (enable its proxy for the meshcore stack)."]
    # already-healthy also emits the note
    healthy = ActionResult(True, "ok", results=(
        CompResult(component="meshcore-webui", action="start", outcome=Outcome.ALREADY_HEALTHY),))
    assert svc.start_notes(healthy) == ["Open the MeshCore Web UI via the LHPC Webserver page (enable its proxy for the meshcore stack)."]
    # blocked / unverified / failed -> NO note
    for bad in (Outcome.BLOCKED, Outcome.UNVERIFIED, Outcome.FAILED):
        res = ActionResult(True, "ok", results=(
            CompResult(component="meshcore-webui", action="start", outcome=bad),))
        assert svc.start_notes(res) == []


def test_start_note_is_html_escaped(web):
    """A flash note containing markup is ESCAPED by the rendered page, never live HTML.

    Asserted on the response, not on the template's source: `{{ msg|e }}`, a macro, an include
    or different whitespace are all correct and must stay green, while adding `|safe` or turning
    autoescaping off turns this red.
    """
    c = web()
    with c:
        with c.session_transaction() as sess:
            sess["_flashes"] = [("warn", "<script>alert(1)</script> started")]
        body = c.get("/").get_data(as_text=True)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)" not in body


def test_clear_stale_interactive_survives_unlink_io_error(tmp_path, monkeypatch):
    # Stale-marker cleanup runs AFTER lifecycle work; a PermissionError (not just a
    # containment error) from safe_unlink must NOT escape as an unhandled exception.
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    marker_fixture.mark(svc, "chat", "433")             # a stale interactive marker exists
    def boom(self, path):
        raise PermissionError("EACCES")
    monkeypatch.setattr(Paths, "safe_unlink", boom)
    assert svc._safe_unlink(svc._interactive_marker("chat")) is False   # typed, not raised
    svc.clear_stale_interactive(keep="daemon")      # must NOT raise
    svc.dismiss_interactive("chat")                 # must NOT raise


def _overview_433(tmp_path):
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from seams import seed_installed
    sysm = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"},
                      paths=seed_installed(tmp_path, "chat")).system
    svc = ControllerService(system=sysm, paths=Paths(runtime_root=tmp_path))
    return svc


def test_interactive_command_block_survives_an_empty_band_marker(tmp_path):
    # REGRESSION (adf433e "gui polish"): the dashboard gated an interactive app's command block
    # on `mark_band in usable_bands`. A stack that is NOT band-switchable (chat) marks an EMPTY
    # band — the start path passes cfg_band, which is "" there — and "" is never in usable_bands,
    # so chat silently fell back into the plain start dropdown with no copy-paste block.
    # Every pre-existing test wrote an explicit "433", which is why none of them caught it.
    svc = _overview_433(tmp_path)
    marker_fixture.mark(svc, "chat", "433", stored="")   # exactly what the start path writes
    row = next(r for r in svc.radio_overview() if r["band"] == "433")
    assert "chat" in [s["id"] for s in row["interactive"]], \
        "an interactive app with a marker must render its command block, not vanish"
    assert "chat" not in [s["id"] for s in row["startable"]], \
        "it must not ALSO sit in the start dropdown"


def test_interactive_without_a_marker_stays_in_the_dropdown(tmp_path):
    # The OTHER half of the same gate: interactive_shown() is {} for "no marker" and {"": ""} for
    # "marked but band-less"; treating both alike would give every never-started interactive stack
    # a permanent command card and drop it from the dropdown.
    svc = _overview_433(tmp_path)                    # no mark_shown call at all
    row = next(r for r in svc.radio_overview() if r["band"] == "433")
    assert "chat" in [s["id"] for s in row["startable"]], \
        "a never-started interactive stack belongs in the dropdown"
    assert "chat" not in [s["id"] for s in row["interactive"]], \
        "it must NOT render a command block before the operator ever ran it"


# --- A5: band-aware observed conflicts in the web UI ----------------------------------------

def _conflict_app(web, tmp_path, cmdlines, socks, mesh_band):
    def factory():
        svc = ControllerService(system=FakeSystem(cmdlines_data=cmdlines, unix_replies=socks).system,
                                paths=Paths(runtime_root=tmp_path))
        launch_band_fixture.set_launch_band(svc, "meshtastic", mesh_band)
        return svc
    return web(service_factory=factory)


_RDY_A5 = b"STATUS RADIO=READY TXMODE=MANAGED\n"


def _stack_snapshot(svc, stack_id, states):
    from lhpc.core.model import ComponentStatus, RunState
    from lhpc.core.status import Snapshot, StackStatus
    st = next(s for s in svc.stacks() if s.id == stack_id)
    snap = Snapshot(runtime_root_exists=True)
    ss = StackStatus(stack=st)
    for comp in st.components:
        ss.components[comp.id] = ComponentStatus(component_id=comp.id,
                                                 run_state=states.get(comp.id, RunState.STOPPED))
    snap.stacks.append(ss)
    return snap


def test_the_stacks_page_shows_no_summary_tiles(tmp_path, web, monkeypatch):
    # The maintainer's word for 0.14.0: "remove the four tiles" (Stacks, Running, Degraded / failed,
    # Active conflicts) at the top of the Stacks page. The stack's own state badge in its row stays:
    # it is this absence check's anchor (rule E5). The stack state itself: tests/core/test_status_rules.py.
    from lhpc.core.model import RunState
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    up = RunState.RUNNING
    snap = _stack_snapshot(svc, "meshcore",
                           {"meshcore-gps": up, "meshcore-webui": up, "meshcore-node": RunState.STOPPED})
    monkeypatch.setattr(ControllerService, "build_snapshot", lambda self, *a, **k: snap)
    resp = web().get("/stacks")
    assert resp.status_code == 200
    doc = parse(resp.get_data(as_text=True))
    assert "stopped" in [b.text for b in doc.within(doc.by_id("stackrow-meshcore")).find("span", class_="badge")]
    # a tile was a box holding exactly two boxes: its count, then its label
    tiles = [inner[1].text for box in doc.find("div")
             if len(inner := doc.within(box).find("div")[1:]) == 2 and inner[0].text.isdigit()]
    assert tiles == []
    labels = {"Stacks", "Running", "Degraded / failed", "Active conflicts"}
    assert [d.text for d in doc.find("div") if d.text in labels] == []


def test_stacks_pages_suppress_false_daemon433_vs_meshtastic868(tmp_path, web):
    # daemon serving ONLY 433 + meshtastic on 868 must NOT show a conflict.
    c = _conflict_app(web, tmp_path, {100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["meshtasticd"]},
                      {"/fake/state/loraham/loraconf-r1.sock": _RDY_A5}, "868")
    body = c.get("/stacks").get_data(as_text=True)
    # The declared-resource keys now always render in each stack's Info panel, so a conflict is
    # proven by the conflict markup, not the bare key: no false conflict here.
    doc = parse(body)
    assert "OBSERVED" not in body and not doc.find("li", class_="conflict") and not doc.find("p", class_="conflict")


def test_stacks_pages_show_true_daemon_both_vs_meshtastic868(tmp_path, web):
    # daemon serving BOTH + meshtastic on 868 IS a real conflict on 868 -> shown.
    c = _conflict_app(web, tmp_path, {100: ["loraham_daemon", "--radio", "both"], 200: ["meshtasticd"]},
                      {"/fake/state/loraham/loraconf-r1.sock": _RDY_A5, "/fake/state/loraham/loraconf-r2.sock": _RDY_A5}, "868")
    # The OBSERVED conflict row lives in the stack's (deferred) Info panel — fetch it inline via ?open.
    body = c.get("/stacks?open=daemon").get_data(as_text=True)
    # A real 868 conflict is shown as an OBSERVED conflict row naming the 868 radio resource.
    assert "OBSERVED" in body and parse(body).find("li", class_="conflict") and "loraham.radio.r2" in body   # 868's radio


# --- Start-confirm "Stack parameters" panel + CALL/node enforcement + Save -------------------

def _install_chat(web, tmp_path):
    # chat builds from the LoRaHAM_Daemon source; create its built binary so the start-confirm renders.
    from lhpc.core.services import ControllerService as _CS
    svc = _CS(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    srcdir = svc._lifecycle().source_dir(svc.stack("chat").main_component)
    srcdir.mkdir(parents=True, exist_ok=True)
    (srcdir / "loraham_chat").write_text("#!/bin/sh\n")
    return web()


# --- component identity end to end through the web (stack-target collisions) -----------------

def _collide_app(web, tmp_path):
    m = tmp_path / "col.toml"
    m.write_text((repo_paths.DATA
                  / "scope2_manifest.toml").read_text())
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "files").mkdir(parents=True, exist_ok=True)
    return m, web(manifest=m)


# --- permanent Config page: component-aware (collision fixture) ------------------------------

def test_config_page_distinct_collision_fields_and_values(tmp_path, web):
    m, c = _collide_app(web, tmp_path)
    svc = ControllerService(manifest_path=m, system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    assert svc.save_config_bundle("ostack2", values={"tgt.rp": "RP-T", "dep.rp": "RP-D",
                                                     "file_tgt.fp": "FP-T", "file_dep.fp": "FP-D"}).ok
    body = c.get("/stacks?open=ostack2").get_data(as_text=True)   # Settings fields live in the lazy body
    assert 'name="c_tgt__rp"' in body and 'name="c_dep__rp"' in body        # distinct run fields
    assert 'name="f_tgt__fp"' in body and 'name="f_dep__fp"' in body        # distinct file fields
    assert 'name="c_rp"' not in body and 'name="f_fp"' not in body          # no shared bare field
    assert 'name="c_uniq"' in body                                          # unique stays bare
    assert 'value="RP-T"' in body and 'value="RP-D"' in body                # each component's own value
    assert 'value="FP-T"' in body and 'value="FP-D"' in body


def test_config_page_post_persists_scoped_and_reloads(tmp_path, web, csrf):
    from lhpc.core import config as cfgmod
    m, c = _collide_app(web, tmp_path)
    tok = csrf(c, "/stacks?open=ostack2")   # csrf field lives in the (lazy) stack body
    assert 'name="radio" value="r1"' in c.get("/stacks?open=ostack2").get_data(as_text=True)   # G2 2: per radio
    r = c.post("/stacks/ostack2/config",                 # the rendered form's radio
               data={"_csrf": tok, "radio": "r1", "c_tgt__rp": "RP-T", "c_dep__rp": "RP-D",
                     "c_uniq": "U-FLAT", "f_tgt__fp": "FP-T", "f_dep__fp": "FP-D"})
    assert r.status_code in (200, 302)
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from stores_fixture import inst_of                  # K6: the band caller's save is its instance's own file
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path), manifest_path=m)
    cfg = cfgmod.load_stack_config(Paths(runtime_root=tmp_path), "ostack2", inst=inst_of(svc, "ostack2"))
    assert cfg["__r__tgt__rp"] == "RP-T" and cfg["__r__dep__rp"] == "RP-D"    # scoped run keys
    assert cfg["__f__tgt__fp"] == "FP-T" and cfg["__f__dep__fp"] == "FP-D"    # scoped file keys
    assert cfg["uniq"] == "U-FLAT" and "__r__tgt__uniq" not in cfg            # unique stays flat
    body = c.get("/stacks?open=ostack2").get_data(as_text=True)   # reloads correctly (lazy body)
    assert 'value="RP-T"' in body and 'value="RP-D"' in body


def test_config_saved_values_launch_per_component(tmp_path, monkeypatch, web, csrf):
    from lhpc.core.lifecycle import Lifecycle, StartLaunch
    m, c = _collide_app(web, tmp_path)
    tok = csrf(c, "/stacks?open=ostack2")   # csrf field lives in the (lazy) stack body
    c.post("/stacks/ostack2/config",                     # the rendered form's radio (G2 2)
           data={"_csrf": tok, "radio": "r1", "c_tgt__rp": "RP-T", "c_dep__rp": "RP-D",
                 "c_uniq": "U", "f_tgt__fp": "FP-T", "f_dep__fp": "FP-D"})
    seen = {}
    def stub(self, stack, comp, cfg, band="", **_scope):
        seen[comp.id] = dict(cfg)
        return StartLaunch(True, "log", "")
    monkeypatch.setattr(Lifecycle, "start", stub)
    assert ControllerService(manifest_path=m, system=FakeSystem().system,
                      paths=Paths(runtime_root=tmp_path)).start("ostack2", apply=True).ok
    assert seen["tgt"]["rp"] == "RP-T" and seen["dep"]["rp"] == "RP-D"        # own saved run value
    files = tmp_path / "config" / "files"
    assert "FP=FP-T" in (files / "tgt.conf").read_text()                     # own generated file config
    assert "FP=FP-D" in (files / "dep.conf").read_text()
    assert not (files / "sib.conf").exists()


@pytest.mark.contract
@pytest.mark.safety("P0.6")
def test_daemon_socket_stream_endpoint_read_only_and_bounded(tmp_path, web):
    c = _daemon_client(web, tmp_path)                       # 433 CONF socket reachable
    r = c.get("/api/daemon/r1/socket")
    assert r.status_code == 200
    j = r.get_json()
    assert j["band"] == "433" and j["reachable"] is True
    assert j["line"].startswith("STATUS")              # one raw, sanitised status line  # rule-10: a raw daemon line is judged by its verb
    # 868 has no reply -> fail-closed, not reachable
    assert c.get("/api/daemon/r2/socket").get_json() == {"rid": "r2", "band": "868", "line": "", "reachable": False}
    assert c.get("/api/daemon/r9/socket").status_code == 404        # radio validated -> no arbitrary path
    assert c.post("/api/daemon/r1/socket").status_code == 405       # read-only (GET only)


def test_daemon_socket_line_sanitises_and_bounds(tmp_path):
    from lhpc.core.services import ControllerService
    # ANSI colour + a control char (0x07) + a non-ASCII byte + a second line -> stripped to one
    # printable-ASCII first line (a hostile/garbled socket can never emit control chars or extra data).
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock":
                                    b"\x1b[31mSTATUS RSSI=-95\x07\xff CAD=1\nEVIL\n"})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    assert svc.daemon_socket_line("433") == "STATUS RSSI=-95 CAD=1"
    assert svc.daemon_socket_line("868") == ""          # unreachable -> fail-closed
    assert svc.daemon_socket_line("evil") == ""         # invalid band -> never builds a socket path


# --- Restored shared Settings partial (_stack_settings.html): render, placement, regression ---

def test_settings_apps_ids_unique(tmp_path, web):                                 # (3)
    import re
    c = web(guard=ReadOnlyGuard)
    # Bodies are lazy-loaded; collect each stack's Settings id from its body partial.
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    ids, apps = [], ""
    for s in svc.stacks():
        body = c.get(f"/stacks/{s.id}/body").get_data(as_text=True)
        apps += body
        ids += re.findall(r'id="(stack-settings-[a-z0-9-]+)"', body)
    assert len(ids) >= 2 and len(ids) == len(set(ids))        # one unique id per stack
    assert 'id="stack-settings"' not in apps                  # never the bare detail id here


def test_settings_cfg_query_opens(web):                                 # (4)
    c = web(guard=ReadOnlyGuard)
    assert parse(c.get("/stacks?cfg=kiss").get_data(as_text=True)) \
        .by_id("stack-settings-kiss").has_attr("open")                 # ?cfg=<id> forces it open
    # By default the row is closed, so its body (and this Settings panel) is lazy-loaded, i.e. absent —
    # never auto-open.
    assert parse(c.get("/stacks").get_data(as_text=True)) \
        .by_id("stack-settings-kiss") is None


def test_settings_embedded_post_persists(tmp_path, web, csrf):                          # (5)
    from lhpc.core.config import load_stack_config
    c = web()
    tok = csrf(c)
    r = c.post("/stacks/chat/config", data={"_csrf": tok, "radio": "r1", "f_call": "XX0XXA-7"})
    assert r.status_code in (200, 302)
    from lhpc.core.commands import Instance              # K6: chat@r1's own file (the default list's 433 radio)
    assert load_stack_config(Paths(runtime_root=tmp_path), "chat", inst=Instance("r1")).get("file_call") == "XX0XXA-7"
    # embedded form persists (unique config-file param -> flat `file_<name>` key)


@pytest.mark.parametrize("client_kind,path,status", [
    pytest.param("app", "/config", 404, id="config-hub-page-removed"),
    pytest.param("app", "/stacks/kiss/config", 302, id="per-stack-config-GET-removed-post-save-remains"),
    pytest.param("daemon", "/daemon/433", 404, id="old-per-band-daemon-monitor-page-removed"),
    pytest.param("app", "/self-update", 404, id="standalone-self-update-page-removed"),
])
def test_retired_routes_remain_unavailable(tmp_path, client_kind, path, status, web):
    # Negative contract: every formerly-served page/route stays retired (must not silently return).
    # The WHY of each retirement is carried in its param id.
    c = _daemon_client(web, tmp_path) if client_kind == "daemon" else web(guard=ReadOnlyGuard)
    assert c.get(path).status_code == status


def test_settings_partial_loads_and_renders(tmp_path):                       # (7)
    # Regression guard: the shared partial must exist and render standalone with the data both
    # include sites pass — a missing file raises TemplateNotFound here.
    from lhpc.adapters.web.app import create_app
    from lhpc.core.services import ControllerService
    def factory():
        return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    app = create_app(service_factory=factory)
    svc = factory()
    with app.test_request_context("/stacks/chat?cfg=1"):
        tmpl = app.jinja_env.get_template("_stack_settings.html")   # TemplateNotFound if absent
        html = tmpl.render(stack=svc.stack("chat"), view=svc.config_view("chat"),
                           config_groups=svc.config_param_groups("chat"),
                           settings_id="stack-settings")
    assert '<summary>Settings</summary>' in html and 'id="stack-settings"' in html
    assert 'name="f_call"' in html                            # component-aware field rendered


# --- Settings reset button: exact "Reset to defaults" text for every stack/band --------------

def test_reset_post_names_the_radio_and_redirects_to_settings(web, csrf):         # (3)
    c = web()
    tok = csrf(c)             # W3: the selected radio's reset
    r = c.post("/stacks/kiss/config/reset", data={"_csrf": tok, "radio": "r2"})
    assert r.status_code in (302, 303)
    loc = r.headers["Location"]
    assert "radio=r2" in loc and "cfg=kiss" in loc and "band=" not in loc
    assert loc.endswith("#stack-settings-kiss")              # back to the opened Settings section
    # CSRF still enforced on the reset route
    assert c.post("/stacks/kiss/config/reset", data={"radio": "r2"}).status_code == 400


# --- Self-Update: footer indicator, page, apply flow, Apps entry -----------------------------

def _write_selfcache(tmp_path, local, upstream):
    from lhpc.core import selfupdate
    from lhpc.core.paths import Paths
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    selfupdate.write_cache(Paths(runtime_root=tmp_path),
                           {"schema_version": 1, "local": local, "upstream": upstream,
                            "checked_at": 1})


@pytest.mark.parametrize("upstream, wants_link", [
    ({}, False),                                                         # never checked
    ({"ok": True, "upstream_version": __import__("lhpc.version", fromlist=["__version__"]).__version__,
      "upstream_head": "a" * 40, "upstream_head_short": "aaaaaaaaa"}, False),   # up to date
    ({"ok": True, "upstream_version": __import__("lhpc.version", fromlist=["__version__"]).__version__,
      "upstream_head": "b" * 40, "upstream_head_short": "bbbbbbbbb"}, True),     # commit ahead
    ({"ok": True, "upstream_version": "99.0.0",
      "upstream_head": "b" * 40, "upstream_head_short": "bbbbbbbbb"}, True),     # version ahead
])
def test_footer_offers_an_update_link_iff_an_update_is_available(tmp_path, upstream, wants_link, web):
    # The actionable behaviour is the LINK, not the CSS colour: a footer update link appears exactly
    # when the cached self-update check reports the controller is behind upstream.
    _write_selfcache(tmp_path, {"head": "a" * 40, "head_short": "aaaaaaaaa"}, upstream)
    body = web(guard=ReadOnlyGuard).get("/").get_data(as_text=True)
    assert ("update-link" in body) is wants_link


def test_apps_leads_with_controller_row_and_embedded_update_ui(tmp_path, web):
    # The controller is the FIRST /stacks entry (cached), with the Update UI embedded as its
    # collapsible section — replacing the old hardcoded always-"running" self-stack row.
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})   # cached-only availability
    b = web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    assert 'id="self-stack"' not in b
    assert 'id="controller-row"' in b
    assert "/self-update/check" in b and "Check for updates" in b   # embedded update form
    assert "Self-Update" not in b                                   # renamed to just "Update"


# (the /self-update standalone-page absence check is now a case of
# test_retired_routes_remain_unavailable — the Update UI lives only on /stacks)


@pytest.mark.contract
def test_self_update_check_post_csrf(monkeypatch, web, csrf):
    from lhpc.core.services import ControllerService, ActionResult
    monkeypatch.setattr(ControllerService, "self_update_check", lambda self: ActionResult(True, "Up to date."))
    c = web()
    tok = csrf(c, "/stacks")
    assert c.post("/self-update/check", data={"_csrf": tok}).status_code in (302, 303)
    assert c.post("/self-update/check").status_code == 400          # CSRF enforced


def _confirm_body(web, csrf, tmp_path, monkeypatch, *, dirty=False, diverged=False,
                  changes=(), ahead=0, behind=0):
    from lhpc.core.services import ControllerService
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: dirty)
    monkeypatch.setattr(ControllerService, "self_update_ff_blocked", lambda self: diverged)
    monkeypatch.setattr(ControllerService, "self_update_local_changes",
                        lambda self, limit=20: tuple(changes))
    monkeypatch.setattr(ControllerService, "self_update_divergence", lambda self: (ahead, behind))
    monkeypatch.setattr(ControllerService, "self_update_branch", lambda self: "main")
    c = web()
    return c.post("/self-update/apply", data={"_csrf": csrf(c)}).get_data(as_text=True)


def test_dirty_confirm_names_the_paths_an_overwrite_would_discard(tmp_path, monkeypatch, web, csrf):
    # Consent to a discard the operator cannot see is not consent. A bare "local changes are
    # present" left them unable to tell an accidental artifact from real work.
    body = _confirm_body(web, csrf, tmp_path, monkeypatch, dirty=True,
                         changes=(" M lhpc/core/services.py", "?? scratch.txt", "… and 3 more"))
    assert "Local changes are present" in body
    assert "These paths would be discarded" in body
    assert "lhpc/core/services.py" in body and "scratch.txt" in body
    assert "… and 3 more" in body                    # truncation disclosed, not silent
    assert 'name="overwrite"' in body


def test_diverged_confirm_names_the_commit_count_and_upstream_ref(tmp_path, monkeypatch, web, csrf):
    body = _confirm_body(web, csrf, tmp_path, monkeypatch, diverged=True, ahead=3, behind=7)
    assert "has diverged from upstream" in body
    assert "3 commits" in body and "origin/main" in body
    assert "7 ahead of it" in body


@pytest.mark.parametrize("gui_missing, expected", [(2, True), (0, False)])
def test_the_dependency_note_calls_missing_gui_parts_expected_on_a_headless_box(
        monkeypatch, web, gui_missing, expected):
    # Missing GUI-only parts are the normal state of a Lite image: the note says so. With only
    # optional (non-GUI) parts missing it does not.
    from lhpc.core.services import ControllerService
    summary = {"mandatory_missing": 0, "restart_pending": 0, "optional_missing": 1,
               "gui_missing": gui_missing}
    monkeypatch.setattr(ControllerService, "dependency_overview", lambda self: summary)
    monkeypatch.setattr(ControllerService, "dep_note_dismissed", lambda self, s: False)
    body = web().get("/stacks").get_data(as_text=True)
    assert "depnote-ok" in body
    assert ("headless box" in body) is expected


def test_an_up_to_date_console_offers_no_update_confirm(tmp_path, monkeypatch, web, csrf):
    # The panel says "Up to date." (upstream checked, the same head): the update POST returns to
    # the panel saying so, instead of a confirm that would stop the console for nothing.
    from lhpc.core.services import ControllerService
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"},
                     {"ok": True, "upstream_version": "0.12.2", "upstream_head": "a" * 40,
                      "upstream_head_short": "aaaaaaaaa"})
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    monkeypatch.setattr(ControllerService, "self_update_ff_blocked", lambda self: False)
    c = web()
    r = c.post("/self-update/apply", data={"_csrf": csrf(c)})
    assert r.status_code == 302 and r.headers["Location"].endswith("#controller-update")
    body = c.get("/stacks").get_data(as_text=True)
    assert "Already up to date" in body and "Update &amp; restart now" not in body


def test_clean_tree_confirm_shows_neither_banner_nor_checkbox(tmp_path, monkeypatch, web, csrf):
    body = _confirm_body(web, csrf, tmp_path, monkeypatch)      # clean + fast-forwardable (the normal case)
    assert 'name="confirmed"' in body                           # anchor: this is the confirm page
    assert 'name="overwrite"' not in body
    assert "Local changes are present" not in body
    assert "These paths would be discarded" not in body


@pytest.mark.contract
def test_self_update_one_click_confirm_then_trigger(tmp_path, monkeypatch, web, csrf):
    """Stage 1 warns about the automatic stop/update/restart (fresh CLEAN tree -> no discard
    checkbox); stage 2 starts the NORMAL updater unit and renders the STATIC updating page."""
    from lhpc.core.services import ControllerService, ActionResult
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})     # available checkout (cached)
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    triggered = {}
    def fake_trigger(self, *, overwrite=False, **_k):
        triggered["overwrite"] = overwrite
        return ActionResult(True, "Updater started.", data={"triggered": True})
    monkeypatch.setattr(ControllerService, "self_update_repair_and_trigger", fake_trigger)
    c = web()
    tok = csrf(c, "/stacks")
    r1 = c.post("/self-update/apply", data={"_csrf": tok}).get_data(as_text=True)
    assert "stop the web console" in r1 and "automatically" in r1
    # the confirm must NOT promise auto-reconnect — the next page is static (no JS).
    assert "reconnects by itself" not in r1 and "Return to the console" in r1
    assert "Update &amp; restart now" in r1
    assert "reset to upstream" not in r1                        # clean, ff-able tree -> no consent box
    d1 = parse(r1)                                              # F1: the confirm opens Install AND its Update
    assert d1.by_id("controller-install").has_attr("open") and d1.by_id("controller-update").has_attr("open")
    r2 = c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"}).get_data(as_text=True)
    assert "Return to the console" in r2 and "updating.js" not in r2   # static updating page, no reload JS
    assert triggered["overwrite"] is False
    assert c.post("/self-update/apply", data={"confirmed": "yes"}).status_code == 400   # CSRF


def test_stacks_first_load_all_main_headers_collapsed(tmp_path, web):
    # An available update signals via the pill — it must NOT auto-expand the controller row.
    import re
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"},
                     {"ok": True, "upstream_head": "b" * 40, "upstream_head_short": "bbbbbbbbb",
                      "upstream_version": "9.9.9"})
    body = web(installed=every_stack()).get("/stacks").get_data(as_text=True)
    doc = parse(body)
    # still signalled — now as the col-update link (same column as the stack rows)
    assert doc.find("a", **{"class": "update-link"}) and ">Update</a>" in body
    assert not doc.by_id("controller-row").has_attr("open")             # controller row collapsed
    assert not doc.by_id("controller-install").has_attr("open")         # nested Install collapsed (F1)
    assert not doc.by_id("controller-update").has_attr("open")          # nested Update collapsed
    assert not re.search(r'id="stackrow-[a-z0-9-]+"[^>]*\sopen', body)  # every stack row collapsed


def test_stacks_default_closed_install_and_webserver_not_auto_open(web):
    # "install and webserver section shall not auto-open anymore": a plain GET force-opens nothing.
    import re
    c = web(guard=ReadOnlyGuard, installed=every_stack())
    body = c.get("/stacks").get_data(as_text=True)
    assert "data-force-open" not in body and "data-force-scroll" not in body
    # A lazily-fetched body renders its Install panel collapsed (id immediately followed by '>', no ' open').
    bod = c.get("/stacks/daemon/body").get_data(as_text=True)
    assert re.search(r'id="stack-install-daemon"', bod)                       # it renders…
    assert not re.search(r'id="stack-install-daemon"[^>]*\sopen', bod)        # …but closed
    assert 'id="webserver-row">' in body and 'id="webserver-row" open' not in body


def test_footer_update_link_targets_the_controller_update_panel(tmp_path, web):
    # The link must open+scroll the Update panel section, not the row (which the JS treats as generic).
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"},
                     {"ok": True, "upstream_head": "b" * 40, "upstream_head_short": "bbbbbbbbb",
                      "upstream_version": "9.9.9"})
    doc = parse(web().get("/").get_data(as_text=True))
    links = doc.find("a", class_="update-link")
    assert links and any(a["href"].endswith("#controller-update") for a in links)
    assert not doc.find("a", href="/stacks#controller-row")


def test_foreground_console_shows_managed_service_banner(tmp_path, monkeypatch, web):
    # The unit FILES can verify ok while the console runs in a foreground shell — say why one-click
    # update / boot autostart are unavailable, without implying they are impossible forever.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    body = web().get("/stacks").get_data(as_text=True)
    assert "running in the foreground" in body
    assert "lhpc self-update --repair-integration" in body
    assert "boot autostart" in body


def test_last_apply_success_suppressed_failure_shown(tmp_path, web):
    # The "Last update run: Update applied…" SUCCESS line is redundant with the version/green and is
    # removed; a FAILURE line is still shown (not redundant).
    from lhpc.core import selfupdate
    from lhpc.core.paths import Paths
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)

    def _cache(ok):
        selfupdate.write_cache(Paths(runtime_root=tmp_path), {
            "schema_version": 1,
            "local": {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa", "branch": "main"},
            "upstream": {}, "checked_at": 1,
            "last_apply": {"ok": ok, "finished_at": 2,
                           "summary": "Update applied — restart the web console to load it." if ok
                           else "Update could not be applied — the local branch has diverged."}})
    _cache(True)
    assert "Last update run" not in web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    _cache(False)
    assert "Last update run" in web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)


_RDY = b"STATUS RADIO=READY TXMODE=MANAGED\n"
_DAEMON_UP = {100: ["loraham_daemon", "--radio", "433", "--id", "r1"]}


@pytest.mark.parametrize("state,cmdlines,socks", [
    ("ready", {}, {"/fake/state/loraham/loraconf-r1.sock": _RDY}),
    ("occupied", {}, {"/fake/state/loraham/loraconf-r1.sock": b"STATUS RADIO=FAILED TXMODE=MANAGED\n"}),
    ("offline-installed", _DAEMON_UP, {}),
], ids=["ready", "occupied", "offline-installed"])
def test_the_radio_card_has_no_link_block_of_its_own(tmp_path, web, state, cmdlines, socks):
    """In every state the daemon is installed in, the card has no "Radio config" / "Daemon log" / RF-log
    block of its own (the daemon row carries config / logs and the RF links, test_dash_daemon_row_rflinks.py). No
    card-level daemon Stop / Restart / Start form; these fixtures have no launch record, so "Running on" lists no
    daemon either (it stops from Apps). Daemon stopped: the start list is led by "daemon 433"."""
    c = web(system=FakeSystem(cmdlines_data=cmdlines, unix_replies=socks).system)
    doc = parse(c.get("/").get_data(as_text=True))
    col = doc.within(doc.find("div", **{"data-radio-band": "433"})[0])
    acts = [f for f in col.find("form", class_="act") if col.within(f).field_default("target") == "daemon@r1"]
    assert not acts, "no card-level daemon Stop / Restart / Start form"
    assert not col.find("p", class_="links") and not col.find("span", class_="rfline")
    assert not [a for a in col.find("a") if a.text.strip() in ("Radio config", "Daemon log")]
    assert not [h for h in col.find("h3") if h.text.strip() == "Radio config"]
    assert not [a for a in col.find("a") if (a["href"] or "").startswith("/logs/loraham-daemon")]
    if state == "offline-installed":
        start = col.find("form", class_="startform")
        first = col.within(start[0]).find("option")[0]
        assert (first["value"], first.text.strip()) == ("daemon@r1", "daemon 433")


def test_the_radio_card_has_no_log_links_without_a_daemon(web):
    doc = parse(web().get("/").get_data(as_text=True))
    col = doc.within(doc.find("div", **{"data-radio-band": "433"})[0])
    assert not col.find("a", href="/logs/loraham-daemon?band=433")
    assert not [a for a in col.find("a") if "/logs/" in (a["href"] or "")]


def test_dash_radio_config_link_opens_daemon_settings(tmp_path, web, daemon_record):
    # With a configured setup, an answering CONF socket and a recorded daemon@r1 the daemon row emits its "config"
    # link (the card's "Radio config" is gone, L12: same page), asserted where the operator sees it.
    from lhpc.core import config as _cfg
    svc = ControllerService(
        system=FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock":
                                        b"STATUS RADIO=READY TXMODE=DIRECT\n"}).system,
        paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham")
    daemon_record("r1", "433")
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    card = doc.within(doc.by_id("radio-r1"))
    link = card.find("a", **{"aria-label": "loraham-daemon config"})                             # DEC-W384bu: its radio
    assert [a["href"] for a in link] == ["/stacks?cfg=daemon&radio=r1#stack-settings-daemon"] and link[0].text == "config"
    assert not [a for a in doc.find("a") if a.text == "Radio config"]


def test_controller_logs_page_and_header_link(tmp_path, web):
    # The controller row header carries a 'logs' link to a controller-logs page that tails the
    # on-disk log FILE (StandardOutput=append:), showing its path like the webserver-logs page.
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    c = web()
    body = c.get("/stacks").get_data(as_text=True)
    assert "/controller/logs" in body                              # header 'logs' link
    r = c.get("/controller/logs")
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "lhpc-web.service" in page                              # unit label pill
    assert "logs/lhpc-web.log" in page                            # on-disk file path shown
    assert c.get("/controller/logs?src=selfupdate").status_code == 200


@pytest.mark.parametrize(("method", "form"), [pytest.param("GET", True, id="GET"),
                                             pytest.param("HEAD", True, id="HEAD"),
                                             pytest.param("GET", False, id="GET-no-form")])
def test_self_update_apply_get_redirects_not_405(tmp_path, monkeypatch, web, csrf, method, form):
    # Both apply stages render INLINE at /self-update/apply, so the browser tab stays there; a
    # reload/Back/post-outage GET must redirect to the controller Update panel, NEVER 405. Only a
    # POST applies: on a managed update box, a plain GET, or a GET or its automatic HEAD with a valid
    # token and a confirmed form, defers no update request.
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    c = web()
    r = c.open("/self-update/apply", method=method, data={"_csrf": csrf(c), "confirmed": "yes"} if form else None)
    assert (r.status_code, r.headers.get("Location")) == (302, "/stacks#controller-update")
    r.close()                                                        # the WSGI close, as waitress does
    assert deferred == [] and not req.exists()


@pytest.mark.contract
def test_self_update_dirty_confirm_consent_selects_overwrite_unit(tmp_path, monkeypatch, web, csrf):
    """A FRESH dirty check drives the confirm warning; ticking the discard consent selects the
    fixed overwrite unit; without the tick the normal unit runs (dirty apply then refuses)."""
    from lhpc.core.services import ControllerService, ActionResult
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: True)
    seen = {}
    monkeypatch.setattr(ControllerService, "self_update_repair_and_trigger",
                        lambda self, *, overwrite=False, **_k: (seen.__setitem__("ow", overwrite),
                                                          ActionResult(True, "started",
                                                                       data={"triggered": True}))[1])
    c = web()
    tok = csrf(c, "/stacks")
    r1 = c.post("/self-update/apply", data={"_csrf": tok}).get_data(as_text=True)
    assert "Local changes are present" in r1 and "reset to upstream" in r1
    c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes", "overwrite": "yes"})
    assert seen["ow"] is True
    c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"})
    assert seen["ow"] is False


def test_self_update_stale_overwrite_tick_downgrades_on_clean_tree(tmp_path, monkeypatch, web, csrf):
    """An overwrite tick submitted against a MEANWHILE-CLEAN tree must NOT select the
    destructive unit (fresh re-check at stage 2)."""
    from lhpc.core.services import ControllerService, ActionResult
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    seen = {}
    monkeypatch.setattr(ControllerService, "self_update_repair_and_trigger",
                        lambda self, *, overwrite=False, **_k: (seen.__setitem__("ow", overwrite),
                                                          ActionResult(True, "started",
                                                                       data={"triggered": True}))[1])
    c = web()
    tok = csrf(c, "/stacks")
    c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes", "overwrite": "yes"})
    assert seen["ow"] is False


def test_self_update_diverged_confirm_offers_override(tmp_path, monkeypatch, web, csrf):
    """A CLEAN but DIVERGED tree (a normal update can't fast-forward) must WARN and offer the
    reset-to-upstream override, and ticking it selects the force unit — same consent flow as dirty."""
    from lhpc.core.services import ControllerService, ActionResult
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    monkeypatch.setattr(ControllerService, "self_update_ff_blocked", lambda self: True)
    seen = {}
    monkeypatch.setattr(ControllerService, "self_update_repair_and_trigger",
                        lambda self, *, overwrite=False, **_k: (seen.__setitem__("ow", overwrite),
                                                          ActionResult(True, "started",
                                                                       data={"triggered": True}))[1])
    c = web()
    tok = csrf(c, "/stacks")
    r1 = c.post("/self-update/apply", data={"_csrf": tok}).get_data(as_text=True)
    assert "history has diverged" in r1 and "reset to upstream" in r1
    assert "Local changes are present" not in r1                 # clean tree -> only the diverged note
    c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes", "overwrite": "yes"})
    assert seen["ow"] is True                                    # diverged + consent -> force unit
    c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"})
    assert seen["ow"] is False                                   # no tick -> normal (apply then refuses)


def test_self_update_last_apply_renders_prewrap(tmp_path, web):
    """The last-apply outcome renders in a pre-wrap depnote so a (sanitized) multi-word summary is
    legible instead of collapsed — the fix for the 'garbled Update failed' message."""
    from lhpc.core import selfupdate
    from lhpc.core.paths import Paths
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    selfupdate.write_cache(Paths(runtime_root=tmp_path), {
            "schema_version": 1,
        "local": {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa", "branch": "main"},
        "upstream": {}, "checked_at": 1,
        "last_apply": {"ok": False, "summary": "Update could not be applied — the local branch has "
                       "diverged from upstream. fatal: Not possible to fast-forward, aborting.",
                       "finished_at": 2}})
    body = web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    assert "depnote-pre" in body                                 # pre-wrap container present
    assert "Not possible to fast-forward" in body                # clean summary shown verbatim


def test_self_update_trigger_blocked_by_active_job(tmp_path, monkeypatch, web, csrf):
    from lhpc.core.services import ControllerService
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setenv("INVOCATION_ID", "x")           # simulate the managed web unit
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "ok", "request": "absent"})
    # The centralized blocker scan calls active_jobs(include_unsafe=True) -> accept the kwarg.
    monkeypatch.setattr(ControllerService, "active_jobs",
                        lambda self, *a, **k: [{"op": "build", "target": "x"}])
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    c = web()
    tok = csrf(c, "/stacks")
    body = c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"}).get_data(as_text=True)
    assert "job is running" in body or "blocked" in body.lower()   # blocked; no request, no waiting page
    assert "reconnects" not in body


def test_self_update_trigger_failure_flashes_and_stays(tmp_path, monkeypatch, web, csrf):
    """A failed unit start (updater not installed) must NOT strand the operator on the
    waiting page — it flashes the error and re-renders /stacks."""
    from lhpc.core.services import ControllerService, ActionResult
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    monkeypatch.setattr(ControllerService, "self_update_repair_and_trigger",
                        lambda self, *, overwrite=False, **_k: ActionResult(
                            False, "Could not start the updater service (lhpc-selfupdate.service).",
                            data={"trigger_failed": True}))
    c = web()
    tok = csrf(c, "/stacks")
    body = c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"}).get_data(as_text=True)
    assert "Could not start the updater service" in body and "reconnects" not in body


def _managed_update_box(tmp_path, monkeypatch):
    """The real trigger's gates all pass: the managed web unit, canonical units, no job, an
    available and safe checkout. Returns the request marker's path and the deferred calls."""
    from lhpc.adapters.web import app as app_mod
    from lhpc.core.services import ControllerService
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    monkeypatch.setenv("INVOCATION_ID", "x")
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "ok", "request": "absent"})
    monkeypatch.setattr(ControllerService, "active_jobs", lambda self, *a, **k: [])
    monkeypatch.setattr(ControllerService, "self_update_local_dirty", lambda self: False)
    monkeypatch.setattr(ControllerService, "self_update_status",
                        lambda self: {"available": True, "identity": {"status": "ok"}})
    deferred = []
    monkeypatch.setattr(app_mod, "_defer", lambda delay, fn: deferred.append((delay, fn)),
                        raising=False)
    return tmp_path / "state" / "selfupdate.request", deferred


def test_the_restarting_page_is_answered_before_the_update_request_exists(tmp_path, monkeypatch,
                                                                          web, csrf):
    """C18: the request marker starts the updater, whose stop kills this console at once; written
    before the page, it lost the page to nginx's 502 ("Not responding") whenever the stop won.
    The page is answered first; the marker is written by a call deferred after the response."""
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    c = web()
    tok = csrf(c, "/stacks")
    r = c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"})
    body = r.get_data(as_text=True)
    r.close()                                                        # the WSGI close, as waitress does
    assert r.status_code == 200 and "The console is stopping to update itself" in body
    assert not req.exists()                                          # no marker with the page
    assert [d for d, _fn in deferred] == [1.0]
    deferred[0][1]()                                                 # the deferred call
    assert req.read_text() == "normal\n"


def test_a_refused_preflight_flashes_and_defers_nothing(tmp_path, monkeypatch, web, csrf):
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    req.write_text("normal\n")                                       # a request already pending
    c = web()
    tok = csrf(c, "/stacks")
    r = c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"})
    body = r.get_data(as_text=True)
    r.close()
    assert "already pending" in body and "The console is stopping" not in body
    assert deferred == [] and req.read_text() == "normal\n"


def test_a_refusal_after_the_page_is_logged_and_writes_nothing(tmp_path, monkeypatch, web, csrf,
                                                               capsys):
    """A request that appears between the page and the deferred call (a second click elsewhere)
    is refused there; the page is already shown, so the reason goes to the console's log."""
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    c = web()
    tok = csrf(c, "/stacks")
    c.post("/self-update/apply", data={"_csrf": tok, "confirmed": "yes"}).close()
    assert len(deferred) == 1
    req.write_text("overwrite\n")
    deferred[0][1]()
    assert req.read_text() == "overwrite\n"
    assert "WARN one-click update not queued after the Restarting page: An update request is " \
           "already pending" in capsys.readouterr().err


def test_restart_console_answers_the_restarting_page_then_queues_restart(tmp_path, monkeypatch, web,
                                                                        csrf):
    """Home's Restart console runs directly: the Restarting page first; the request marker, which the update
    helper unit serves by stopping and starting this console, is written only by the call deferred from the
    response's close callback."""
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    c = web()
    tok = csrf(c, "/")
    r = c.post("/console/restart", data={"_csrf": tok})
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Restart requested" in body and "click Restart console again" in body
    assert "to update itself" not in body
    assert not req.exists() and deferred == []                       # body returned, close callback not run
    r.close()                                                        # the WSGI close, as waitress does
    assert not req.exists() and [d for d, _fn in deferred] == [1.0]
    deferred[0][1]()                                                 # the deferred call
    assert req.read_text() == "restart\n"


@pytest.mark.parametrize(("method", "form"), [pytest.param("GET", True, id="GET"),
                                             pytest.param("HEAD", True, id="HEAD"),
                                             pytest.param("GET", False, id="GET-no-form")])
def test_restart_console_get_and_head_go_home_and_restart_nothing(tmp_path, monkeypatch, web, csrf, method, form):
    """Only a POST restarts: a plain GET (reload / Back through the outage), and a GET or its automatic HEAD
    even with a valid CSRF token, are sent to Home; no Restarting page, no deferred request marker."""
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    c = web()
    tok = csrf(c, "/")
    r = c.open("/console/restart", method=method, data={"_csrf": tok} if form else None)
    assert (r.status_code, r.headers.get("Location")) == (302, "/")
    r.close()
    assert deferred == [] and not req.exists()


def test_restart_console_refused_flashes_on_home_and_defers_nothing(tmp_path, monkeypatch, web, csrf):
    req, deferred = _managed_update_box(tmp_path, monkeypatch)
    req.write_text("normal\n")                                       # an update already pending
    c = web()
    tok = csrf(c, "/")
    r = c.post("/console/restart", data={"_csrf": tok}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "already about to restart" in body and "Restart requested" not in body
    assert deferred == [] and req.read_text() == "normal\n"


def test_last_apply_outcome_renders_from_cache(tmp_path, web):
    """The updater records its outcome while the console is down; the returning /stacks page
    shows it CACHED-only (both success and failure)."""
    from lhpc.core import selfupdate
    from lhpc.core.paths import Paths
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa",
                                "branch": "main"}, {})
    selfupdate.record_last_apply_strict(Paths(runtime_root=tmp_path), ok=False,
                                 summary="Local uncommitted changes present.", now=5)
    body = web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    assert "Last update run:" in body and "Local uncommitted changes present." in body


# --- M6: restart-required yellow chip + Restart now action -----------------------------------

def _flag_restart(tmp_path, sid="chat@r1"):
    # K5: a marker is an instance's (`<stack>@<rid>`); an old bare-key file is ignored (no start clears it)
    import json as _json
    d = tmp_path / "state" / "restart-required"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.json").write_text(_json.dumps(
        {"version": 1, "stack": sid, "mode": "restart", "params": ["tx_freq"],
         "band": "", "created_at": 1.0}))


def test_restart_required_chip_on_stack_page_and_dashboard(tmp_path, web):
    _flag_restart(tmp_path)
    c = web(cmdlines={555: ["loraham_chat"]})
    body = c.get("/stacks?open=chat").get_data(as_text=True)   # restart chip + action live in the lazy body
    assert "Restart required" in body and "Restart now" in body
    dash = c.get("/").get_data(as_text=True)
    assert "Restart required" in dash and "Restart chat@r1 now" in dash        # K5: the marked instance's button


def test_no_chip_without_flag(web):
    c = web(cmdlines={555: ["loraham_chat"]})                   # the box of the test above, without its flag
    body, dash = (c.get(url).get_data(as_text=True) for url in ("/stacks?open=chat", "/"))
    assert 'id="stack-settings-chat"' in body and "Restart required" not in body       # the lazy body is on the page
    assert "LoRaHAM Chat ✓ running" in parse(dash).text and "Restart required" not in dash


# --- M7: Clean all confirm flow (typed stack id, zero mutation on mismatch) -------------------

def _seed_clean_target(tmp_path):
    from lhpc.core import source_registry
    from lhpc.core.paths import Paths
    (tmp_path / "src" / "loraham-kiss-tnc").mkdir(parents=True)
    assert source_registry.write_record(
        Paths(runtime_root=tmp_path),
        source_registry.RegistryRecord("src/loraham-kiss-tnc", "", "pinned", "", 1_700_000_000.0,
                                       "", ("loraham-kiss-tnc", "loraham-kiss-serial")))


def _bind_web_identity(client_factory_svc, dest, remote):
    """Answer identity git queries by realpath — the verifier runs them against the captured
    leaf's fd-pinned /proc path."""
    import os as _os
    from lhpc.core.probes.backends import CommandResult
    real_run = client_factory_svc._system.runner.run
    dest_real = _os.path.realpath(str(dest))
    def run(argv, timeout, *a, **k):
        argv = list(argv)
        if (len(argv) >= 4 and argv[:2] == ["git", "-C"]
                and _os.path.realpath(argv[2]) == dest_real
                and argv[3:] == ["config", "--get", "remote.origin.url"]):
            return CommandResult(0, remote + "\n", "")
        return real_run(argv, timeout, *a, **k)
    client_factory_svc._system.runner.run = run


def test_clean_confirm_page_requires_typed_id(tmp_path, web, csrf):
    _seed_clean_target(tmp_path)
    c = web()
    tok = csrf(c)
    body = c.post("/action", data={"_csrf": tok, "op": "clean", "target": "kiss"})
    page = body.get_data(as_text=True)
    assert body.status_code == 200 and "DESTRUCTIVE" in page and "confirm_text" in page


def test_clean_confirm_text_mismatch_is_zero_mutation(tmp_path, web, csrf):
    _seed_clean_target(tmp_path)
    c = web()
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "clean", "target": "kiss",
                                "confirmed": "yes", "confirm_text": "WRONG"})
    assert r.status_code == 200                                      # re-rendered confirm
    assert (tmp_path / "src" / "loraham-kiss-tnc").exists()          # ZERO mutation


def test_clean_confirm_text_match_purges(tmp_path, web, csrf):
    from lhpc.core.probes.backends import FakeSystem
    _seed_clean_target(tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    _bind_web_identity(svc, tmp_path / "src" / "loraham-kiss-tnc",
                       "https://github.com/makrohard/loraham-kiss-tnc.git")
    c = web(service_factory=lambda: svc)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "clean", "target": "kiss",
                                "confirmed": "yes", "confirm_text": "kiss"})
    assert r.status_code in (302, 303)
    assert not (tmp_path / "src" / "loraham-kiss-tnc").exists()      # purged


# --- M2 final: live-finding fixes (meshcore blank config, daemon activity feed) ---------------

def test_blank_file_params_clear_override_not_error(tmp_path):
    # LIVE FINDING: submitting blank txpower/frequency for meshcore refused the whole
    # save ("not an integer ('')"). Blank = clear-the-override for file AND run params
    # of every kind; invalid non-blank values are still refused.
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    svc = ControllerService(system=FakeSystem(cmdlines_data={}).system,
                            paths=Paths(runtime_root=tmp_path))
    r = svc.save_config_bundle("meshcore", values={"file_txpower": "",
                                                   "file_frequency": ""})
    assert r.ok, r.details
    r2 = svc.save_config_bundle("meshcore", values={"file_txpower": "7",
                                                    "file_frequency": "869618000"})
    assert r2.ok
    r3 = svc.save_config_bundle("meshcore", values={"file_txpower": "abc"})
    assert not r3.ok and any("not an integer" in d for d in r3.details)
    # a stored blank renders as the manifest DEFAULT, never an empty config line
    vals = svc.save_config_bundle("meshcore", values={"file_txpower": ""})
    assert vals.ok


def test_daemon_feed_reads_per_band_process_log(tmp_path, monkeypatch):
    # CONTAINMENT: the feed must never touch the legacy /tmp path — any tail_log call
    # (external-log reader) is a failure.
    from lhpc.core import jobs as jobs_mod
    def boom(*a, **k):
        raise AssertionError("daemon_feed touched an external log path")
    monkeypatch.setattr(jobs_mod, "tail_log", boom)
    # LIVE FINDING: RX/TX activity never showed after a TX — the feed tailed a
    # nonexistent legacy /tmp file. It now reads the per-band captured process log.
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    svc = ControllerService(system=FakeSystem(cmdlines_data={}).system,
                            paths=Paths(runtime_root=tmp_path))
    d = tmp_path / "logs"
    d.mkdir(parents=True)
    (d / "start-loraham-daemon-868-r2.log").write_text(
        "boot\n[TX868] one frame TXOK=1\nnoise\n[RX868] pkt\n")
    feed = svc.daemon_feed("868")
    assert feed == ["[TX868] one frame TXOK=1", "[RX868] pkt"]
    assert svc.daemon_feed("433") == []                          # band-scoped
    # symlinked log leaf: refused by the no-follow tail, feed stays empty
    (d / "start-loraham-daemon-433-r1.log").symlink_to("start-loraham-daemon-868-r2.log")
    assert svc.daemon_feed("433") == []


def _feed_svc(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=FakeSystem(cmdlines_data={}).system,
                             paths=Paths(runtime_root=tmp_path))


def test_daemon_feed_keeps_a_tx_buried_under_log_chatter(tmp_path):
    # THE BUG: the feed tailed 400 lines and filtered AFTERWARDS, so "recent" meant "within the last
    # 400 log lines", not recent in time. A chatty graywolf (beacons + digipeat + RX) buried a
    # seconds-old TX; a quiet chat did not. Filter FIRST, then keep the last N matches.
    svc = _feed_svc(tmp_path)
    body = ("noise\n" * 1500) + "[TX868] one frame TXOK=1\n" + ("noise\n" * 800)
    (tmp_path / "logs" / "start-loraham-daemon-868-r2.log").write_text(body)
    assert svc.daemon_feed("868") == ["[TX868] one frame TXOK=1"]


def test_daemon_feed_uses_exactly_one_source_file(tmp_path):
    # The per-band log WINS and the legacy shared log is not also read: the band-agnostic tokens
    # ([TX]/[RX]/TXOK/...) match either band, so concatenating would double-count every match.
    svc = _feed_svc(tmp_path)
    d = tmp_path / "logs"
    (d / "start-loraham-daemon-868-r2.log").write_text("[TX868] frame TXOK=1\n")
    (d / "start-loraham-daemon.log").write_text("[TX] band-less frame TXOK=1\n")
    assert svc.daemon_feed("868") == ["[TX868] frame TXOK=1"]     # band-less file never read


def test_clear_daemon_feed_hides_prior_activity_but_shows_new(tmp_path):
    # The RX/TX window is CLEARED at start/stop boundaries: clear_daemon_feed records the current
    # log size as a floor, so prior [TX]/[RX] lines vanish from the feed while the underlying
    # append-only log is untouched — and activity appended AFTER the clear shows again.
    svc = _feed_svc(tmp_path)
    log = tmp_path / "logs" / "start-loraham-daemon-868-r2.log"
    log.write_text("boot\n[TX868] old frame TXOK=1\n[RX868] old pkt\n")
    assert svc.daemon_feed("868") == ["[TX868] old frame TXOK=1", "[RX868] old pkt"]
    svc.clear_daemon_feed("868")                                 # the boundary
    assert svc.daemon_feed("868") == []                          # window emptied
    with log.open("a") as fh:
        fh.write("[TX868] new frame TXOK=1\n")
    assert svc.daemon_feed("868") == ["[TX868] new frame TXOK=1"]  # fresh activity shows
    # The full log is intact — only the feed floor moved, not the file (logs view still sees all).
    assert "old frame" in log.read_text()


def test_clear_daemon_feed_floor_resets_when_log_shrinks(tmp_path):
    # A daemon restart that truncates/replaces the log shorter than the recorded floor must not
    # hide the whole new log — a size below the floor is treated as floor 0.
    svc = _feed_svc(tmp_path)
    log = tmp_path / "logs" / "start-loraham-daemon-868-r2.log"
    log.write_text("x" * 500 + "\n[TX868] before TXOK=1\n")
    svc.clear_daemon_feed("868")                                 # floor at ~520 bytes
    log.write_text("[RX868] after restart\n")                    # replaced shorter than the floor
    assert svc.daemon_feed("868") == ["[RX868] after restart"]


def test_clear_daemon_feed_is_band_scoped_and_ignores_bad_band(tmp_path):
    svc = _feed_svc(tmp_path)
    d = tmp_path / "logs"
    (d / "start-loraham-daemon-868-r2.log").write_text("[TX868] keep TXOK=1\n")
    (d / "start-loraham-daemon-433-r1.log").write_text("[TX433] keep TXOK=1\n")
    svc.clear_daemon_feed("868")                                 # only 868 cleared
    assert svc.daemon_feed("868") == []
    assert svc.daemon_feed("433") == ["[TX433] keep TXOK=1"]     # other band untouched
    svc.clear_daemon_feed("nonsense")                            # invalid band -> no-op, no crash


def test_logs_view_radio_selects_the_instances_process_log(tmp_path, web):
    # W4: `?radio=` picks the instance's start log; `?band=` is no filter; a rid of no radio is a 404.
    c = web()
    d = tmp_path / "logs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "start-loraham-daemon-433-r1.log").write_text("four-three-three\n")
    (d / "start-loraham-daemon-868-r2.log").write_text("eight-six-eight\n")
    assert "four-three-three" in c.get("/logs/loraham-daemon?radio=r1").get_data(as_text=True)
    assert "eight-six-eight" in c.get("/logs/loraham-daemon?radio=r2").get_data(as_text=True)
    assert c.get("/logs/loraham-daemon?radio=r2&band=433").status_code == 400          # G1-W5: a band, by name
    # A radio of no list row never reaches a filename: a 404 by name, not a 500/traversal.
    r = c.get("/logs/loraham-daemon?radio=../../etc/passwd")
    assert r.status_code == 404 and "root:" not in r.get_data(as_text=True)


def test_meshcore_power_frequency_defaults_start_clean(tmp_path):
    # frequency defaults to BLANK so the selected RF preset owns the frequency (eu_uk_narrow ->
    # 869.618, matching the T-Deck; a 869525000 default would override it and 93 kHz-detune RX).
    # A blank non-flag override no longer fails START validation (the ephemeral normalizer and the
    # settings save both treat blank as "no override"); a real value still validates Hz-correctly.
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    svc = ControllerService(system=FakeSystem(cmdlines_data={}).system,
                            paths=Paths(runtime_root=tmp_path))
    comp = next(c for s in svc.stacks() if s.id == "meshcore"
                for c in s.components if c.id == "meshcore-node")
    params = {p.name: p for p in comp.config_file.params}
    assert params["txpower"].default == "14"
    assert params["frequency"].default == ""                     # blank -> preset owns the frequency
    assert params["frequency"].kind == "int"                     # Hz-correct validation when set
    assert svc.save_config_bundle("meshcore", values={"file_txpower": "",
                                                      "file_frequency": ""}).ok
    plan = svc.start("meshcore", apply=False)
    assert "not an integer" not in plan.summary + " ".join(plan.details)
    assert svc.save_config_bundle("meshcore",
                                  values={"file_frequency": "869618000"}).ok
    assert not svc.save_config_bundle("meshcore",
                                      values={"file_frequency": "999"}).ok


def test_dash_signature_flips_when_booting_clears(tmp_path, monkeypatch):
    # LIVE FINDING: the dash shows 'booting' (yellow) while the post-start runner is
    # applying settings, but the reload signature ignored that state — the page never
    # flipped green when it cleared. The signature now includes booting components.
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    svc = ControllerService(system=FakeSystem(cmdlines_data={555: ["loraham-kiss-tnc"]}).system,
                            paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(type(svc), "_component_booting",
                        lambda self, cid, rid=None: cid == "loraham-kiss-tnc")
    sig_booting = svc.dash_signature()
    monkeypatch.setattr(type(svc), "_component_booting", lambda self, cid, rid=None: False)
    sig_done = svc.dash_signature()
    assert sig_booting != sig_done                               # reload triggers
    assert "B:" in sig_booting


def _manual_required_svc(tmp_path, monkeypatch, summary):
    """A service whose run_action returns a NOT-fully-verified result (ok=False) whose only
    non-success is MANUAL_REQUIRED — the foreign-process case."""
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService, ActionResult
    from lhpc.core.paths import Paths
    from lhpc.core.outcomes import Outcome, CompResult
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)      # satisfies enforce_identity
    (tmp_path / "config" / "local.toml").write_text(
        '[operator]\ncallsign = "XX0XXB"\n')
    svc = ControllerService(system=FakeSystem(cmdlines_data={}).system,
                            paths=Paths(runtime_root=tmp_path))
    res = CompResult(component="loraham-chat", action="stop", stack="chat",
                     outcome=Outcome.MANUAL_REQUIRED,
                     summary="a matching process is running but not owned by LHPC")
    detail = ("[manual_required] loraham-chat: a matching process is running but not owned "
              "by LHPC — stop it yourself: kill 16720")
    monkeypatch.setattr(type(svc), "run_action",
                        lambda self, op, target, apply=False, **k:
                        ActionResult(False, summary, details=[detail], results=(res,)))
    monkeypatch.setattr(type(svc), "start_notes", lambda self, result: [])
    monkeypatch.setattr(type(svc), "is_installed", lambda self, t: True)
    monkeypatch.setattr(type(svc), "unbuilt_components", lambda self, t: [])
    return svc


def _flash_classes(body, needle):
    """The class tokens of the action-flash <p> carrying `needle` (persistent page banners use the
    are not `p.flash`, so this reliably targets the real action flash; its colour is its `depnote-*` class)."""
    return next(p.classes for p in parse(body).find("p", class_="flash") if needle in p.text)


def test_a_result_whose_panel_is_not_on_the_page_still_shows_on_top(web):
    # K4: a result names the block it belongs to; when that block is not on the page it lands, it is shown with
    # the page's own results at the top (never lost), in its severity, and only once.
    c = web()
    with c.session_transaction() as sess:
        sess["_flashes"] = [("err @stack-webserver-nope@r9--settings", "a result for a block not on this page"),
                            ("ok", "an ordinary result")]
    r = c.get("/stacks")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert [(p.text.strip(), "depnote-bad" in p.classes) for p in parse(body).find("p", class_="flash")] == [
        ("a result for a block not on this page", True), ("an ordinary result", False)]
    assert body.count("a result for a block not on this page") == 1


def test_stop_manual_required_flashes_yellow_not_green(tmp_path, monkeypatch, web, csrf):
    # "Stop for 'chat' is NOT fully verified" + "kill 16720 yourself" is a WARNING. The
    # manual_required_only override is for a start or restart; a stop keeps the strict ok=False.
    svc = _manual_required_svc(tmp_path, monkeypatch,
                               "Stop for 'chat' is NOT fully verified — see details.")
    c = web(service_factory=lambda: svc)
    tok = csrf(c)
    body = c.post("/action", data={"_csrf": tok, "op": "stop", "target": "chat@r1",
                                   "confirmed": "yes"}, follow_redirects=True).data.decode()
    assert "kill 16720" in body
    cls = _flash_classes(body, "is NOT fully verified")
    assert "depnote-warn" in cls and "depnote-ok" not in cls


_SYSTEMD_MUTATIONS = ("start", "stop", "restart", "reload", "enable", "disable", "mask",
                      "unmask", "daemon-reload", "daemon-reexec", "kill", "set-environment")


def _systemd_mutations(calls):
    """Calls that would CHANGE systemd state. A read-only `systemctl show` is fine — the
    console reads unit state on every page; running the unit is what its sandbox forbids."""
    bad = []
    for c in calls:
        av = [str(t) for t in c]
        if not av:
            continue
        exe = av[0].rsplit("/", 1)[-1]
        if exe == "systemd-run":
            bad.append(av)
        elif exe == "systemctl" and any(a in _SYSTEMD_MUTATIONS for a in av[1:]):
            bad.append(av)
    return bad


def test_the_web_surface_never_mutates_systemd(recording_system, web):
    """P0 invariant, driven rather than read: the console's unit blocks the user D-Bus, so a
    GET that shelled out to systemctl/systemd-run would fail on a real box. A recording runner
    captures every subprocess the whole GET surface issues; none may be a systemd call.
    """
    sys_, calls = recording_system
    _drive_get_surface(web(system=sys_))
    offenders = _systemd_mutations(calls)
    assert not offenders, f"the web GET surface tried to change systemd state: {offenders}"


def test_the_updater_trigger_paths_never_mutate_systemd(tmp_path, recording_system):
    """The same invariant on the self-update trigger/inspection paths: they reach systemd
    through the static .path/.service units and the request marker, never by running it.
    Only the explicit OPERATOR repair/recover ops may, and they are not exercised here. The
    trigger is refused at its first gate on this box; the accepted trigger is
    tests/install/test_selfupdate_service.py::test_an_accepted_trigger_never_mutates_systemd."""
    sys_, calls = recording_system
    svc = ControllerService(system=sys_, paths=Paths(runtime_root=tmp_path))
    svc.updater_integration()
    assert svc.self_update_trigger().data["not_managed"]   # refused at its first gate here
    assert svc.self_update_run_service().ok
    offenders = _systemd_mutations(calls)
    assert not offenders, f"an updater path tried to change systemd state: {offenders}"


# --- update UI: "Repair & update" for fixable legacy units; manual guidance for unsafe ---------

def _selfcache_update_available(tmp_path):
    _write_selfcache(tmp_path,
                     {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa", "branch": "main"},
                     {"ok": True, "upstream_version": "9.9",
                      "upstream_head": "b" * 40, "upstream_head_short": "bbbbbbbbb"})


def test_update_ui_shows_repair_and_update_for_fixable(tmp_path, monkeypatch, web):
    from lhpc.core.services import ControllerService
    _selfcache_update_available(tmp_path)
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "incomplete", "fixable": True,
                                      "per_unit": {}, "request": "absent"})
    b = web().get("/stacks").get_data(as_text=True)
    assert "Repair &amp; update" in b and "Update now" not in b
    assert "self-update --apply" not in b            # no misleading unit-repair advice


def test_update_ui_manual_guidance_for_unsafe_no_apply_advice(tmp_path, monkeypatch, web):
    from lhpc.core.services import ControllerService
    _selfcache_update_available(tmp_path)
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "foreign", "fixable": False,
                                      "per_unit": {"lhpc-web.service": "foreign"}, "request": "absent"})
    b = web().get("/stacks").get_data(as_text=True)
    assert "Repair &amp; update" not in b and "Update now" not in b
    assert "resolve them manually" in b
    assert "self-update --apply" not in b            # the wrong advice is gone


def test_update_ui_names_the_shell_repair_for_a_newer_releases_units(tmp_path, monkeypatch, web):
    from lhpc.core.services import ControllerService
    _selfcache_update_available(tmp_path)
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "compatible", "fixable": False, "managed": True,
                                      "per_unit": {"lhpc-web.service": "compatible"},
                                      "request": "absent"})
    b = web().get("/stacks").get_data(as_text=True)
    assert "Repair &amp; update" not in b and "Update now" not in b
    assert "lhpc self-update --repair-integration" in b and "operator shell" in b
    assert "resolve them manually" not in b


@pytest.mark.parametrize("available", [False, True])
def test_update_ui_says_then_update_only_when_an_update_is_available(tmp_path, monkeypatch, web,
                                                                     available):
    # Seen on a box after 0.12.10 -> 0.13.3: "Up to date." beside "run lhpc self-update
    # --repair-integration from an operator shell, then update." There was nothing to update.
    from lhpc.core.services import ControllerService
    up = "b" * 40 if available else "a" * 40
    _write_selfcache(tmp_path,
                     {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa", "branch": "main"},
                     {"ok": True, "upstream_version": "9.9", "upstream_head": up,
                      "upstream_head_short": up[:9]})
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "compatible", "fixable": False, "managed": True,
                                      "per_unit": {"lhpc-web.service": "compatible"},
                                      "request": "absent"})
    b = web().get("/stacks").get_data(as_text=True)
    assert "lhpc self-update --repair-integration</code> from an operator shell" in b
    assert ("Up to date." in b) is not available
    assert ("then update." in b) is available


@pytest.mark.parametrize("other", ["missing", "modified_ours"])
def test_update_ui_names_the_shell_repair_for_a_mixed_set_with_newer_units(tmp_path, monkeypatch,
                                                                           web, other):
    # a compatible unit beside a missing or modified one reads "incomplete"; the panel says what
    # the console's repair-then-update says for it: the shell repair
    from lhpc.core.services import ControllerService
    _selfcache_update_available(tmp_path)
    monkeypatch.setattr(ControllerService, "updater_integration",
                        lambda self: {"status": "incomplete", "fixable": False, "managed": True,
                                      "per_unit": {"lhpc-web.service": "compatible",
                                                   "lhpc-selfupdate.path": other},
                                      "request": "absent"})
    b = web().get("/stacks").get_data(as_text=True)
    assert "lhpc self-update --repair-integration" in b and "operator shell" in b
    assert "resolve them manually" not in b and "Repair &amp; update" not in b


@pytest.fixture
def update_left(tmp_path, dead_pid):
    """A git install with what an update (its in-flight record) or an uninstall (its guard) left behind; "dead" and "live"
    name the owner."""
    return lambda **left: _update_left(tmp_path, dead_pid, **left)


def _update_left(tmp_path, dead_pid, record=None, guard=None):
    _write_selfcache(tmp_path, {"is_git": True, "head": "a" * 40, "head_short": "aaaaaaaaa", "branch": "main"}, {})
    owner = {"dead": {"mode": "normal", "pid": dead_pid, "start_time": 1},
             "live": {"mode": "normal", "pid": os.getpid(), "start_time": _proc_start_time(os.getpid())}}
    for path, what in ((tmp_path / "state" / "selfupdate.inflight", record), (tmp_path / ".lhpc-uninstalling", guard)):
        if what:
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(owner[what]) if what in owner else what)


def _recover_button(client):
    r = client.get("/stacks")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    assert {b["value"] for b in doc.find("button")} & {"slot-ctl-update", "slot-ctl-update-apply"}   # the update panel
    forms = [f for f in doc.find("form") if f["action"] == "/self-update/recover"]
    return [b.text for f in forms for b in doc.within(f).find("button")]


def _recover(client, csrf):
    """Press it; the text of the result that the next page shows under the update panel's row."""
    r = client.post("/self-update/recover", data={"_csrf": csrf(client), "_slot": "slot-ctl-update"},
                    follow_redirects=True)
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    (result,) = doc.find("div", class_="panel-result")
    return result.text


@pytest.mark.parametrize("left, shown", [
    ({}, False), ({"record": "dead"}, True), ({"record": "live"}, True), ({"record": "{ not json"}, True),
    ({"guard": "dead"}, True)])
def test_the_update_panel_offers_to_clear_a_stuck_update(web, update_left, left, shown):
    update_left(**left)
    assert _recover_button(web()) == (["Clear stuck update"] if shown else [])


@pytest.mark.parametrize("left, says, not_says, still_there", [
    ({}, ["Nothing was stuck"], ["Cleared", "Not cleared"], False),
    ({"record": "dead"}, ["Cleared"], ["Not cleared", "update again"], False),
    ({"guard": "dead"}, ["Cleared"], ["Not cleared", "update again"], False),
    ({"record": "live"}, ["Not cleared", "that update", "still running"], [], True),
    ({"record": "{ not json"}, ["Not cleared", "malformed", "by hand", "operator"], [], True),
    ({"record": "{ not json", "guard": "dead"}, ["malformed", "Cleared", "uninstall guard"], ["Not cleared"], True),
    ({"record": "dead", "guard": "live"}, ["Cleared", "interrupted update", "LIVE"], ["Not cleared"], True),
    ({"record": "live", "guard": "live"}, ["Not cleared", "still running", "guard is held"], [], True),
], ids=["nothing", "dead-update", "dead-uninstall", "live-update", "malformed", "malformed+dead-uninstall",
        "dead-update+live-uninstall", "both-live"])
def test_clearing_a_stuck_update_says_what_it_did(tmp_path, web, csrf, update_left, left, says, not_says, still_there):
    update_left(**left)
    client = web()
    text = _recover(client, csrf)
    assert all(s in text for s in says) and not any(s in text for s in not_says), text
    assert bool(_recover_button(client)) is still_there
    kept = {"record": left.get("record") in ("live", "{ not json"), "guard": left.get("guard") == "live"}
    assert {"record": (tmp_path / "state" / "selfupdate.inflight").exists(),
            "guard": (tmp_path / ".lhpc-uninstalling").exists()} == kept


@pytest.mark.parametrize("managed, available, job, again", [
    (True, True, False, True), (False, True, False, False), (True, False, False, False), (True, True, True, False)])
def test_cleared_says_update_again_only_when_the_console_can(tmp_path, monkeypatch, web, csrf, update_left, managed,
                                                             available, job, again):
    update_left(record="dead")
    if available:
        _selfcache_update_available(tmp_path)
    monkeypatch.setenv("INVOCATION_ID", "x") if managed else monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(ControllerService, "active_jobs",
                        lambda self, *a, **k: [{"op": "build", "target": "x"}] if job else [])
    assert ("update again" in _recover(web(), csrf)) is again


def test_a_stale_recovery_form_never_cancels_a_waiting_update(tmp_path, web, csrf, update_left):
    update_left()
    client = web()
    request = tmp_path / "state" / "selfupdate.request"
    request.write_text("normal\n")
    assert "Nothing was stuck." in _recover(client, csrf)
    assert request.read_text() == "normal\n"


def test_clearing_a_stuck_update_needs_the_csrf_token(tmp_path, web, update_left):
    update_left(record="dead")
    assert web().post("/self-update/recover").status_code == 400
    assert (tmp_path / "state" / "selfupdate.inflight").exists()


def test_controller_system_deps_panel(monkeypatch, web):
    # The controller row surfaces its OWN system deps (git required, nginx optional) in a stack-styled
    # panel — git the previously-missed hard dep. With git+nginx forced absent, git reads as a problem
    # (badge-failed) and nginx as optional (badge-not-installed), each with a copy-paste install command.
    import shutil
    real = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda c, *a, **k: None if c in ("git", "nginx") else real(c, *a, **k))
    doc = parse(web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True))
    assert doc.by_id("controller-system-deps") is not None
    seg = doc.within(doc.by_id("controller-system-deps"))
    assert "git" in seg.text and "nginx" in seg.text
    assert seg.find("span", class_="badge-failed")             # git: required + missing -> problem
    assert seg.find("span", class_="badge-not-installed")      # nginx: optional + missing -> non-alarming
    assert "sudo apt install -y nginx" in seg.text             # copy-paste install command


def test_controller_system_deps_makes_no_subprocess(tmp_path):
    # Detection is PATH / importlib / fs probes only — the method spawns NOTHING (in particular
    # it must not run `nginx -v`, which webserver.nginx_installed() would).
    calls: list[list[str]] = []
    s = FakeSystem().system
    inner = s.runner

    class Rec:
        def run(self, argv, timeout=None, *a, **k):
            calls.append(list(argv))
            return inner.run(argv, timeout, *a, **k)

    s.runner = Rec()
    svc = ControllerService(system=s, paths=Paths(runtime_root=tmp_path))
    svc.controller_system_deps()
    assert calls == []


# --- return-to-site: dash-originated actions come back to the Dashboard --------------------------

def test_dash_originated_action_returns_to_dashboard(web, csrf):
    # A Dashboard button carries from=dash -> _redirect_for sends the applied action back to the
    # Dashboard (root), never to /stacks.
    c = web()
    token = csrf(c)
    r = c.post("/action", data={"_csrf": token, "op": "stop", "target": "kiss@r1",
                                "from": "dash", "confirmed": "yes"})
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/")         # dashboard root, not a /stacks anchor
    assert "/stacks" not in r.headers["Location"]


def test_stacks_originated_action_returns_to_its_stack_row(web, csrf):
    # No from=dash -> the action returns to the acting stack's row on /stacks.
    c = web()
    token = csrf(c)
    r = c.post("/action", data={"_csrf": token, "op": "stop", "target": "kiss@r1",
                                "confirmed": "yes"})
    assert r.status_code == 302
    loc = r.headers["Location"]
    assert "/stacks" in loc and "open=kiss" in loc


def test_dashboard_wsbox_collapsed_with_firewall_line(web):
    doc = parse(web(guard=ReadOnlyGuard).get("/").get_data(as_text=True))
    wsbox = doc.by_id("wsbox")
    assert wsbox is not None                                     # collapsible webserver box
    assert not wsbox.has_attr("open")                            # collapsed by default
    # the posture pills (security, firewall) and the linked firewall line
    assert doc.within(wsbox).find("span", class_="pill"), "the box carries its posture pills"
    fw = doc.within(wsbox).find("a", href="/stacks?open=firewall#firewall-row")
    assert fw and fw[0].text == "Firewall"


def test_dashboard_asks_for_a_firewall_reapply_before_the_reboot(monkeypatch, web):
    # A stale firewall helper after an update makes the next boot start the console loopback-only;
    # the dashboard says so, with the commands, while there is still time to act.
    note = {"why": "w", "text": "Re-apply the firewall before you reboot.", "remote": True,
            "commands": ["sudo bash /rt/config/files/firewall/firewall-apply.sh",
                         "lhpc webserver apply"]}
    monkeypatch.setattr(ControllerService, "firewall_reapply_notice", lambda self, st=None: note)
    client = web(guard=ReadOnlyGuard)
    doc = parse(client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    el = doc.by_id("fw-reapply-notice")
    assert el is not None and "before you reboot" in el.text
    assert [c.text for c in doc.within(el).find("code")] == note["commands"]
    monkeypatch.setattr(ControllerService, "firewall_reapply_notice", lambda self, st=None: None)
    doc = parse(client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    assert doc.by_id("fw-reapply-notice") is None


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_firewall_settings_section_present(web):
    body = web(guard=ReadOnlyGuard).get("/stacks?open=kiss").get_data(as_text=True)
    assert 'id="firewall-row"' in body
    assert 'name="mode" value="secure-default"' in body
    assert 'name="mode" value="compatibility"' in body
    assert "Use recommended settings" in body
    assert "Refresh status" in body
    # deny-default endpoints render their exposure warning
    assert "no password — exposes 4403 to the network" in body


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
@pytest.mark.parametrize(("method", "form"), [pytest.param("GET", True, id="GET"),
                                             pytest.param("HEAD", True, id="HEAD"),
                                             pytest.param("GET", False, id="GET-no-form")])
def test_firewall_configure_get_redirects(web, csrf, method, form):
    """Only a POST configures: a plain GET, and a GET or its automatic HEAD even with a valid token and a
    recommended-settings form, are sent to the firewall row (the guard fails any mutating call)."""
    c = web(guard=ReadOnlyGuard)
    resp = c.open("/firewall/configure", method=method,
                  data={"_csrf": csrf(c), "recommended": "yes"} if form else None)
    assert (resp.status_code, resp.headers.get("Location")) == (302, "/stacks#firewall-row")


# --- GPS: the console and the CLI must never disagree about the position source ------------

def test_gps_card_is_rendered_with_the_global_source(tmp_path, web):
    """GPS is a GLOBAL box setting, so it lives in the LHPC controller row beside Webserver
    and the Firewall — visible on /stacks with no clicks and belonging to no stack.

    It is NOT a daemon setting (the daemon uses no position) and must not be reachable only
    by expanding one stack's settings, which hid it from anyone working on another.
    """
    from lhpc.core.config import save_gps
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    save_gps(svc._paths, source="gpsd", host="192.168.1.5", port=2948)
    svc._invalidate_config()
    body = web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    assert "Position (GPS)" in body, "the card must be on /stacks without expanding anything"
    assert 'name="gps_source"' in body and 'name="gps_host"' in body
    assert "192.168.1.5" in body and "2948" in body
    # In the controller row: after the Firewall section, before the stack list.
    # In the controller row, as a sibling of the Firewall section.
    doc = parse(body)
    assert doc.present("gps-row")
    assert doc.index(doc.by_id("gps-row")) > doc.index(doc.by_id("firewall-row"))


def test_gps_set_requires_csrf(web):
    c = web(guard=ReadOnlyGuard)
    assert c.post("/gps", data={"gps_source": "gpsd"}).status_code == 400


def test_gps_card_reports_a_disabled_source_instead_of_looking_normal(tmp_path, web):
    """A malformed section already disabled position; a card that rendered as if nothing were
    wrong would leave the operator believing GPS works."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text('[gps]\nsource = "bogus"\n')
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    body = web(service_factory=lambda: ReadOnlyGuard(svc)) \
        .get("/stacks?cfg=meshtastic").get_data(as_text=True)
    assert "Position is DISABLED" in body


def test_gps_card_follows_the_webserver_panel_layout(web):
    """The GPS card is a controller-row panel like Webserver and the Firewall, so it uses the
    same shape — `details.advcfg` + status pill, a Settings section, and a `paramgrid dptab`
    table with a help column. A hand-rolled layout looked out of place next to them.

    Every control also carries an accessible name: a bare `<input>` in a table cell is
    announced as an unlabelled text field, which would cost the console its accessibility
    score (see tests/test_form_accessibility.py for the select-specific property check).
    """
    doc = parse(web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True))
    row = doc.by_id("gps-row")
    assert row.tag == "details" and row.has_class("advcfg")
    card = doc.within(row)
    assert card.find("div", class_="ws-sub-wrap")
    table = card.find("table", class_="paramgrid")
    assert table and table[0].has_class("dptab")
    # GPS Monitor (maintainer's decision): the card carries two sub-sections, Monitor FIRST
    # (the live status) and Settings (the form as it was) — the one nested layer this panel
    # has, because status and configuration are different things and the status polls.
    summaries = [s.text.strip().split()[0] for s in card.find("summary") if s.text.strip()]
    assert summaries.index("Monitor") < summaries.index("Settings")
    assert len(card.find("td", class_="dphelp")) >= 6, "each row explains itself"

    # No control may be left without an accessible name.
    for el in card.find("input") + card.find("select"):
        if el["type"] in ("hidden", "submit"):
            continue
        assert el.has_attr("aria-label"), f"unlabelled control: {el.tag} {el.attrs}"


def test_the_gps_card_never_renders_a_coordinate(tmp_path, web):
    """The console is reachable from a browser, a screenshot or a shared session, and
    docs/gps.md promises coordinates are never echoed back. The placeholder may say only
    WHETHER one is set."""
    from lhpc.core.config import save_gps
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    save_gps(svc._paths, source="fixed", fixed_lat="51.4779", fixed_lon="-0.0015", fixed_alt="45")
    svc._invalidate_config()
    body = web(guard=ReadOnlyGuard).get("/stacks").get_data(as_text=True)
    fields = [parse(body).find("input", name=name)[0] for name in ("gps_lat", "gps_lon")]
    assert [f["placeholder"] for f in fields] == ["set — blank keeps it"] * 2             # anchor: both are set
    for coord in ("51.4779", "-0.0015"):
        assert coord not in body, f"{coord} leaked into the page"


def _package_line_lanes(body):
    doc = parse(body)
    [lanes] = [s for s in doc.find("select", name="source") if s["aria-label"] == "Lane for graywolf"]
    return [o["value"] for o in doc.within(lanes).find("option")]


def _package_line_buttons(body):
    """The button labels on the Package line of graywolf's row: the innermost block whose label
    reads "Package" (the actions macro's grouplabel), asserted on structure rather than on a
    character window after the word."""
    doc = parse(body)
    row = doc.within(doc.by_id("stackrow-graywolf"))
    holders = [d for d in row.find("div") if any(s.text == "Package" for s in row.within(d).find("span"))]
    pkg = max(holders, key=doc.index)                        # the innermost one
    return [b.text for b in row.within(pkg).find("button")]


def test_fetched_binary_stack_offers_uninstall_in_the_console(tmp_path, web):
    """The removal actions hung off `has_source`, so a stack whose artifact is FETCHED instead of
    cloned (graywolf) got no Uninstall button at all — while `lhpc uninstall graywolf` worked and
    did remove it. Installable from the console but removable only from a shell is not a state the
    console may leave the operator in."""
    from lhpc.core.services import ControllerService as _CS

    def app_for(root):
        (root / "config" / "stacks").mkdir(parents=True, exist_ok=True)
        return web(service_factory=lambda: _CS(
            system=FakeSystem().system, paths=Paths(runtime_root=root)))

    # NOT built: nothing on disk to remove, so no removal button is offered.
    doc = parse(app_for(tmp_path).get("/stacks?open=graywolf").get_data(as_text=True))
    assert not doc.within(doc.by_id("stackrow-graywolf")).find("input", name="op", value="uninstall")

    # ARTIFACT ON DISK but NOT BUILT (interrupted fetch / stale pin): this is exactly the
    # state where removal is the fix, so Uninstall/Clean must be reachable — REVIEW-FOUND:
    # gating on fully-built hid the buttons here and sent the operator back to a shell.
    root = tmp_path / "partial"
    (root / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = _CS(system=FakeSystem().system, paths=Paths(runtime_root=root))
    comp = svc.stack("graywolf").main_component
    art = root / comp.bin
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_text("#!/bin/sh\n")
    art.chmod(0o755)
    assert svc.unbuilt_components("graywolf") == ["graywolf"]   # NOT built (no marker) ...
    assert svc.fetched_artifacts_present("graywolf") is True    # ... but on disk
    doc = parse(app_for(root).get("/stacks?open=graywolf").get_data(as_text=True))
    assert doc.within(doc.by_id("stackrow-graywolf")).find("input", name="op", value="uninstall")

    # FULLY BUILT: still reachable, of course.
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    marker = svc._lifecycle().source_dir(comp) / comp.build_marker
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(comp))
    svc.build_inputs_path(comp).write_text(svc.build_inputs_text(comp))   # 0.7.0 sidecar
    assert svc.unbuilt_components("graywolf") == []
    body = app_for(root).get("/stacks?open=graywolf").get_data(as_text=True)
    assert 'value="uninstall"' in body


def test_fetched_stack_shows_its_version_and_an_update_when_the_pin_moves(tmp_path, web):
    """A fetched (.deb) stack has no git head, so its row showed no version at all. The build
    marker carries it: the on-disk marker is the INSTALLED version, the manifest's marker the
    PINNED one — mismatch shows 'update → <new pin>' and an Update button (the build op, which
    re-fetches). LIVE-REQUESTED on the graywolf row."""
    from lhpc.core.services import ControllerService as _CS

    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = _CS(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = svc.stack("graywolf").main_component
    marker_dir = tmp_path / "/".join(comp.build_marker.split("/")[:-1])
    marker_dir.mkdir(parents=True, exist_ok=True)
    pinned = comp.build_marker.rsplit("/", 1)[-1][len(".lhpc-built-"):]

    # Nothing installed yet -> no version, no update flag.
    assert svc.fetched_version_state("graywolf") == {"installed": "", "pinned": pinned,
                                                     "has_update": False}
    # Installed at the pin -> version shown, no update.
    (marker_dir / f".lhpc-built-{pinned}").write_text("")
    st = svc.fetched_version_state("graywolf")
    assert st == {"installed": pinned, "pinned": pinned, "has_update": False}
    # LIVE-FOUND: the RENDERED page must NOT show the update pill or an Update button when
    # installed==pinned (Jinja `dict.update` is a truthy method, so a `.update` key check
    # showed both unconditionally). Assert the negative in the actual HTML.
    body_ok = web(service_factory=lambda: svc).get(
        "/stacks?open=graywolf").get_data(as_text=True)
    assert f"deb {pinned}" in body_ok
    assert "update →" not in body_ok, "no update pill when installed==pinned"
    assert "Update" not in _package_line_buttons(body_ok), "no Update to Known working when installed==pinned"
    # The pin moves on (an older install stays on disk) -> update, NAMING the new pin.
    (marker_dir / f".lhpc-built-{pinned}").unlink()
    (marker_dir / ".lhpc-built-0.0.1").write_text("")
    st = svc.fetched_version_state("graywolf")
    assert st == {"installed": "0.0.1", "pinned": pinned, "has_update": True}

    # And the row renders it: version pill + yellow update pill naming the pin + Update button.
    c = web(service_factory=lambda: svc)
    body = c.get("/stacks?open=graywolf").get_data(as_text=True)
    assert "deb 0.0.1" in body
    assert f"update → {pinned}" in body
    assert "Update" in _package_line_buttons(body), "the Package line must offer Update on a pin mismatch"
    assert _package_line_lanes(body) == ["binary", "manual"]


def test_the_settings_card_refusal_does_not_ask_for_two_saves(tmp_path, web, csrf):
    """C08 round 2: the Settings card saves the name AND the mode in one bundle, so its refusal
    (the same shared text) must not tell the operator to save the name first."""
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    c = web()
    tok = csrf(c)
    svc = ControllerService(paths=Paths(runtime_root=tmp_path))
    form = {"_csrf": tok, "radio": "r2"}                                    # W3: the 868 radio's settings
    for f in svc.config_param_fields("meshcore"):
        if f["flag"]:
            continue
        form[f["field"]] = {"mode": "repeater", "repeater_name": ""}.get(f["name"], f["default"])
    r = c.post("/stacks/meshcore/config", data=form)
    assert r.status_code in (302, 303)
    shown = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "needs the repeater&#39;s own node name" in shown or "needs the repeater's own node name" in shown
    assert "Settings → Repeater, &#39;Repeater node name&#39;" in shown or \
        "Settings → Repeater, 'Repeater node name'" in shown
    assert "save the name first" not in shown and "saves both at once" not in shown
    svc._invalidate_config()
    assert svc.meshcore_mode() == "chat"                                     # refused, unchanged


def test_the_meshcore_mode_is_saved_in_settings_only(tmp_path, web, csrf):
    """F31 (his choice A): the stack body has no Mode form any more (its route is gone); the mode is a Settings row,
    the first one, saved with the Settings form (refusals reported, never a start)."""
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    c = web(installed=("meshcore",))
    tok = csrf(c)
    assert c.post("/stacks/meshcore/mode", data={"_csrf": tok, "mode": "repeater"}).status_code in (404, 405)
    body = c.get("/stacks/meshcore/body").get_data(as_text=True)
    assert 'id="stack-mode-meshcore"' not in body
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    refused = svc.save_config("meshcore", {"file_mode": "repeater"})         # the save-time rule, CLI too
    text = refused.summary + " " + " ".join(refused.details)
    assert not refused.ok and "`lhpc config meshcore@r2 repeater_name <name>`" in text     # its instance (W323)
    assert svc.save_config("meshcore", {"file_repeater_name": "Relay", "file_mode": "chat+repeater"}).ok
    page = c.get("/stacks").get_data(as_text=True)
    assert "mode: chat+repeater" in page                                    # the Apps-row pill


# ---- Start means start (Settings is the only place configuration changes) -------------

def _spy_actions(monkeypatch):
    """Record every run_action(apply=True) call as (op, target, kwargs) and stub it."""
    from lhpc.core.services import ControllerService, ActionResult
    calls = []
    orig = ControllerService.run_action
    def spy(self, op, target, apply=False, **k):
        if apply:
            calls.append((op, target, k))
            return ActionResult(True, f"{op} {target} (stub)")
        return orig(self, op, target, apply=apply, **k)
    monkeypatch.setattr(ControllerService, "run_action", spy)
    return calls


def _spy_spawns(monkeypatch, admission="admitted", reason=""):
    """Record every spawn_start_job(op, target, band, stop_owners) call and stub the spawn."""
    from lhpc.core.services import ControllerService
    spawns = []
    def spy(self, op, target, band="", stop_owners=False, cascade=False, rid="", plan_hash=None):
        spawns.append((op, target, band, stop_owners, cascade) + ((rid,) if rid else ()))   # W286: a radio's rid
        return (f"web-{op}-{target}.log" if admission != "blocked" else None), admission, reason
    monkeypatch.setattr(ControllerService, "spawn_start_job", spy)
    return spawns


def _shows_no_flash(response):
    """A full page (200, with the task banner's place) without a flash."""
    doc = parse(response.get_data(as_text=True))
    return response.status_code == 200 and doc.present("task-banner") and not doc.find("p", class_="flash")


def _chat_ready(web, tmp_path):
    """chat installed + built, with an operator callsign the plan accepts."""
    from lhpc.core.services import ControllerService as _CS
    c = _install_chat(web, tmp_path)
    _CS(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).set_operator_identity(
        callsign="XX0XXA")
    return c


def test_routine_start_runs_with_no_page_between(tmp_path, monkeypatch, web, csrf):
    # Click Start -> the plan finds no consequential choice -> the start is spawned as a tracked
    # job -> back where the operator came from at once, without a flash (the task banner shows it). No
    # confirmation page, no per-launch inputs, no synchronous run.
    c = _chat_ready(web, tmp_path)
    calls = _spy_actions(monkeypatch)
    spawns = _spy_spawns(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "chat@r1", "from": "dash"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    assert spawns == [("start", "chat", "", False, False, "r1")] and calls == []       # W2: chat@r1, no band
    assert _shows_no_flash(c.get("/"))


def test_routine_restart_runs_with_no_page_between(tmp_path, monkeypatch, web, csrf):
    _flag_restart(tmp_path)
    c = web(cmdlines={555: ["loraham_chat"]})
    from lhpc.core.services import ControllerService as _CS
    assert _CS(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).set_operator_identity(
        callsign="XX0XXA").ok
    spawns = _spy_spawns(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "restart", "target": "chat@r1"})
    assert r.status_code == 302                                # no stage-1 page
    assert spawns == [("restart", "chat", "", False, False, "r1")]
    assert _shows_no_flash(c.get("/stacks"))


def test_a_crafted_post_with_the_old_launch_fields_changes_nothing(tmp_path, monkeypatch, web, csrf):
    # p_<name>/pf_<name>/dp_<band>_<PARAM>/opt_start_<id>/_save fields are simply not read.
    from lhpc.core.config import load_stack_config
    c = _chat_ready(web, tmp_path)
    spawns = _spy_spawns(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "chat@r1",
                                "confirmed": "yes", "_params": "1", "_save": "all",
                                "_save_then_start": "1", "p_call": "ZZ9ZZZ-1",
                                "p_tx_freq": "434.500", "dp_433_SF": "10",
                                "opt_start_x": "on"})
    assert r.status_code == 302 and len(spawns) == 1
    cfg = load_stack_config(Paths(runtime_root=tmp_path), "chat")
    assert "call" not in cfg and "tx_freq" not in cfg and "dp_433_SF" not in cfg


def test_identity_refusal_sends_the_operator_to_the_settings_row(tmp_path, monkeypatch, web, csrf):
    # No callsign anywhere -> the PLAN refuses before anything runs; the operator lands on the
    # stack's Settings with the offending row marked (`?cfg=` force-open + `?bad=` highlight).
    c = _install_chat(web, tmp_path)
    calls = _spy_actions(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "chat@r1"})
    assert r.status_code == 302 and calls == []
    loc = r.headers["Location"]
    assert "/stacks?" in loc and "cfg=chat" in loc and "bad=f_call" in loc
    assert loc.endswith("#stack-settings-chat")
    page = c.get(loc.split("#")[0]).get_data(as_text=True)
    assert "callsign is required" in page                      # the refusal, flashed
    doc = parse(page)
    sec = doc.by_id("stack-settings-chat")
    assert sec.has_attr("open") and sec["data-force-open"] == "1"     # section force-opened
    marked = [tr for tr in doc.find("tr") if tr.has_class("field-bad")]
    assert len(marked) == 1 and doc.within(marked[0]).find("input", name="f_call")   # the marked row IS the field
    # No persisted refusal state: a second plain page load shows nothing marked.
    again = parse(c.get("/stacks?open=chat").get_data(as_text=True))
    assert not any(tr.has_class("field-bad") for tr in again.find("tr"))


def test_a_refused_plan_flashes_where_the_operator_came_from(tmp_path, monkeypatch, web, csrf):
    from lhpc.core.services import ControllerService, ActionResult
    c = _chat_ready(web, tmp_path)
    monkeypatch.setattr(ControllerService, "run_action",
                        lambda self, op, target, apply=False, **k: ActionResult(
                            False, "Cannot start 'chat': radio hardware not set",
                            details=["  set it under Settings"]))
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "chat@r1", "from": "dash"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    page = c.get("/").get_data(as_text=True)
    assert "radio hardware not set" in page and "set it under Settings" in page


def test_the_confirm_page_names_the_daemon_by_radio(tmp_path, monkeypatch, web, csrf):
    # Finding 140: Stop owner(s) & start stops the daemon on the held band only — the page says so,
    # in the order the stops run (the app first). Stubbed: the plan (its blocker list).
    from lhpc.core.services import ActionResult, ControllerService
    plan = ActionResult(True, "Run plan for 'daemon'.", data={"changes": 1, "blockers": [
        {"resource": "loraham.radio.r2", "holder_stack": "daemon", "holder": "loraham-daemon",
         "band": "868"},
        {"resource": "loraham.radio.r2", "holder_stack": "meshcore", "holder": "meshcore-node",
         "band": "868"}]})
    monkeypatch.setattr(ControllerService, "run_action", lambda self, op, target, **kw: plan)
    binp = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    binp.parent.mkdir(parents=True); binp.write_text("#!/bin/sh\n")      # installed: no redirect
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": "start", "target": "daemon@r2",
                                "from": "dash"})
    body = r.get_data(as_text=True)
    line = next(l for l in body.splitlines() if "is required to run this stack" in l)
    assert "meshcore@r2" in line and "daemon@r2" in line and line.index("meshcore") < line.index("daemon")   # G1-C60


def test_a_resource_conflict_asks_for_the_minimal_confirmation(tmp_path, monkeypatch, web, csrf):
    # meshtastic owns the 868 radio -> starting the daemon on 868 needs "Stop owner(s) & start":
    # the ONE consequential choice that still gets a page (Start lower right, Cancel lower left).
    binp = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    binp.parent.mkdir(parents=True); binp.write_text("#!/bin/sh\n")
    # K6 (13.12.5): no band marker; a running meshtastic whose launch band no record tells holds every band
    # (instances.launch_bands: the fail-safe), so 868 is held without any setup of its band.
    c = web(cmdlines={200: ["meshtasticd"]})
    spawns = _spy_spawns(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "daemon@r2",
                                "from": "dash"})
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and spawns == []
    assert "Confirm: start" in body and "held by <strong>meshtastic</strong>" in body
    assert 'name="stop_owners" value="yes"' in body
    assert "Stop owner(s) &amp; start</button>" in body
    assert any(a["href"] == "/" and a.text == "Cancel" for a in parse(body).find("a"))   # back to the Dashboard
    assert 'name="p_' not in body and "Stack parameters" not in body
    r2 = c.post("/action", data={"_csrf": tok, "op": "start", "target": "daemon@r2",
                                 "confirmed": "yes", "stop_owners": "yes"})
    assert r2.status_code == 302
    assert spawns == [("start", "daemon", "", True, False, "r2")]


def test_a_restart_that_takes_dependents_down_asks_first(tmp_path, monkeypatch, web, csrf):
    # The daemon's stop force-cascades its running dependents: a routine Restart must not take
    # other stacks down silently -> the combined restart plan carries the stop-side collateral
    # and the web asks; an isolated restart runs directly.
    import os
    b = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    b.parent.mkdir(parents=True); b.write_text("#!/bin/sh\n"); os.chmod(b, 0o755)
    rdy = b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
    def factory():
        return ControllerService(system=FakeSystem(
            cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["loraham_chat"]},
            unix_replies={"/fake/state/loraham/loraconf-r1.sock": rdy}).system,
            paths=Paths(runtime_root=tmp_path))
    assert factory().set_operator_identity(callsign="XX0XXA").ok
    c = web(service_factory=factory)
    spawns = _spy_spawns(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "restart", "target": "daemon@r1"})
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and spawns == []
    assert "Confirm: restart" in body and "Other running stacks depend on this" in body
    assert "chat" in body and "Stop dependents &amp; restart</button>" in body
    r2 = c.post("/action", data={"_csrf": tok, "op": "restart", "target": "daemon@r1", "confirmed": "yes",
                                 "cascade": "yes"})
    assert r2.status_code == 302 and spawns == [("restart", "daemon", "", False, True, "r1")]   # consent travels


def test_start_daemon_only_on_a_band(tmp_path, monkeypatch, web, csrf):
    # The dash "Start daemon (868 only)" posts op=start target=daemon band=868 -> runs on 868.
    binp = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    binp.parent.mkdir(parents=True); binp.write_text("#!/bin/sh\n")
    c = web()
    spawns = _spy_spawns(monkeypatch)
    tok = csrf(c)
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "daemon@r2",
                                "from": "dash"})
    assert r.status_code == 302
    assert spawns == [("start", "daemon", "", False, False, "r2")]
    assert 'name="p_radio"' not in c.get("/").get_data(as_text=True)


def test_daemon_stop_confirm_shows_band(tmp_path, web, csrf):
    # The daemon STOP keeps its confirmation (band collateral); a START has no page any more.
    bind = tmp_path / "src" / "loraham-daemon" / "loraham_daemon"
    bind.mkdir(parents=True)
    (bind / "loraham_daemon").write_text("#!bin")
    client = web()
    token = csrf(client)
    r = client.post("/action", data={"_csrf": token, "op": "stop", "target": "daemon@r1"})   # G1-W2 4: an instance
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Confirm: stop" in body and "daemon 433" in body
    assert "Cancel</a>" in body and "Apply stop</button>" in body


def test_stack_start_launches_each_component_with_its_own_saved_values(tmp_path, monkeypatch, web):
    # Colliding param names across components: the SAVED component-scoped values launch per
    # component and render each component's own config file (no per-launch inputs involved).
    from lhpc.core.lifecycle import Lifecycle, StartLaunch
    m, _c = _collide_app(web, tmp_path)
    svc = ControllerService(manifest_path=m, system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    assert svc.save_config_bundle("ostack2", values={"tgt.rp": "RP-T", "dep.rp": "RP-D",
                                                     "uniq": "U-FLAT",
                                                     "file_tgt.fp": "FP-T", "file_dep.fp": "FP-D"}).ok
    seen = {}
    def stub(self, stack, comp, cfg, band="", **_scope):
        seen[comp.id] = dict(cfg)
        return StartLaunch(True, "log", "")
    monkeypatch.setattr(Lifecycle, "start", stub)
    assert svc.start("ostack2", apply=True).ok                                # what the job runs
    assert seen["tgt"]["rp"] == "RP-T" and seen["dep"]["rp"] == "RP-D"         # launched per component
    files = tmp_path / "config" / "files"
    assert "FP=FP-T" in (files / "tgt.conf").read_text()                      # own generated config
    assert "FP=FP-D" in (files / "dep.conf").read_text()
    assert not (files / "sib.conf").exists()                                  # sibling never generated


def test_the_removed_settings_panel_stays_removed(web):
    """The in-page settings modal was replaced by the server-rendered Settings section. Its
    template and script must not come back: two renderers for one surface is how the two drift.

    The first half is a negative invariant over the source tree (no driven path can prove a
    file is absent); its behavioural twin is the second half — the rendered pages load no such
    script."""
    base = repo_paths.REPO / "lhpc" / "adapters" / "web"
    assert not (base / "templates" / "_stack_params.html").exists()
    assert not (base / "static" / "stackparams.js").exists()
    assert "stackparams.js" not in (base / "templates" / "base.html").read_text()
    c = web(guard=ReadOnlyGuard)
    for path in ("/", "/stacks", "/stacks?open=daemon&cfg=daemon"):
        srcs = [s["src"] or "" for s in parse(c.get(path).get_data(as_text=True)).find("script")]
        assert srcs and not any(s.split("?")[0].endswith("stackparams.js") for s in srcs), path


def test_a_blocked_spawn_flashes_and_a_pending_one_does_not(tmp_path, monkeypatch, web, csrf):
    c = _chat_ready(web, tmp_path)
    tok = csrf(c)
    _spy_spawns(monkeypatch, admission="blocked", reason="a start of 'chat' is already in progress")
    r = c.post("/action", data={"_csrf": tok, "op": "start", "target": "chat@r1", "from": "dash"})
    assert r.status_code == 302
    assert "already in progress" in c.get("/").get_data(as_text=True)
    _spy_spawns(monkeypatch, admission="pending")
    c.post("/action", data={"_csrf": tok, "op": "start", "target": "chat@r1", "from": "dash"})
    assert _shows_no_flash(c.get("/"))                         # the task banner says it


def test_a_pending_build_flashes_admission_not_yet_confirmed(monkeypatch, web, csrf):
    # The Build page's own flash for a spawn whose admission is pending (the start page's twin is the test above).
    monkeypatch.setattr(ControllerService, "install_dep_gate", lambda self, target, source="": {"block": [], "warn": []})
    monkeypatch.setattr(ControllerService, "spawn_web_job",
                        lambda self, op, target, source="pinned": ("build-kiss.log", "pending", ""))
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": "build", "target": "kiss", "source": "pinned",
                                "confirmed": "yes"}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "build starting — not confirmed running yet; watch the live output below." in body


def test_the_dashboard_lists_the_meshtastic_cli_with_its_launch_line(tmp_path, monkeypatch, web):
    from lhpc.core import config as _cfg
    from lhpc.core.model import RunState
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham"); svc._invalidate_config()
    launch_band_fixture.set_launch_band(svc, "meshtastic", "868")
    cli = svc.stack("meshtastic").component("meshtastic-cli")
    assert svc.optional_role(cli) == "listed"                        # run on demand, no tick
    assert "lhpc meshtastic --help" in svc.manual_start_command(cli)
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == "meshtastic":
            ss.components["meshtastic"].run_state = RunState.RUNNING
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    page = web(service_factory=lambda: svc).get("/").get_data(as_text=True)
    assert "Meshtastic CLI" in page and 'data-copy="runc-meshtastic-cli-r2"' in page
    assert "lhpc meshtastic --help" in page
    assert "Use the meshtastic CLI through lhpc" not in page


def test_deferred_webserver_apply_is_announced_on_every_page_until_the_firewall_runs(monkeypatch, web):
    # A Webserver Apply the firewall gate deferred is not a one-off flash: every page carries the
    # notice with the click path (Firewall → Apply & commands) until the marker is cleared.
    monkeypatch.setattr(ControllerService, "webserver_apply_pending", lambda self: True)
    client = web(guard=ReadOnlyGuard)
    for path in ("/", "/stacks", "/auto-install"):
        body = client.get(path, headers={"Host": "127.0.0.1"}).get_data(as_text=True)
        assert 'id="fw-pending-notice"' in body, path
        assert "open=firewall" in body and "fw=apply" in body and "#firewall-apply" in body, path
    monkeypatch.setattr(ControllerService, "webserver_apply_pending", lambda self: False)
    body = client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True)
    assert 'id="fw-pending-notice"' not in body


def test_the_notice_link_opens_the_firewall_apply_section(web):
    # The link's query opens the Firewall row AND its Apply & commands section (server-rendered
    # `open` + data-force-open, which the stacks script resolves to the nested target).
    client = web(guard=ReadOnlyGuard)
    doc = parse(client.get("/stacks?open=firewall&fw=apply", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    for id_ in ("firewall-apply", "firewall-row"):
        assert doc.by_id(id_).has_attr("open") and doc.by_id(id_)["data-force-open"] == "1", id_
    doc = parse(client.get("/stacks?open=firewall", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    assert doc.present("firewall-apply") and not doc.by_id("firewall-apply").has_attr("open")


_KISS_PROC = ["loraham-kiss-tnc", "--radio", "433"]
_GRAYWOLF_PROC = ["graywolf", "state/graywolf/graywolf.db"]


def _band_column(web, tmp_path, running):
    """The dashboard's 433 column with the given stacks REALLY running (their processes on the
    fake, their band markers set, a configured radio so the band cards render) — the real
    `radio_overview()`, not a hand-built copy of its shape."""
    from lhpc.core import config as _cfg
    paths = Paths(runtime_root=tmp_path)
    _cfg.save_hardware_setup(paths, "loraham")
    procs = {"kiss": _KISS_PROC, "graywolf": _GRAYWOLF_PROC}
    svc = ControllerService(system=FakeSystem(cmdlines_data={100 + i: procs[s] for i, s in enumerate(running)}).system,
                            paths=paths)
    for sid in running:
        launch_band_fixture.set_launch_band(svc, sid, "433")
    assert [s["id"] for r in svc.radio_overview() if r["band"] == "433" for s in r["running"]] == list(running)
    doc = parse(web(service_factory=lambda: svc).get("/").get_data(as_text=True))
    return doc, doc.within(doc.find("div", **{"data-radio-band": "433"})[0])


def test_the_running_card_rules_off_one_stack_from_the_next(tmp_path, web):
    """Two stacks sharing a radio ran together as one wall of text. A rule separates them —
    BETWEEN the entries only: never above the first, never below the last, and never in a card
    that shows a single stack (a trailing rule reads as 'something is missing here')."""
    doc, col = _band_column(web, tmp_path, ("kiss", "graywolf"))
    stacks, rules = col.find("details", class_="runstack"), col.find("hr")
    assert len(stacks) == 2 and len(rules) == 1, "one rule between two stacks"
    assert doc.index(stacks[0]) < doc.index(rules[0]) < doc.index(stacks[1]), \
        "the rule sits between the two stacks, never above the first or after the last"

    doc, col = _band_column(web, tmp_path, ("kiss",))
    assert len(col.find("details", class_="runstack")) == 1
    assert not col.find("hr"), "a single running stack needs no separator"


def test_an_inline_update_that_needs_a_build_starts_the_detached_build(web, csrf, monkeypatch):
    """The console runs an update inline, so it never builds inside the request: it starts the
    build the updated stack needs as its detached build job and opens that job's live log."""
    from lhpc.core.service_base import ActionResult
    seen = {}

    def _update(self, target="", apply=False, source="pinned",
                build=True, **_kw):
        if apply:
            seen["build"] = build
            return ActionResult(True, "Update applied for 'kiss'.", data={"needs_build": ["kiss"]})
        return ActionResult(True, "plan", data={"changes": 1})

    def _spawn(self, op, target, source="pinned"):
        seen["spawn"] = (op, target)
        return "build-kiss.log", "admitted", ""
    monkeypatch.setattr(ControllerService, "update", _update)
    monkeypatch.setattr(ControllerService, "spawn_web_job", _spawn)
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": "update", "target": "kiss",
                                "source": "pinned", "confirmed": "yes"})
    assert seen == {"build": False, "spawn": ("build", "kiss")}
    assert r.status_code == 302 and "/logs/kiss" in r.headers["Location"]


def test_an_inline_update_whose_build_job_is_refused_ends_as_the_clis_failed_build(
        web, csrf, monkeypatch):
    """The console's update must end like the CLI's: a build that cannot start is the failed
    outcome *needs-rebuild* with its one command, shown as an error — not a warning on a
    success."""
    from lhpc.core.service_base import ActionResult

    def _update(self, target="", apply=False, source="pinned",
                build=True, **_kw):
        if apply:
            return ActionResult(True, "Update applied for 'kiss'.", data={"needs_build": ["kiss"]})
        return ActionResult(True, "plan", data={"changes": 1})
    monkeypatch.setattr(ControllerService, "update", _update)
    monkeypatch.setattr(ControllerService, "spawn_web_job",
                        lambda self, op, target, source="pinned":
                        ("", "blocked", "an uninstall is pending"))
    c = web()
    body = c.post("/action", data={"_csrf": csrf(c), "op": "update", "target": "kiss",
                                   "source": "pinned", "confirmed": "yes"},
                  follow_redirects=True).data.decode()
    cls = _flash_classes(body, "needs-rebuild")
    assert "depnote-bad" in cls and "depnote-ok" not in cls and "depnote-warn" not in cls
    assert "lhpc build kiss --yes" in body and "an uninstall is pending" in body


@pytest.mark.parametrize("busy, started, waits", [
    ("", ["meshtastic-bridge", "meshtastic-web"], ["kiss"]),
    ("meshtastic-web", ["meshtastic-bridge"], ["meshtastic-web", "kiss"])], ids=["each part", "the second is refused"])
def test_an_inline_update_starts_a_job_for_each_part_of_a_stack_and_names_what_is_left(web, csrf, monkeypatch, busy, started, waits):
    from lhpc.core.service_base import ActionResult
    asked = []

    def _spawn(self, op, target, source="pinned", pins=None):
        asked.append(target)
        return (None, "blocked", "a task runs") if target == busy else (f"build-{target}.log", "admitted", "")
    monkeypatch.setattr(ControllerService, "update", lambda self, target="", apply=False, **_kw: ActionResult(
        True, "Update applied.", data={"needs_build": ["meshtastic-bridge", "meshtastic-web", "kiss"]} if apply else {"changes": 1}))
    monkeypatch.setattr(ControllerService, "spawn_web_job", _spawn)
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": "update", "target": "meshtastic", "source": "pinned", "confirmed": "yes"})
    assert asked == ["meshtastic-bridge", "meshtastic-web"] and r.headers["Location"].endswith("job=build-meshtastic-bridge.log")
    done, left = (f.text for f in parse(c.get("/stacks").get_data(as_text=True)).find("p", class_="flash"))
    assert re.findall(r"'(\S+)'", done) == started
    assert re.findall(r"lhpc build \S+ --yes", left) == [f"lhpc build {t} --yes" for t in waits]


def test_the_graywolf_note_names_the_kiss_instance_for_rx_only(web):
    # A bare `lhpc config kiss rx_only on` is refused with two radios (W323); rx_only is set per radio.
    page = web().get("/stacks?open=graywolf").get_data(as_text=True)
    assert "RX-only is set on the kiss stack, per radio (`lhpc config kiss@&lt;rid&gt; rx_only on`)" in page
    assert "`lhpc config kiss rx_only on`" not in page
