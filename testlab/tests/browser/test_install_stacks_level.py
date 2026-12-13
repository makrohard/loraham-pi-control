"""Install › Install Stacks (the auto-install view inside the tree) in a real browser: the level's body lands on its
open and auto_install.js wires it (the selection form's master toggles, the live run poller); the poller asks nothing
while the level is closed. A start from the level comes back to Apps with the level open and its message shown
under the level (the tree's panel result, UI-REORG s8: a level's form posts its `_level`).

A real Chromium over the console app (`flask_page`); the poll is answered from the fixture's `api` map; timers run on
Playwright's fake clock (page.clock), never a wait."""
from __future__ import annotations

from lhpc.core import auto_install as ai
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService

BASE = "http://127.0.0.1:9"
LEVEL = "#controller-install-stacks"
RUN = "5" * 32


def _open_level(page):
    """Open the level by a user's click (on Apps opened at #controller-install, its parents open) and wait for its
    body."""
    with page.expect_response(lambda r: "/auto-install/body" in r.url):
        page.click(f"{LEVEL} > summary")
    page.wait_for_selector(f"{LEVEL} #ai-form")


def test_the_level_body_is_wired_on_its_open_and_polls_only_while_open(tmp_path, flask_page):
    m = ai.new_marker(RUN, "install", "pinned", False, False, [{"id": "daemon", "name": "LoRaHAM daemon"}])
    m.update(state="completed", finished_at="2026-01-01T00:00:00Z")   # shown as text only; nothing ages it
    assert ai.write_marker(Paths(runtime_root=tmp_path), m)
    live = {"run_id": RUN, "running": True, "log": {"offset": 0, "data": ""},
            "state": {"state": "running", "stacks": [{"id": "daemon", "status": "building", "detail": "step 2"}]}}
    page, _posts = flask_page(path="/stacks", api={"/api/auto-install": live})
    polls = []
    page.on("request", lambda r: polls.append(r.url) if "/api/auto-install" in r.url else None)
    page.clock.install()
    page.goto(BASE + "/stacks#controller-install", wait_until="networkidle")
    page.clock.run_for(4000)
    assert polls == [], polls                                    # Apps alone asks nothing
    _open_level(page)
    # initForm on lhpc:bodyloaded: the All row's Install box sets every row
    page.check(f"{LEVEL} #ai-all-install")
    assert page.eval_on_selector_all(f"{LEVEL} input.ai-install:not([disabled])",
                                     "els => els.length > 0 && els.every(e => e.checked)")
    # initRun on lhpc:bodyloaded: its first tick fills the run's row and badge from the live answer
    page.wait_for_function("() => document.querySelector("
                           "'#controller-install-stacks #ai-tasks tr[data-stack=\"daemon\"]').children[3].textContent"
                           " === 'step 2'")
    assert page.text_content(f"{LEVEL} #ai-status").strip() == "run in progress"
    with page.expect_request("**/api/auto-install*"):
        page.clock.run_for(2000)                                 # the 2 s poll runs while the level is open
    page.click(f"{LEVEL} > summary")                             # closed by the user
    assert not page.eval_on_selector(LEVEL, "d => d.open")
    n = len(polls)
    page.clock.run_for(10000)
    page.evaluate("() => 0")                                     # a round trip after the ticks
    assert len(polls) == n, polls[n:]                            # a closed level asks nothing
    page.click(f"{LEVEL} > summary")                             # reopened: the next tick asks again
    with page.expect_request("**/api/auto-install*"):
        page.clock.run_for(2000)
    page.click("#controller-install > summary")                  # the level around it closed (G2 883 B5): the
    assert page.eval_on_selector(LEVEL, "d => d.open")           # level keeps its own open flag, but is not shown
    page.evaluate("() => 0")
    n = len(polls)
    page.clock.run_for(10000)
    page.evaluate("() => 0")
    assert len(polls) == n, polls[n:]                            # a level inside a closed one asks nothing


def test_a_start_from_the_level_returns_to_it_open_with_its_message(tmp_path, monkeypatch, flask_page):
    monkeypatch.setattr(ControllerService, "spawn_auto_install_job", lambda self, *a, **k: ("l", None))
    page, posts = flask_page(path="/stacks#controller-install", run_posts=True)
    page.wait_for_load_state("networkidle")
    _open_level(page)
    with page.expect_navigation(url=lambda u: u.endswith("/stacks#controller-install-stacks")):
        page.click(f"{LEVEL} #ai-form button[type=submit]")
    assert [p for p, _ in posts] == ["/auto-install/start"] and "from=tree" in posts[0][1]
    page.wait_for_selector(f"{LEVEL}[open] #ai-form")            # the level reopened and its body landed
    assert "auto-install run started" in page.text_content(f".stackrow-wrap:has(> {LEVEL}) > .panel-result")


def test_the_level_opens_with_its_wired_form_on_the_install_levels_own_page(flask_page):
    """The same level on the Install level's own page (its "page ›"): a click fetches its body and the form is wired
    there too, as on Apps."""
    page, _posts = flask_page(path="/stacks/controller/menu/controller-install")
    page.wait_for_load_state("networkidle")
    _open_level(page)
    page.check(f"{LEVEL} #ai-all-install")                       # initForm ran: the All row sets every row
    assert page.eval_on_selector_all(f"{LEVEL} input.ai-install:not([disabled])",
                                     "els => els.length > 0 && els.every(e => e.checked)")
