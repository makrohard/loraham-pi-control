"""The console's slow polls, in a real browser: the dashboard asks whether anything structural
changed every 10 s (every 2 s while an interactive start is pending), and a log page asks for new
lines every 3 s (UI-REORG c6; was 5 s). A live page asks nothing while its tab is hidden and once at once when
it shows.

Each poll is counted at its route; time is Playwright's clock, advanced by the test and never
slept through. What is asserted is the number of requests in a window.
"""
from __future__ import annotations

import json
import os

import pytest


def _settle(page):
    """Every request the page issued before this call has reached its route handler."""
    assert page.evaluate("() => fetch('/__settled__').then(r => r.status)") == 204


def _count(page, pattern, answer=None):
    seen = {"n": 0}

    def handler(route):
        seen["n"] += 1
        if answer is None:
            route.continue_()
        else:
            answer(route)
    page.route(pattern, handler)
    return seen


def _paused_clock(page):
    """Playwright's clock, paused before the page loads: installed alone it runs with real time, and the real time a
    load and a settle take counts into the test's windows (a 10 s / 3 s poll fired inside "9.9 s" / "2.9 s" on a
    busy run: train A testlab 44525282762)."""
    now = page.evaluate("() => Date.now()") / 1000      # the real time, in SECONDS (Python Playwright's unit)
    page.clock.install(time=now - 60)    # a minute back: a busy runner's stall cannot put the pause below in the past
    page.clock.pause_at(now + 1)          # paused: only the test moves the page's time


def _open_dashboard(page, pending=False):
    _paused_clock(page)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))
    # "nothing structural changed": the answer never reloads the page under the test
    sig = _count(page, "**/api/dash-signature", lambda route: route.fulfill(
        status=200, content_type="application/json", body="null"))
    page.route("**/api/daemon/*", lambda route: route.fulfill(
        status=200, content_type="application/json", body='{"reachable": false}'))
    if pending:
        # The page marks a pending interactive start on the cards container it renders; set it before any
        # script runs, as the server does then.
        page.add_init_script(
            "new MutationObserver(() => { const g = document.getElementById('dashcards');"
            " if (g) g.setAttribute('data-pending-interactive', '1'); })"
            ".observe(document, {childList: true, subtree: true});")
    page.goto(page.lab_base + "/", wait_until="load")
    _settle(page)
    assert sig["n"] == 0
    return sig


def test_the_dashboard_checks_for_structural_changes_every_10_s(page):
    sig = _open_dashboard(page)
    page.clock.run_for(9900)
    _settle(page)
    assert sig["n"] == 0
    page.clock.run_for(200)
    _settle(page)
    assert sig["n"] == 1
    page.clock.run_for(10000)
    _settle(page)
    assert sig["n"] == 2


def test_a_hidden_dashboard_checks_for_no_structural_change(page):
    sig = _open_dashboard(page)
    page.evaluate(_HIDE, True)
    page.clock.run_for(30000)
    _settle(page)
    assert sig["n"] == 0
    page.evaluate(_HIDE, False)
    page.clock.run_for(10000)
    _settle(page)
    assert sig["n"] == 1


def test_while_a_start_is_pending_the_dashboard_checks_every_2_s(page):
    sig = _open_dashboard(page, pending=True)
    page.clock.run_for(2100)
    _settle(page)
    assert sig["n"] == 1
    page.clock.run_for(2000)
    _settle(page)
    assert sig["n"] == 2


def _open_log(page, path, pattern):
    """Each read is answered here with its number ("answer <n>" in the log box, or an RF log's notice), so a test can
    wait until the page has rendered it: a poller asks nothing while its read is out (test_poller_in_flight.py)."""
    _paused_clock(page)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))

    def answer(route):
        text = f"answer {seen['n']}"
        body = {"records": [], "error": text, "running": True} if "/api/rflog/" in route.request.url else \
            {"lines": [text], "running": True}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    seen = _count(page, pattern, answer)
    page.goto(page.lab_base + path, wait_until="load")
    _settle(page)
    assert seen["n"] == 1                          # the first read at load
    _answered(page, 1)
    return seen


def _answered(page, n):
    """The page has rendered read `n`'s answer: that read is no longer out."""
    page.wait_for_function("t => ['logbox', 'rf-notice'].some(id => document.getElementById(id).textContent === t)",
                           arg=f"answer {n}", timeout=15000)


def test_a_process_log_asks_for_new_lines_every_3_s(page):
    seen = _open_log(page, "/logs/loraham-kiss-tnc", "**/api/logs/**")
    page.clock.run_for(2900)
    _settle(page)
    assert seen["n"] == 1
    page.clock.run_for(200)
    _settle(page)
    assert seen["n"] == 2


def test_an_rf_log_asks_for_new_records_every_3_s(page, seeded_rf_logs):
    seen = _open_log(page, "/logs/loraham-kiss-tnc?job=rf-kiss.log", "**/api/rflog/**")
    page.clock.run_for(2900)
    _settle(page)
    assert seen["n"] == 1
    page.clock.run_for(200)
    _settle(page)
    assert seen["n"] == 2


_HIDE = ("h => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => h});"
         " document.dispatchEvent(new Event('visibilitychange')); }")


@pytest.mark.parametrize("path, pattern", [("/logs/loraham-kiss-tnc", "**/api/logs/**"),
                                           ("/logs/loraham-kiss-tnc?job=rf-kiss.log", "**/api/rflog/**")])
def test_a_log_page_asks_nothing_while_its_tab_is_hidden_and_once_at_once_when_shown(page, seeded_rf_logs,
                                                                                    path, pattern):
    # G2-UXM B1 (plan s13): a page-level poller stops while the tab is hidden; shown, it resumes its 3 s cadence
    # from the request it makes at once (a25 c17 B1: never a shorter gap). Hidden at +1 s, shown at +10 s: off the
    # load's 3 s grid, so an interval kept from the load would tick 2 s after the show (a25 c17 r2 B1)
    seen = _open_log(page, path, pattern)
    page.clock.run_for(1000)
    page.evaluate(_HIDE, True)                                          # a background tab
    page.clock.run_for(9000)
    _settle(page)
    assert seen["n"] == 1                                               # nothing while hidden
    page.evaluate(_HIDE, False)                                         # in front again: one request at once
    _settle(page)
    assert seen["n"] == 2
    _answered(page, 2)
    page.clock.run_for(2900)                                            # then the 3 s cadence from that request
    _settle(page)
    assert seen["n"] == 2
    page.clock.run_for(200)
    _settle(page)
    assert seen["n"] == 3


def _hidden_counted(path, init=""):
    """An init script: the tab is hidden from the start and each fetch of `path` is counted (`__polls`) at the call
    itself, so a count needs no network round trip."""
    return (init + "Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});"
            " window.__polls = 0; window.__done = 0; var realFetch = window.fetch;"
            " window.fetch = function (u) { var p = realFetch.apply(this, arguments);"
            " if (String(u).startsWith(" + json.dumps(path) + ")) {"
            " window.__polls++; p.then(function () { window.__done++; }, function () { window.__done++; }); }"
            " return p; };")


def _hidden_then_shown(page, ms, cadence=None):
    """On a clock paused before the load: `ms` of the page's time with the tab hidden -> no request; shown -> exactly
    one request at once, and (`cadence`) the next only a full cadence after it: `ms` is off the load's grid, so an
    interval kept from the load would ask sooner (G2 883 B2)."""
    page.clock.run_for(ms)
    assert page.evaluate("() => window.__polls") == 0                   # nothing while hidden, the load included
    page.evaluate(_HIDE, False)                                         # in front again
    assert page.evaluate("() => window.__polls") == 1                   # one request at once
    if cadence is None:
        return
    page.wait_for_function("() => window.__done === 1", timeout=15000)  # its answer is back
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))
    _settle(page)                                                       # and handled: the request is no longer out
    page.clock.run_for(cadence - 100)
    assert page.evaluate("() => window.__polls") == 1                   # no second request before the full cadence
    page.clock.run_for(200)
    assert page.evaluate("() => window.__polls") == 2


def test_a_live_auto_install_asks_nothing_while_its_tab_is_hidden_and_once_when_shown(tmp_path, flask_page):
    from lhpc.core import auto_install as ai_mod
    from lhpc.core import procident
    from lhpc.core.paths import Paths
    ok, _ = ai_mod.write_reservation(Paths(runtime_root=tmp_path), "7" * 32, os.getpid(),
                                     procident.proc_identity(os.getpid()), phase="spawned")
    assert ok
    page, _posts = flask_page(path="/auto-install", api={"/api/auto-install": {"run_id": "", "spawn_live": True}},
                              clock="paused", init_script=_hidden_counted("/api/auto-install"))
    _hidden_then_shown(page, 6700, cadence=2000)                        # three 2 s ticks, shown off their grid


def test_a_live_hmac_run_asks_nothing_while_its_tab_is_hidden_and_once_when_shown(tmp_path, monkeypatch, flask_page):
    from lhpc.core import runtime_fs
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    paths = Paths(runtime_root=tmp_path)
    svc = ControllerService(paths=paths)
    runtime_fs.mkdir(paths, "state")
    runtime_fs.atomic_write(paths, paths.under("state", "hmac_apply.json"), json.dumps(
        {"run_id": "a" * 32, "sid": "meshcom", "action": "renew", "phase": "running", "finished": False,
         "steps": svc._hmac_initial_steps()}), 0o600)
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: True)
    page, _posts = flask_page(path="/stacks/meshcom/hmac/renew",
                              api={"/api/hmac-apply": {"run_id": "a" * 32, "state": {"phase": "running"}}},
                              clock="paused", init_script=_hidden_counted("/api/hmac-apply"))
    assert page.get_attribute("#hmac-run", "data-run") == "a" * 32     # the live run's page
    _hidden_then_shown(page, 6700, cadence=1000)                        # six 1 s ticks, shown off their grid


def test_a_remembered_system_box_on_a_hidden_tab_asks_once_when_shown(page):
    # the box opens from its remembered state at load; a hidden tab asks nothing, and shown it asks at once
    _paused_clock(page)
    page.add_init_script(_hidden_counted("/api/system", "localStorage.setItem('lhpc:sysbox', '1');"))
    page.goto(page.lab_base + "/", wait_until="load")
    assert page.evaluate("() => document.getElementById('sysbox').open")
    _hidden_then_shown(page, 6000)                                      # three 2 s polls


def test_the_task_banner_on_a_hidden_tab_asks_nothing_from_the_load_on_and_once_when_shown(page):
    # G2 883 B3: the banner's first check at load is a request too; a page loaded in a background tab asks nothing
    _paused_clock(page)
    page.add_init_script(_hidden_counted("/api/tasks"))
    page.goto(page.lab_base + "/", wait_until="load")
    assert page.locator("script[src^='/static/taskbanner.js']").count() == 1   # Home carries the banner
    _hidden_then_shown(page, 31000)                                     # two 15 s checks

