"""Real-browser flows over the real lab server: the pages' JS executes, forms submit with
CSRF through the browser, the accordion loads its lazy body, and an action travels form ->
route -> service -> visible state.

Every wait here is for an OBSERVABLE condition. A fixed sleep would pass on a page that
never finished and fail on a slow runner, which is the opposite of what a browser test is
for.
"""
from __future__ import annotations

import pytest


def test_the_dashboard_renders_in_the_lab(page):
    page.goto(page.lab_base + "/", wait_until="networkidle")
    assert "LoRaHAM" in page.title()
    assert page.locator(".lab-banner").count() == 1, "the lab banner marks a simulated box"


def test_opening_a_stack_loads_its_lazy_body(page):
    """The accordion fetches GET /stacks/<sid>/body and inserts it — the body must actually
    arrive and carry the stack's controls, not merely be requested."""
    page.goto(page.lab_base + "/stacks", wait_until="networkidle")
    row = page.locator("details").filter(has_text="LoRaHAM daemon").first
    row.locator("summary").first.click()
    # The placeholder carries no form; one appearing inside the open row is the observable
    # proof the fetched body arrived and was inserted.
    page.wait_for_function(
        "() => { const d = [...document.querySelectorAll('details')]"
        ".find(e => e.textContent.includes('LoRaHAM daemon'));"
        " return d && d.open && d.querySelector('form'); }", timeout=15000)


def test_a_lifecycle_action_travels_form_to_route_to_state(page, lab):
    """One representative web action, end to end in the browser: the form posts with its
    CSRF token, the route reaches the service, and the resulting state is observable."""
    page.goto(page.lab_base + "/testlab", wait_until="networkidle")
    scenario = lab.root / "state" / "testlab" / "scenario.json"
    page.check('input[name="name"][value="degraded"]')
    with page.expect_navigation(wait_until="networkidle"):    # the posted form's page, not the one already loaded
        page.click('button:has-text("Switch scenario")')
    assert '"degraded"' in scenario.read_text(), "the browser action did not reach the service"
    page.check('input[name="name"][value="healthy"]')
    with page.expect_navigation(wait_until="networkidle"):    # the posted form's page, not the one already loaded
        page.click('button:has-text("Switch scenario")')
    assert '"healthy"' in scenario.read_text()


def test_the_gps_panel_opens_with_its_controls(page):
    page.goto(page.lab_base + "/stacks?open=gps", wait_until="networkidle")
    gps = page.locator("#gps-row")
    assert gps.count() == 1, "the GPS panel is part of the Stacks page; its absence is a regression, not a build variant"
    # `?open=gps` is the deep link the console itself uses: the panel arrives OPEN, so the
    # assertion is that it carries its controls, not that a click can open it.
    page.wait_for_function(
        "() => { const r = document.getElementById('gps-row');"
        " return r && r.open && r.querySelector('form'); }", timeout=15000)
    assert gps.locator("select, input").count() >= 1, "the GPS panel exposes no controls"


@pytest.mark.parametrize("path", ["/", "/stacks", "/auto-install"])
def test_a_phone_viewport_has_no_horizontal_overflow(page, path):
    """One smartphone smoke test: the page must not scroll sideways and its primary
    navigation must stay reachable. No screenshots, no pixel geometry."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(page.lab_base + path, wait_until="networkidle")
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 1, f"{path}: {overflow}px of horizontal overflow at 390px"
    assert page.locator("a.apps-link").is_visible(), "the Apps link must stay reachable"
    assert page.locator("a.home").is_visible(), "the Home link must stay reachable"


def test_the_stacks_row_headers_have_one_grid_track_per_field(page):
    """At desktop width each top-level row header lays its fields out on a grid with ONE track per field (marker,
    name, status, version, extra): no empty track left over, and the version cells of all rows line up."""
    page.set_viewport_size({"width": 1280, "height": 900})
    assert page.goto(page.lab_base + "/stacks", wait_until="networkidle").ok
    rows = page.evaluate("""() => [...document.querySelectorAll('.stacklist .stackrow > summary')].map(s => {
        const v = s.querySelector('.col-version');
        return {tracks: getComputedStyle(s).gridTemplateColumns.split(' ').length,
                version: v ? Math.round(v.getBoundingClientRect().left) : null}; })""")
    assert len(rows) >= 2 and all(r["tracks"] == 5 for r in rows), rows
    assert len({r["version"] for r in rows if r["version"] is not None}) == 1, rows


_HW_ROWS = """() => [...document.querySelectorAll('#hw-list tr.hwrow')].map(r => {
    const b = r.querySelector('td.act button').getBoundingClientRect(), row = r.getBoundingClientRect();
    return {rid: r.dataset.rid, cells: [...r.cells].every(c => { const x = c.getBoundingClientRect();
                                                                return x.width > 0 && x.left >= 0 && x.right <= innerWidth; }),
            button: b.width > 0 && b.left >= 0 && b.right <= innerWidth,
            top_right: b.top - row.top < 24 && row.right - b.right < 24};   // the mock: Disable on the first line, right
})"""


def _column_headers(page):
    """The column headers Chromium's accessibility tree exposes for the page (what a screen reader is given),
    lower-cased: the header's CSS text-transform reaches the accessible name."""
    nodes = page.context.new_cdp_session(page).send("Accessibility.getFullAXTree")["nodes"]
    return [n["name"]["value"].lower() for n in nodes
            if not n.get("ignored") and n.get("role", {}).get("value") == "columnheader" and n.get("name", {}).get("value")]


def test_the_hardware_list_reflows_per_row_on_a_phone(page):
    """At 390 px each radio is one block: every cell and its Disable/Enable sit inside the viewport,
    the list does not scroll inside its box, and the column names stay for assistive technology. Desktop
    keeps the table; another wide table (the Auto-install list) still scrolls inside its own box."""
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.goto(page.lab_base + "/hardware", wait_until="networkidle").ok
    assert page.evaluate(_HW_ROWS) == [{"rid": rid, "cells": True, "button": True, "top_right": True}
                                      for rid in ("r1", "r2")]
    assert page.evaluate("() => { const t = document.getElementById('hw-list');"
                         " return t.scrollWidth - t.clientWidth; }") <= 1
    # the header row is hidden from the eye, and its column names stay in the accessibility tree
    assert page.evaluate("() => document.querySelector('#hw-list thead').getBoundingClientRect().width") <= 1
    assert _column_headers(page) == ["radio", "model", "band", "stick", "state"]
    assert page.goto(page.lab_base + "/auto-install", wait_until="networkidle").ok
    assert page.evaluate("() => getComputedStyle(document.getElementById('ai-select')).overflowX") == "auto"
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(page.lab_base + "/hardware", wait_until="networkidle")
    assert page.locator("#hw-list thead").is_visible()
    assert _column_headers(page) == ["radio", "model", "band", "stick", "state"]


def test_the_inline_hardware_list_reflows_inside_the_stack_body_on_a_phone(page):
    """U5: the daemon row's Hardware submenu, opened by its link (the hardware-changed banner's), holds the same list;
    at 390 px it reflows as on /hardware inside the stack body: every cell and its Disable/Enable in the viewport, no
    sideways scroll of the list or of the page. Desktop keeps the table."""
    url = page.lab_base + "/stacks?open=daemon#stack-hardware-daemon"
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.goto(url, wait_until="networkidle").ok
    assert page.evaluate("() => document.getElementById('stack-hardware-daemon').open")
    assert page.evaluate("() => document.querySelectorAll('#stack-hardware-daemon #hw-list').length") == 1
    assert page.evaluate(_HW_ROWS) == [{"rid": rid, "cells": True, "button": True, "top_right": True}
                                      for rid in ("r1", "r2")]
    assert page.evaluate("() => { const t = document.getElementById('hw-list');"
                         " return t.scrollWidth - t.clientWidth; }") <= 1
    assert page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert page.evaluate("() => document.querySelector('#hw-list thead').getBoundingClientRect().width") <= 1
    page.set_viewport_size({"width": 1280, "height": 900})           # the same page (a goto to it is a hash move)
    assert page.evaluate("() => document.querySelector('#stack-hardware-daemon #hw-list thead')"
                         ".getBoundingClientRect().width") > 300                    # the table's header row shows


_WEB_SUBMENU = """() => { const w = document.getElementById('stack-webservers-meshtastic');
    const fits = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.left >= 0 && r.right <= innerWidth; };
    return {open: w.open, radios: [...w.querySelectorAll('.bandswitch a')].map(a => [a.textContent.trim(), fits(a)]),
            heads: [...w.querySelectorAll('summary')].filter(s => s.offsetParent)
                     .map(s => [s.textContent.replace(/\\s+/g, ' ').trim(), fits(s), s.scrollWidth <= s.clientWidth + 1]),
            overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth}; }"""


@pytest.mark.parametrize("width", [390, 1280])
def test_the_webserver_submenu_switcher_and_headings_fit_without_sideways_scroll(page, width):
    """U3 (K2): Meshtastic's one Webserver submenu on r2, opened by the Home box link's anchor: the radio switcher and
    every shown heading ("Proxy · Meshtastic UI · r2", its Settings and Info) sit inside the viewport, none clips its
    text, and the page does not scroll sideways."""
    page.set_viewport_size({"width": width, "height": 900})
    assert page.goto(page.lab_base + "/stacks?open=meshtastic&radio=r2#stack-webserver-meshtastic@r2",
                     wait_until="networkidle").ok
    page.wait_for_function("() => { const p = document.getElementById('stack-webserver-meshtastic@r2');"
                           " return p && p.open; }", timeout=15000)
    page.evaluate("() => document.querySelectorAll('#stack-webservers-meshtastic details').forEach(d => d.open = true)")
    got = page.evaluate(_WEB_SUBMENU)
    assert got["open"] and got["radios"] == [["r1 · 433", True], ["r2 · 868", True]], got
    assert got["heads"][0][0] == "Web Proxies" and any(h.startswith("Proxy · Meshtastic UI · r2") for h, _f, _c in got["heads"]), got
    assert all(f and c for _h, f, c in got["heads"]), got
    assert got["overflow"] <= 1, got


def _auto_install_rows(page):
    page.goto(page.lab_base + "/auto-install", wait_until="networkidle")
    page.wait_for_selector("tr[data-stack] input.ai-tests", timeout=15000)
    return page.locator("tr[data-stack]")


def test_the_binary_channel_takes_the_test_boxes_away_and_gives_them_back(page):
    """auto_install.js owns the first two of three operator rules on the Auto-install page,
    asserted here against the real rendered page because they are pure client-side state:

      * BINARY disables and UNCHECKS a row's Tests and TX boxes — a prebuilt artifact has no test
        tree, and the server refuses the combination outright, so offering the tick would invite a
        run that is rejected;
      * BINARY -> SOURCE gives them back, for the stacks that declare a test tree.

    This runs only where a row actually offers that channel AND declares a test tree: only there
    is the transition OBSERVABLE (a binary row with no test tree has its boxes disabled already,
    so asserting they are disabled would prove nothing about the channel). `binary_available()`
    is declaration plus platform, so a lab offers it only for the stacks our binaries cover on its
    machine: the witness comes from CI, and no option is ever faked into the DOM here — a page the
    product does not render proves nothing. The TESTS box is the one that actually moves; the TX
    box is checked for the same rule, but no stack currently both publishes an artifact and is
    TX-capable, so that half is a state check rather than a witnessed transition.
    """
    rows = _auto_install_rows(page)
    binary_testable = rows.evaluate_all(
        "rs => rs.filter(r => r.dataset.testable === '1')"
        "       .filter(r => [...r.querySelector('select.ai-version').options]"
        "                    .some(o => o.value === 'binary')).map(r => r.dataset.stack)")
    if not binary_testable:
        pytest.skip("no row offers the binary channel on this platform")
    sid = binary_testable[0]
    row = page.locator(f'tr[data-stack="{sid}"]')
    row.locator("select.ai-version").select_option("dev")
    row.locator("input.ai-tests").check()          # tick it, so we see it TAKEN AWAY
    page.wait_for_function(
        "sid => { const t = document.querySelector("
        "  `tr[data-stack='${sid}'] input.ai-tests`); return t.checked && !t.disabled; }",
        arg=sid, timeout=10000)
    row.locator("select.ai-version").select_option("binary")
    page.wait_for_function(
        "sid => { const r = document.querySelector(`tr[data-stack='${sid}']`);"
        " const t = r.querySelector('input.ai-tests'), x = r.querySelector('input.ai-tx');"
        " return t.disabled && !t.checked && x.disabled && !x.checked; }",
        arg=sid, timeout=10000)
    row.locator("select.ai-version").select_option("dev")     # ...and back again
    page.wait_for_function(
        "sid => { const r = document.querySelector(`tr[data-stack='${sid}']`);"
        " return r.querySelector('input.ai-tests').disabled === (r.dataset.testable !== '1'); }",
        arg=sid, timeout=10000)


def test_the_all_box_ticks_every_test_box_it_may_and_never_a_disabled_one(page):
    """The third operator rule on the Auto-install page: with every row on a source channel, the
    "All" box ticks every box it may legitimately touch and never a disabled one."""
    rows = _auto_install_rows(page)
    page.locator("#ai-all-version").select_option("dev")
    page.wait_for_function(
        "() => [...document.querySelectorAll('tr[data-stack] select.ai-version')]"
        ".every(s => s.value === 'dev' || ![...s.options].some(o => o.value === 'dev'))",
        timeout=10000)
    page.wait_for_function(
        "() => [...document.querySelectorAll('tr[data-stack]')].every(r =>"
        " r.querySelector('input.ai-tests').disabled === (r.dataset.testable !== '1'))",
        timeout=10000)

    split = rows.evaluate_all(
        "rs => ({on: rs.filter(r => r.dataset.testable === '1').map(r => r.dataset.stack),"
        "        off: rs.filter(r => r.dataset.testable !== '1').map(r => r.dataset.stack)})")
    assert split["on"] and split["off"], f"fixture must have both kinds: {split}"

    page.locator("#ai-all-tests").check()
    page.wait_for_function(
        "sids => sids.every(s => document.querySelector("
        "  `tr[data-stack='${s}'] input.ai-tests`).checked)", arg=split["on"], timeout=10000)
    ticked_anyway = rows.evaluate_all(
        "rs => rs.filter(r => r.querySelector('input.ai-tests').disabled)"
        "       .filter(r => r.querySelector('input.ai-tests').checked).map(r => r.dataset.stack)")
    assert not ticked_anyway, f"All ticked a disabled host-test box: {ticked_anyway}"


def _banner_polls(page, feed):
    """How many `/api/tasks` requests the banner makes in the 2 s after its first poll settled, and
    in the 13 s after that — counted at the route, on Playwright's clock (advanced by the test,
    never slept through). The cadence is what is asserted, not how the script arms it."""
    import json
    seen = {"n": 0}

    def handler(route):
        seen["n"] += 1
        route.fulfill(status=200, content_type="application/json", body=json.dumps(feed))

    def settled():
        # a round trip from the page: every request issued before it has reached the handler
        assert page.evaluate("() => fetch('/__settled__').then(r => r.status)") == 204

    now = page.evaluate("() => Date.now()") / 1000      # the real time, in SECONDS (Python Playwright's unit)
    page.clock.install(time=now - 60)    # a minute back: a busy runner's stall cannot put the pause below in the past
    # Paused BEFORE the page loads: an installed clock otherwise runs with real time, and a busy run that takes 2 s
    # between the first render and the count below fires the FAST poll by itself (first == 2, a25 c13 N2).
    page.clock.pause_at(now + 1)          # paused: only the test moves the page's time
    page.route("**/api/tasks*", handler)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))
    page.goto(page.lab_base + "/stacks", wait_until="networkidle")
    label = feed["tasks"][0]["label"]
    # the first poll has rendered, so the next one is armed
    page.wait_for_function("(t) => document.body.textContent.includes(t)", arg=label,
                           timeout=15000)
    settled()
    first = seen["n"]
    assert first == 1, seen
    page.clock.run_for(2000)
    settled()
    fast = seen["n"] - first
    page.clock.run_for(13000)
    settled()
    return fast, seen["n"] - first - fast


def test_the_banner_polls_slowly_when_nothing_is_running(page):
    """The server keeps `failed`/`unsafe` items until they are dismissed or recovered, so a
    scheduler that polls fast whenever the feed is NON-EMPTY would poll every 2 s forever after one
    failure — worse than the flat interval it replaced. `admitted` is false so this terminal item
    triggers no reload (a failure that never passed its pre-mutation boundary changed nothing)."""
    feed = {"tasks": [{"kind": "job", "op": "start", "state": "failed", "stack": "kiss",
                       "run_id": "r9", "attempt_id": "a9", "label": "start kiss",
                       "admitted": False, "no_dismiss": True}]}
    # nothing within the fast interval; exactly one by the slow one
    assert _banner_polls(page, feed) == (0, 1)


def test_the_banner_polls_fast_while_a_job_runs(page):
    """The other half: a running job must still be noticed promptly."""
    feed = {"tasks": [{"kind": "job", "op": "start", "state": "running", "stack": "kiss",
                       "run_id": "r8", "attempt_id": "a8", "label": "start kiss",
                       "admitted": True}]}
    assert _banner_polls(page, feed)[0] == 1


def test_a_start_marks_its_stack_and_reloads_the_page_once_when_it_finishes(page):
    """taskbanner.js is not decoration: while a start job runs it marks that stack, and when the
    job turns terminal it reloads the page EXACTLY once so the server-rendered rows become
    current. Both halves are asserted here, against a controlled `/api/tasks` feed — the same
    interception the system-box tests use, so no job has to be really started.

    `/stacks` deliberately, not the dashboard: there `dash.js` owns the reload (the banner steps
    aside when `[data-dash-sig]` is present), so the dashboard would prove the opposite.
    """
    import json

    task = {"kind": "job", "op": "start", "state": "running", "stack": "kiss",
            "run_id": "r1", "attempt_id": "a1", "label": "start kiss", "admitted": True}
    feed = {"tasks": [task]}

    page.route("**/api/tasks*", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(feed)))

    navigations = []
    page.on("framenavigated", lambda f: navigations.append(f.url) if f is page.main_frame else None)
    # beforeunload fires inside location.reload(), so a reload the banner asks for is seen in the pass that asks
    page.add_init_script("addEventListener('beforeunload', () => { window.lhpcLeaving = true; });")

    page.goto(page.lab_base + "/stacks", wait_until="networkidle")
    assert page.locator("[data-dash-sig]").count() == 0, "this page must not be the reload owner"
    mark = page.locator("#stackrow-kiss > summary .col-status > .badge[data-task]")
    mark.wait_for(timeout=15000)                                                       # s14 mark: running start
    assert (mark.get_attribute("class"), mark.inner_text()) == ("badge badge-starting", "⏳ start")
    assert len(navigations) == 1, navigations

    # The job finishes -> exactly one reload. The navigation itself is the observable.
    with page.expect_event("framenavigated", timeout=15000):
        feed["tasks"] = [dict(task, state="done")]
    page.wait_for_function("() => document.readyState === 'complete'", timeout=15000)
    assert len(navigations) == 2, f"expected exactly one reload, saw {navigations}"

    # The remembered attempt is what stops a second reload: the feed still lists the finished
    # job, and the banner must leave the page alone from here. The reloaded page's first poll
    # draws the done job's banner row in the same pass that decides a reload, so once the row is
    # there a second reload has already fired beforeunload (tests/README C14).
    page.wait_for_function(
        "() => document.querySelector('#task-banner > .taskitem-done') !== null", timeout=15000)
    assert page.evaluate("() => window.lhpcLeaving === true") is False, "the reloaded page reloads again"
    assert page.locator(".badge[data-task]").count() == 0
    assert len(navigations) == 2, f"reloaded more than once: {navigations}"


_TASK_ROWS = """() => [...document.querySelectorAll('#task-banner > [data-key]')].map(r => ({
    key: r.dataset.key, cls: r.className, label: r.querySelector('.bnr-title').textContent,
    x: !r.querySelector(':scope > .dismiss').hidden && r.firstElementChild.classList.contains('dismiss'),
    recover: !!r.querySelector('.bnr-links > .ti-recover:not([hidden])'),
    view: r.querySelector('.bnr-links > .ti-view').getAttribute('href')}))"""


def test_a_task_row_appears_in_the_banner_shape_and_follows_its_state(page):
    """The job banner (K4): a task the feed adds later is the same banner shape as every other one: the label its
    title, view (and Recover) in the bottom row, the ✕ first so it sits top right. A state change updates the SAME
    row: an unsafe job gets its ✕ and its Recover."""
    import json
    feed = {"tasks": []}
    page.clock.install()
    page.route("**/api/tasks*", lambda route: route.fulfill(status=200, content_type="application/json",
                                                             body=json.dumps(feed)))
    page.goto(page.lab_base + "/stacks", wait_until="networkidle")
    assert page.evaluate(_TASK_ROWS) == []
    task = {"kind": "job", "op": "install", "state": "running", "run_id": "r7", "attempt_id": "a7",
            "label": "install kiss", "href": "/logs/kiss"}
    feed["tasks"] = [task]
    page.clock.run_for(15000)                                  # the slow poll fetches the new task
    page.wait_for_function("() => document.querySelectorAll('#task-banner > [data-key]').length === 1")
    [row] = page.evaluate(_TASK_ROWS)
    assert row == {"key": "job-r7", "cls": "depnote taskitem taskitem-running", "label": "install kiss",
                   "x": False, "recover": False, "view": "/logs/kiss"}, row
    feed["tasks"] = [dict(task, state="unsafe")]
    page.clock.run_for(2000)                                   # running: the fast poll
    page.wait_for_function("() => document.querySelector('#task-banner > .taskitem-unsafe')")
    assert page.evaluate(_TASK_ROWS) == [dict(row, cls="depnote taskitem taskitem-unsafe", x=True, recover=True)]


def _row_times(page):
    """Which seeded record each rendered row is, top to bottom, by its time cell — read from the
    DOM by the header's position, whether the column is shown or not."""
    cells = page.evaluate(
        "() => { const i = [...document.querySelectorAll('#rfview thead th')].findIndex(t => t.dataset.col === 'ts');"
        " return [...document.querySelectorAll('#rfview tbody tr')].map(tr => tr.children[i].textContent); }")
    return [next(t for t in ("16:00:00", "16:01:00", "16:02:00") if t in text) for text in cells]


_VISIBLE_COLS = ("[...document.querySelectorAll('#rfview thead th')]"
                 ".filter(t => !t.hidden).map(t => t.dataset.col)")


def test_the_rf_log_viewer_sorts_toggles_columns_and_polls(page, seeded_rf_logs):
    """rflog.js is proven only here: the records table over a seeded two-segment log in time
    order with dir and ascii as the only default columns, a row appended and picked up by the
    poll, sort by rssi in both directions, a column off, and the raw view. A plaintext stack
    offers no Decrypt toggle."""
    seeds = seeded_rf_logs
    page.goto(page.lab_base + "/logs/loraham-kiss-tnc?job=rf-kiss.log", wait_until="networkidle")
    page.wait_for_function("() => document.querySelectorAll('#rfview tbody tr').length === 2", timeout=15000)
    assert page.locator("#rf-decrypt").count() == 0                     # plaintext stack: no toggle
    assert page.evaluate("() => " + _VISIBLE_COLS) == ["dir", "ascii"]
    assert page.locator("#rfview th[data-col=ts]").get_attribute("aria-sort") == "ascending"
    assert _row_times(page) == ["16:00:00", "16:01:00"]                 # time order

    with open(seeds.dir / "rf-kiss.log", "a") as f:                       # the poll picks it up
        f.write('2026-09-12T16:02:00.000Z RX rssi=-70.00 snr=8.00 len=1 hex=ff ascii="."\n')
    page.wait_for_function("() => document.querySelectorAll('#rfview tbody tr').length === 3", timeout=15000)

    # Two numeric rssi rows (-90, -70) and the TX row's null: ascending puts -90 first, descending
    # -70 first, and the null row last either way — the ROW ORDER is what proves the sort.
    page.locator("#rf-cols input[value=rssi]").check()                   # a column on shows its header
    page.wait_for_function("() => " + _VISIBLE_COLS + ".includes('rssi')", timeout=5000)
    page.locator("#rfview th[data-col=rssi] button").click()
    page.wait_for_function("() => document.querySelector('#rfview th[data-col=rssi]').getAttribute('aria-sort') === 'ascending'", timeout=5000)
    assert _row_times(page) == ["16:00:00", "16:02:00", "16:01:00"]
    page.locator("#rfview th[data-col=rssi] button").click()
    page.wait_for_function("() => document.querySelector('#rfview th[data-col=rssi]').getAttribute('aria-sort') === 'descending'", timeout=5000)
    assert _row_times(page) == ["16:02:00", "16:00:00", "16:01:00"]

    # A column off hides its header AND its cells; the cell is found by the header's position,
    # never by a hand-counted index.
    page.locator("#rf-cols input[value=ascii]").uncheck()
    assert page.evaluate(
        "() => { const ths = [...document.querySelectorAll('#rfview thead th')];"
        " const i = ths.findIndex(t => t.dataset.col === 'ascii');"
        " return i >= 0 && ths[i].hidden"
        " && [...document.querySelectorAll('#rfview tbody tr')].every(tr => tr.children[i].hidden); }"
    ), "unticking ascii did not hide the ascii column"

    page.locator("#rf-raw").click()                                       # the raw view is the file
    assert page.locator("#logbox").is_visible() and seeds.older in page.locator("#logbox").inner_text()
    page.locator("#rf-raw").click()
    assert page.locator("#rfview").is_visible()


def test_the_decrypt_toggle_reads_the_decoded_api_and_renders_text_only(page, seeded_rf_logs):
    """An encrypted stack: the toggle sits on its own row below the switcher and, on, the page
    reads the decoded API (answered by a controlled feed, so no stack venv is needed) and renders
    the decoded column through textContent, never as HTML; off, nothing decoded stays on screen."""
    import json

    rec = seeded_rf_logs.meshtastic_record
    decoded_hits = []

    def decoded(route):
        decoded_hits.append(route.request.url)
        body = {"target": "meshtastic", "job": "rf-meshtastic.log", "path": "x", "running": False, "error": "",
                "records": [dict(rec, status="ok", kind="text", peer="!00000001", decoded="<b>hi from the radio</b>")]}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    page.route("**/api/rflog/meshtastic/decoded*", decoded)
    page.goto(page.lab_base + "/logs/meshtastic?job=rf-meshtastic.log", wait_until="networkidle")
    page.wait_for_function("() => document.querySelectorAll('#rfview tbody tr').length === 1", timeout=15000)
    toggle = page.locator("#rf-decrypt")
    assert toggle.get_attribute("aria-pressed") == "false" and not decoded_hits
    # Its own row: outside the switcher's nav and after it in the document.
    assert page.evaluate(
        "() => { const nav = document.querySelector('nav.rfswitch'), btn = document.getElementById('rf-decrypt');"
        " return !!nav && !!btn && !nav.contains(btn)"
        " && !!(nav.compareDocumentPosition(btn) & Node.DOCUMENT_POSITION_FOLLOWING); }"
    ), "Decrypt must sit on its own row below the switcher"
    toggle.click()
    page.wait_for_function("() => document.querySelector('#rfview tbody tr td:last-child').textContent.includes('hi from the radio')", timeout=15000)
    assert toggle.get_attribute("aria-pressed") == "true" and decoded_hits
    assert page.locator("#rfview tbody tr td b").count() == 0            # text, never markup
    toggle.click()
    page.wait_for_function("() => document.querySelector('#rf-decrypt').getAttribute('aria-pressed') === 'false'", timeout=5000)
    assert not page.locator("#rfview tbody tr td:last-child").inner_text().strip()


def test_a_decoded_answer_in_flight_when_decrypt_goes_off_never_lands_and_a_reload_forgets(page, seeded_rf_logs):
    """The race: a decoded response still in flight when Decrypt goes OFF must never land. And
    the reveal is never remembered: a reload starts with Decrypt off."""
    import json

    rec = seeded_rf_logs.meshtastic_record
    held = []

    def hold(route):                                                      # hold, do not answer (playwright
        held.append(route)                                                # needs a plain function here)
    page.route("**/api/rflog/meshtastic/decoded*", hold)
    page.goto(page.lab_base + "/logs/meshtastic?job=rf-meshtastic.log", wait_until="networkidle")
    page.wait_for_function("() => document.querySelectorAll('#rfview tbody tr').length === 1", timeout=15000)
    toggle = page.locator("#rf-decrypt")
    with page.expect_request("**/api/rflog/meshtastic/decoded*", timeout=5000):
        toggle.click()                                                    # ON: a decoded fetch starts and hangs
    page.wait_for_function("() => document.querySelector('#rf-decrypt').getAttribute('aria-pressed') === 'true'", timeout=5000)
    assert held, "the decoded request must be in flight"
    toggle.click()                                                        # OFF while it is in flight
    page.wait_for_function("() => document.querySelector('#rf-decrypt').getAttribute('aria-pressed') === 'false'", timeout=5000)
    late = {"target": "meshtastic", "job": "rf-meshtastic.log", "path": "x", "running": False, "error": "",
            "records": [dict(rec, status="ok", kind="text", peer="!00000001", decoded="LATE PLAINTEXT")]}
    # Hold every PLAIN poll from here on: a good plain response landing after the stale decoded
    # one would repair the very state under test and turn a real overwrite into a false green.
    plain_held = []

    def hold_plain(route):
        plain_held.append(route)
    is_plain = lambda u: "/api/rflog/meshtastic?" in u and "/decoded" not in u  # noqa: E731
    page.route(is_plain, hold_plain)
    with page.expect_request(lambda r: is_plain(r.url), timeout=10000):       # the page is now blocked on plain
        pass
    with page.expect_response(lambda r: "/api/rflog/meshtastic/decoded" in r.url, timeout=5000):
        for route in held:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(late))
    # The stale decoded answer has been delivered. The page keeps one read out per Decrypt setting, so its next plain
    # poll waits for the held one: that one ends unreadable (nothing rendered, so nothing cleaned up after the stale
    # answer). The page's OWN next poll (its 3 s interval, held like the rest) is the observable that the stale
    # answer's handler has long since run.
    with page.expect_request(lambda r: is_plain(r.url), timeout=10000):
        for route in plain_held:
            route.fulfill(status=200, content_type="application/json", body="not json")
        plain_held.clear()
    assert "LATE PLAINTEXT" not in page.locator("#rfview").inner_text()
    for route in plain_held:                                              # let the page carry on
        route.continue_()
    page.unroute(is_plain, hold_plain)
    # And the reveal is never remembered: a reload starts with Decrypt off.
    page.reload(wait_until="networkidle")
    assert page.locator("#rf-decrypt").get_attribute("aria-pressed") == "false"


def test_a_decoded_read_failing_after_decrypt_went_off_leaves_the_status_badge_alone(page, seeded_rf_logs):
    """A stale decoded read that FAILS (an unreadable answer) after Decrypt went off and a plain read set the badge
    must not write "retrying…" over the current status."""
    held, plain_held = [], []

    def hold(route):
        held.append(route)
    page.route("**/api/rflog/meshtastic/decoded*", hold)
    page.goto(page.lab_base + "/logs/meshtastic?job=rf-meshtastic.log", wait_until="networkidle")
    page.wait_for_function("() => document.querySelectorAll('#rfview tbody tr').length === 1", timeout=15000)
    toggle = page.locator("#rf-decrypt")
    with page.expect_request("**/api/rflog/meshtastic/decoded*", timeout=5000):
        toggle.click()                                                    # ON: a decoded read starts and hangs

    def hold_plain(route):                                                # the first plain read (Decrypt OFF) goes
        if plain_held:                                                    # through; every later one is held, so no
            plain_held.append(route)                                      # good read repairs the badge afterwards
        else:
            plain_held.append(None)
            route.continue_()
    is_plain = lambda u: "/api/rflog/meshtastic?" in u and "/decoded" not in u  # noqa: E731
    page.route(is_plain, hold_plain)
    with page.expect_response(lambda r: is_plain(r.url), timeout=10000):
        toggle.click()                                                    # OFF: the plain read lands
    page.wait_for_function("() => document.querySelector('#log-status').textContent.startsWith('process')",
                           timeout=5000)
    # The gate: the stale answer's json() rejects, and one task later the page's own catch (same microtask run) is done.
    page.evaluate("""() => { const json = Response.prototype.json; window.staleDone = false;
      Response.prototype.json = function () { const p = json.call(this);
        if (this.url.includes('/decoded')) p.catch(() => setTimeout(() => { window.staleDone = true; }));
        return p; }; }""")
    for route in held:
        route.fulfill(status=200, content_type="application/json", body="not json")
    page.wait_for_function("() => window.staleDone", timeout=5000)
    assert page.locator("#log-status").inner_text().startswith("process")
    for route in plain_held[1:]:                                          # let the page carry on
        route.continue_()
    page.unroute(is_plain, hold_plain)


def _at(path, **query):
    """A `wait_for_url` predicate: this path, and these query parameters (`"*"`: present with any
    value). Parameter order is nobody's contract."""
    from urllib.parse import parse_qs, urlsplit

    def match(url):
        parts = urlsplit(url)
        got = parse_qs(parts.query)
        return parts.path == path and all(
            k in got and (v == "*" or got[k] == [v]) for k, v in query.items())
    return match


def test_the_radio_row_leads_to_the_stack_row_of_that_radio(page, seeded_rf_logs):
    """W4: two rows of plain links: a radio pill opens that radio's own file of the same log (#75: also from the
    band-less file's page), and the stack row then offers that radio's logs — its daemon's own file first."""
    page.goto(page.lab_base + "/logs/loraham-kiss-tnc?job=rf-kiss.log", wait_until="networkidle")
    page.locator("nav[aria-label='RF log radios'] a", has_text="r2 · 868").click()             # r2 is the lab list's 868 radio
    page.wait_for_url(_at("/logs/loraham-kiss-tnc", job="r2/rf-kiss.log", radio="r2"), timeout=15000)
    assert page.locator("nav[aria-label='RF log radios'] a[aria-current=page]").inner_text() == "r2 · 868"
    assert page.locator("nav.rfswitch a[aria-current=page]").inner_text() == "graywolf r2"
    assert page.locator("#log-card").get_attribute("data-job") == "r2/rf-kiss.log"
    page.locator("nav.rfswitch a", has_text="daemon r2").click()
    page.wait_for_url(_at("/logs/loraham-daemon", job="r2/rf-daemon.log", radio="r2"), timeout=15000)
    assert page.locator("nav[aria-label='RF log radios'] a[aria-current=page]").inner_text() == "r2 · 868"
    assert page.locator("nav.rfswitch a[aria-current=page]").inner_text() == "daemon r2"
    assert page.locator("#log-card").get_attribute("data-job") == "r2/rf-daemon.log"


def test_the_bottom_forms_switch_one_stack_and_every_stack(page, seeded_rf_logs):
    """The shown stack's switch and every stack's at once, each a form that returns to this
    page; the Logging state reads "mixed" while they disagree. Leaves every switch on."""
    page.goto(page.lab_base + "/logs/loraham-kiss-tnc?job=rf-kiss.log", wait_until="networkidle")
    back = _at("/logs/loraham-kiss-tnc", job="rf-kiss.log", radio="*")
    assert page.locator("#rflog-all-state").get_attribute("data-state") == "on"
    page.locator("#rf-switch").select_option("off")
    with page.expect_response(lambda r: "/stacks/graywolf/rflog" in r.url, timeout=15000):
        page.locator("#rflog-switch button[type=submit]").click()
    page.wait_for_url(back, timeout=15000)                                # back here, radio carried
    assert page.locator("#rf-switch").input_value() == "off"
    assert page.locator("#rflog-all-state").get_attribute("data-state") == "mixed"
    page.locator("#rf-all").select_option("on")
    with page.expect_response(lambda r: r.url.endswith("/rflog/all"), timeout=15000):
        page.locator("#rflog-all button[type=submit]").click()
    page.wait_for_url(back, timeout=15000)
    assert page.locator("#rf-switch").input_value() == "on"
    assert page.locator("#rflog-all-state").get_attribute("data-state") == "on"


def test_raw_on_a_phone_hides_the_table_and_shows_the_file(page, seeded_rf_logs):
    """At a phone width the stylesheet turns tables into scrolling blocks; `hidden` must still
    win, or Raw shows the table and the file at once."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(page.lab_base + "/logs/loraham-kiss-tnc?job=rf-kiss.log", wait_until="networkidle")
    page.wait_for_function("() => document.querySelectorAll('#rfview tbody tr').length === 2", timeout=15000)
    assert page.locator("#rfview").is_visible() and not page.locator("#logbox").is_visible()
    page.locator("#rf-raw").click()
    page.wait_for_function("() => document.getElementById('rfview').hidden", timeout=5000)
    assert not page.locator("#rfview").is_visible()
    assert page.locator("#logbox").is_visible() and seeded_rf_logs.older in page.locator("#logbox").inner_text()


def test_clear_all_asks_first(page, seeded_rf_logs):
    """The confirm gates the request: dismissed, nothing is sent; accepted, the form is submitted
    and the page returns here. What the clear does to the logs is the web suite's
    (tests/web/test_rflog_web.py)."""
    page.goto(page.lab_base + "/logs/loraham-kiss-tnc?job=rf-kiss.log", wait_until="networkidle")
    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/rflog/clear-all") else None)
    page.once("dialog", lambda d: d.dismiss())
    page.locator("#rflog-clear-all button[type=submit]").click()          # the confirm is synchronous:
    assert sent == []                                                     # a refused submit sends nothing
    page.once("dialog", lambda d: d.accept())
    with page.expect_response(lambda r: r.url.endswith("/rflog/clear-all"), timeout=15000):
        page.locator("#rflog-clear-all button[type=submit]").click()
    page.wait_for_url(_at("/logs/loraham-kiss-tnc", job="rf-kiss.log", radio="*"), timeout=15000)
    assert len(sent) == 1


def _row_values(page):
    return page.evaluate(
        "() => Object.fromEntries([...document.querySelectorAll('tr[data-stack]')].map(r =>"
        " [r.dataset.stack, r.querySelector('select.ai-version').value]))")


def test_the_all_version_select_is_an_action_that_never_claims_a_state(page):
    """The "All" version select (image test 2026-09-27, C2; audit 4 round 1) is an ACTION: it rests
    on "Set all versions…", sets every row it can, and returns to the placeholder, so it never
    claims a channel the rows may not have. "Each stack's default" puts every row back on the
    channel it was rendered with."""
    _auto_install_rows(page)
    master = page.locator("#ai-all-version")
    assert master.input_value() == ""
    defaults = _row_values(page)
    master.select_option("dev")
    page.wait_for_function(
        "() => [...document.querySelectorAll('tr[data-stack] select.ai-version')]"
        ".every(s => s.value === 'dev' || ![...s.options].some(o => o.value === 'dev'))",
        timeout=10000)
    assert master.input_value() == ""                     # back on the placeholder after acting
    master.select_option("default")
    page.wait_for_function(
        "d => [...document.querySelectorAll('tr[data-stack]')].every(r =>"
        " r.querySelector('select.ai-version').value === d[r.dataset.stack])",
        arg=defaults, timeout=10000)
    assert master.input_value() == ""


def test_each_stacks_default_restores_a_row_changed_by_hand(page):
    """Audit 4 round 1's path: one row changed by hand away from its rendered default; the master
    must not claim "all defaults" then, and "Each stack's default" must restore that row."""
    rows = _auto_install_rows(page)
    defaults = _row_values(page)
    sid = rows.evaluate_all(
        "rs => rs.filter(r => [...r.querySelector('select.ai-version').options].some(o => o.value === 'dev'"
        " && !o.defaultSelected)).map(r => r.dataset.stack)")[0]
    page.locator(f'tr[data-stack="{sid}"] select.ai-version').select_option("dev")
    assert page.locator("#ai-all-version").input_value() == ""
    assert page.locator("#ai-all-version option:checked").inner_text() != "Each stack's default"
    page.locator("#ai-all-version").select_option("default")
    page.wait_for_function(
        "a => document.querySelector(`tr[data-stack='${a[0]}'] select.ai-version`).value === a[1]",
        arg=[sid, defaults[sid]], timeout=10000)


def test_an_identity_refusal_lands_on_visibly_marked_name_rows(page):
    """P1.13 (C7): an identity refusal redirects to the stack's Settings with `?cfg=<stack>&bad=<fields>`; here the
    RENDERED page after a REAL refusal (the lab installs no licensed stack, so the licensed start without a callsign
    cannot be reached here: its route and markup are unit-tested in test_web.py). The refusal is MeshCore's: repeater
    mode saved with no repeater name. Its Settings section is open, exactly its two node-name rows are visibly marked
    (the field-bad background and the input outline), the global "Base callsign" row is not, and a reload of the same
    URL marks nothing (the marks show only with their refusal)."""
    page.goto(page.lab_base + "/stacks?open=meshcore&cfg=meshcore#stack-settings-meshcore", wait_until="networkidle")
    sec = page.locator("#stack-settings-meshcore")
    sec.locator("select[name=f_mode]").first.select_option("repeater")
    sec.locator("input[name=f_repeater_name]").first.fill("")
    with page.expect_navigation(wait_until="networkidle"):    # the posted form's page, not the one already loaded
        sec.locator("button:has-text('Save')").first.click()
    assert "bad=" in page.url, page.url
    page.wait_for_selector("#stack-settings-meshcore[open] tr.field-bad input[name='f_repeater_name']", timeout=15000)
    marked = page.evaluate(
        "() => [...document.querySelectorAll('#stack-settings-meshcore tr.field-bad')].map(tr => {"
        " const td = tr.querySelector('td'), inp = tr.querySelector('input');"
        " return {name: inp.name, bg: getComputedStyle(td).backgroundColor, outline: getComputedStyle(inp).outlineStyle}; })")
    assert sorted(m["name"] for m in marked) == ["f_node_name", "f_repeater_name"], marked
    assert all(m["bg"] not in ("rgba(0, 0, 0, 0)", "transparent") and m["outline"] == "solid" for m in marked), marked
    assert page.locator("#operator-callsign tr.field-bad").count() == 0
    page.reload(wait_until="networkidle")
    assert page.locator("tr.field-bad").count() == 0, "a reload of the refusal's URL marks nothing"


def test_the_link_of_an_identity_refusal_scrolls_to_the_field(flask_page, monkeypatch):
    """A start refused for a missing callsign: the message's link brings the marked row into view, its section still
    open (red-before: the page scrolled to the top of the Settings section, the field below the window)."""
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "unbuilt_components", lambda self, t: [])
    monkeypatch.setattr(ControllerService, "start_readiness", lambda self, t, inst=None: ([], []))   # built
    page, _posts = flask_page(path="/stacks?open=graywolf&inst=graywolf", installed=("graywolf",), run_posts=True,
                              context_options={"viewport": {"width": 1280, "height": 200}})
    page.locator("#stack-install-graywolf--actions").get_by_role("button", name="Run", exact=True).click()
    page.wait_for_selector("#stack-settings-graywolf[open] tr.field-bad")
    # the page scrolls in the frame after the hashchange: measure once that frame is over
    page.evaluate("() => { window.__scrolled = new Promise(r => addEventListener('hashchange', () =>"
                  " requestAnimationFrame(() => requestAnimationFrame(r)), {once: true})); }")
    page.get_by_role("link", name="Go to the field").click()
    page.evaluate("() => window.__scrolled")
    row = page.evaluate("() => { const r = document.querySelector('#stack-settings-graywolf[open] tr.field-bad')"
                        ".getBoundingClientRect(); return {top: r.top, bottom: r.bottom, window: innerHeight}; }")
    assert row["top"] > -1 and row["bottom"] <= row["window"], row      # a scroll lands on whole pixels


def test_the_install_confirm_offers_no_pin_override(page):
    """The normal install confirmation of a stack carries no `accept_pin_mismatch` control (the
    override is removed; a page an older console served must not bring it back)."""
    page.goto(page.lab_base + "/stacks?open=chat&inst=chat", wait_until="networkidle")   # chat: not installed on the lab
    with page.expect_navigation(wait_until="networkidle"):    # the confirm page, not the one already loaded
        page.locator('#stack-install-chat form:has(input[name="op"][value="install"]) button').first.click()
    assert page.url.endswith("/action"), "the Install button did not reach the confirm page"
    assert page.locator('input[name="confirmed"][value="yes"]').count() >= 1, "no confirm form"
    assert page.locator('input[name="accept_pin_mismatch"]').count() == 0
