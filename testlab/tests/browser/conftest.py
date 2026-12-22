"""Browser lane: headless Chromium (Playwright) over the same real lab server the
acceptance lane uses. Doubly gated — LHPC_BROWSER=1 AND a usable playwright+chromium —
so the default lane and boxes without the browser skip with a reason. Under CI (`CI` is 1 or true)
the lane, once asked for with LHPC_BROWSER=1, FAILS without them: CI provides Chromium, so
its absence there is a broken lane, not a reason to skip (test rule E7)."""
from __future__ import annotations

import os

import pytest
from lhpc_testlab.testing import LabServer, unexpected_console_errors


def _browser_ready() -> str:
    if os.environ.get("LHPC_BROWSER") != "1":
        return "browser lane is opt-in: set LHPC_BROWSER=1"
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "playwright not installed (pip install -e .[browser])"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()          # emulated/partial chromium dies HERE,
            page = ctx.new_page()                # not at launch — exercise the full path
            page.goto("about:blank")
            ctx.close()
            browser.close()
    except Exception as exc:
        return f"chromium not usable ({exc}) — run `playwright install --with-deps chromium`"
    return ""


_CI_BROKEN = pytest.StashKey[str]()


def _under_ci() -> bool:
    """`CI` names a CI run only as 1 or true (any case); unset, empty, 0 or false is a local run."""
    return os.environ.get("CI", "").lower() in ("1", "true")


def pytest_collection_modifyitems(config, items):
    reason = _browser_ready()
    if not reason:
        return
    if _under_ci() and os.environ.get("LHPC_BROWSER") == "1":
        config.stash[_CI_BROKEN] = reason          # failed per test below: a collection-hook failure aborts the whole run
        return
    skip = pytest.mark.skip(reason=reason)
    for item in items:
        if "tests/browser" in str(item.fspath).replace("\\", "/"):
            item.add_marker(skip)


def pytest_runtest_setup(item):
    reason = item.config.stash.get(_CI_BROKEN, "")
    if reason:
        pytest.fail(f"browser lane under CI: {reason}; CI must provide Chromium (test rule E7)", pytrace=False)


# The stacks the browser files address by their Apps row (`stackrow-<sid>`): installed once on the shared lab, so
# the Apps page lists them (it lists only installed stacks). daemon: the lab's reset adopts it already.
LAB_INSTALLED = ("daemon", "kiss", "meshcom", "meshcore")


def every_stack() -> tuple:
    """Copy of tests/seams.py's every_stack: every stack id of the shipped manifest; a test that walks every Apps row
    seeds them all (`flask_page(installed=every_stack())`)."""
    from lhpc.core.manifest import load_manifest
    return tuple(s.id for s in load_manifest())


def seed_installed(root, *sids, git=False) -> set:
    """Copy of tests/seams.py's seed_installed (tests/ is not on this suite's path): stacks `sids` installed under the
    runtime root `root` as the service reads them: a sourced main's source directory (the service's own Paths resolve
    it) in the returned set, a FakeSystem's `paths` (with `git`, also its `.git`); a source-less main's `build_root`
    made on the real disk."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    paths = Paths(runtime_root=root)
    svc, out = ControllerService(system=FakeSystem().system, paths=paths), set()
    for sid in sids:
        main = svc.stack(sid).main_component
        if main.source:
            src = str(paths.resolve_source(main.source.path))
            out |= {src, f"{src}/.git"} if git else {src}
        else:
            paths.under(*main.build_root.split("/")).mkdir(parents=True, exist_ok=True)
    return out


@pytest.fixture(scope="session")
def lab(tmp_path_factory):
    from pathlib import Path
    root = tmp_path_factory.mktemp("browserlab") / "runtime"
    server = LabServer(root)
    server.init_and_reset()                    # init refuses a non-empty root: seed after it, before the start
    for d in seed_installed(root, *LAB_INSTALLED):
        Path(d).mkdir(parents=True, exist_ok=True)
    server.start()
    yield server
    server.stop()


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture()
def page(browser, lab):
    """A fresh page per test that FAILS the test on any JS console error."""
    context = browser.new_context()
    pg = context.new_page()
    errors: list[str] = []
    pg.on("console", lambda msg: errors.append(msg.text)
          if msg.type == "error" else None)
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    pg.lab_base = lab.base
    yield pg
    context.close()
    assert not errors, f"JS console errors: {errors}"


@pytest.fixture()
def seeded_rf_logs(lab):
    """The RF logs rflog.js is proved over, written fresh for each test: a two-segment
    plaintext kiss log (an older rotated segment and the live one) and a one-record meshtastic
    log, the stack whose payloads are encrypted. `meshtastic_record` is that record exactly as
    the plain API serves it — fetched here, in Python, so a route handler that answers the
    decoded API never has to call back into the page for it."""
    import json
    import urllib.request  # rule-4: lab-local server
    from types import SimpleNamespace

    logs = lab.root / "logs"
    logs.mkdir(exist_ok=True)
    older = '2026-09-12T16:00:00.000Z RX rssi=-90.00 snr=2.00 len=3 hex=aabbcc ascii="..."'
    newer = ('2026-09-12T16:01:00.000Z TX rssi=- snr=- len=3 outcome=ok '
             'tnc2="G0ABC>APRS:hello" hex=112233 ascii="..."')
    (logs / "rf-kiss.log.1").write_text(older + "\n")
    (logs / "rf-kiss.log").write_text(newer + "\n")
    (logs / "r2").mkdir(exist_ok=True)                   # stage L5: the 868 radio's own daemon RF log (W7-8a)
    (logs / "r2" / "rf-daemon.log").write_text(newer + "\n")
    (logs / "rf-meshtastic.log").write_text(
        '{"timestamp":1789228997,"rssi":-67,"snr":11.25,"from":1,"to":4294967295,'
        '"size":4,"bytes":"01020304"}\n')
    with urllib.request.urlopen(lab.base + "/api/rflog/meshtastic?job=rf-meshtastic.log",  # rule-4: lab-local server
                                timeout=10) as r:
        record = json.loads(r.read())["records"][0]
    return SimpleNamespace(dir=logs, older=older, newer=newer, meshtastic_record=record)


@pytest.fixture()
def flask_page(browser, tmp_path, monkeypatch):
    """A factory: a real Chromium page over the console app itself (no lab), for pages the lab cannot set up. Like
    `page`, it FAILS the test on any JS console error or page error of a page it opened, named with its URL, except the
    ones `allowed_errors` names (`(text substring, URL path regex)` pairs: an error the test itself provokes)."""
    errors: list[tuple[str, str]] = []
    allowed: list[tuple[str, str]] = []
    contexts = []                                     # closed at teardown, also when the test failed before its close

    def make(*, choices=True, activity=False, path="/hardware/radio/r3", unix_replies=None, api=None, cmdlines=None,
             listeners=(), allowed_errors=(), context_options=None, clock=False, run_posts=False, installed=(),
             init_script=None, files=None):
        """A real Chromium page over the console app (no lab): every request of the page is answered by a Flask test
        client on a runtime with a USB radio r3. `unix_replies`: the fake daemon sockets' replies (a radio whose daemon
        answers is up); `api`: {path: JSON} answered in place of the app (a live poll's reply); `cmdlines` and
        `listeners`: the fake processes and TCP listeners (a running stack). `context_options`: extra browser context
        options (a touch device: has_touch, is_mobile, viewport); `clock`: the page's clock installed before it loads
        (the test then pauses and moves it; "paused": already paused before the load, so the load's timers start on a
        known grid); `installed`: stack ids seeded installed (seed_installed); `init_script`: a
        script run in each document before the page's own (a hidden tab, a request count); `files`: {path: text} of the
        fake box, which the test may change while the page is open. Returns (page, posts): `posts` collects each POST the
        page sends; `run_posts` hands each POST to the app too (its answer or redirect is served), else it is captured, not run."""
        import json
        from urllib.parse import urlsplit

        from lhpc.adapters.web.app import create_app
        from lhpc.core import radio_start, radios, usb_flow
        from lhpc.core.paths import Paths
        from lhpc.core.probes.backends import FakeSystem
        from lhpc.core.services import ControllerService
        from lhpc.core.usb_access import Probe
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "config" / "radios.toml").write_text(radios.render((
            radios.Radio("r1", "low", "loraham", "433"),
            radios.Radio("r3", "mstick", "meshstick-1262", "868", usb_serial="MSTICK01"))))
        items = (usb_flow.Choice("1-1.3", "MSTICK01", True, "port 1-1.3: serial MSTICK01", ""),
                 usb_flow.Choice("1-2", "MSTICK02", True, "port 1-2: serial MSTICK02", "")) if choices else ()
        monkeypatch.setattr(usb_flow, "usb_choices", lambda found, m: usb_flow.Choices(Probe.PRESENT, "", items))
        if activity:
            real = radio_start.radio_detail
            monkeypatch.setattr(radio_start, "radio_detail", lambda svc, rid: {**real(svc, rid), "activity": ["daemon"],
                                                                               "stop_first": "stop its daemon"})
        system = FakeSystem(unix_replies=unix_replies or {}, cmdlines_data=cmdlines or {},
                            listeners=list(listeners), files={} if files is None else files, paths=seed_installed(tmp_path, *installed)).system
        client = create_app(service_factory=lambda: ControllerService(system=system,
                                                                      paths=Paths(runtime_root=tmp_path))).test_client()
        posts = []

        def handle(route, request):
            u = urlsplit(request.url)
            path = u.path + ("?" + u.query if u.query else "")
            if u.path in (api or {}):
                route.fulfill(status=200, content_type="application/json", body=json.dumps(api[u.path]))
                return
            if request.method == "POST":
                posts.append((u.path, request.post_data or ""))
                if not run_posts:
                    route.fulfill(status=200, body="posted")          # captured, not run
                    return
                resp = client.post(path, data=request.post_data or "",
                                   content_type=request.headers.get("content-type", ""))
            else:
                resp = client.get(path)
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                # Chromium does not route a redirect's follow-up request (it would reach the real port 9): the hop is
                # served as an immediate refresh to the app's Location, its fragment included (UI-REORG c3)
                from html import escape
                route.fulfill(status=200, content_type="text/html",
                              body=f'<meta http-equiv="refresh" content="0;url={escape(resp.headers["Location"])}">')
                return
            route.fulfill(status=resp.status_code, body=resp.get_data(),
                          headers={k: v for k, v in resp.headers.items() if k.lower() != "content-length"})
        context = browser.new_context(**{"viewport": {"width": 1280, "height": 900}, **(context_options or {})})
        contexts.append(context)
        context.route("http://127.0.0.1:9/**", handle)
        page = context.new_page()
        if clock == "paused":                # only the test moves the page's time, from before the load on
            now = page.evaluate("() => Date.now()") / 1000   # the real time, in SECONDS (Playwright's unit)
            page.clock.install(time=now - 60)    # a minute back: a runner's stall cannot put the pause in the past
            page.clock.pause_at(now + 1)
        elif clock:
            page.clock.install()
        if init_script:
            page.add_init_script(init_script)
        allowed.extend(allowed_errors)
        page.on("console", lambda msg: errors.append((msg.text, (msg.location or {}).get("url", "")))
                if msg.type == "error" else None)
        page.on("pageerror", lambda exc: errors.append((str(exc), "")))
        page.goto("http://127.0.0.1:9" + path, wait_until="load")
        return page, posts
    yield make
    for context in contexts:
        context.close()                               # a no-op for one the test closed itself
    bad = unexpected_console_errors(errors, allowed)
    assert not bad, f"JS console errors: {bad}"


@pytest.fixture()
def set_radios(tmp_path):
    """Changes the hardware list of a `flask_page` runtime under an open page: `set_radios(page, rows)` leaves the page,
    writes `rows` (none: no list, a fresh install) and opens the same URL again. Each radio column polls
    /api/daemon/<rid> every 3 s, and a poll landing between a rewrite and a reload is a 404 for a radio that is no longer
    listed (a console error, which fails the test); a page that is not open sends none."""
    from lhpc.core import radios

    def rewrite(page, rows=()):
        url = page.url
        page.goto("about:blank")
        listed = tmp_path / "config" / "radios.toml"
        if rows:
            listed.write_text(radios.render(tuple(rows)))
        else:
            listed.unlink(missing_ok=True)
        page.goto(url, wait_until="load")
    return rewrite
