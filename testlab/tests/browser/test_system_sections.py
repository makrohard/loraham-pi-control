"""The System box's sections in a real browser: which requests run for what is open (docs/operations.md), what the folded
lines show, and that the page remembers each section. The answers come from the test, the page's time is moved by it."""
import pytest

_OK = {"ts": 1, "mem": {"total_kb": 1000, "available_kb": 600, "level": "ok"}, "temp_mc": 52000, "temp_level": "ok", "info": {}}
_HOT = {"level": "critical", "text": "Temp 83 °C"}
_TIME = {"state": "green", "label": "NTP", "detail": "synchronised to an NTP server", "local": "2026-01-01 13:00:00",
         "utc": "2026-01-01 12:00:00", "tz": "CET"}
_FIX = {"state": "3d", "label": "3D fix", "lat": 1.0, "lon": 2.0}
_PATHS = ("/api/system", "/api/health?pins=1", "/api/health", "/api/gps", "/api/gps/state")


@pytest.fixture
def box(flask_page):
    """`box(open_ids, api, **options)` -> (page, api, asked): Home with exactly these parts of the System box open, on a
    paused clock. `asked()` lists the box's requests since the last call, each once, in the order of `_PATHS`."""
    def make(open_ids=(), api=None, **options):
        api = {"/api/system": dict(_OK), "/api/health": {}, "/api/gps": dict(_FIX), "/api/gps/state": {"state": "", "label": ""},
               "/__settled__": {}, **(api or {})}
        ids = ("sysbox", "sys-health", "sys-managed")
        script = "".join(f"localStorage.getItem('lhpc:{i}') === null && localStorage.setItem('lhpc:{i}', '{int(i in open_ids)}');"
                         for i in ids)
        page, _posts = flask_page(path="/hardware", api=api, clock="paused", init_script=script, **options)
        seen = []
        page.on("request", lambda r: seen.append(r.url.split(":9", 1)[1]))
        page.goto("http://127.0.0.1:9/", wait_until="load")

        def asked():
            # a round trip of the page itself: every request it issued before this one is in `seen`
            page.evaluate("() => fetch('/__settled__').then(r => r.json())")
            got = {p: seen.count(p) for p in _PATHS if p in seen}
            seen.clear()
            return got
        return page, api, asked
    return make


def _fold(page, section):
    """A user's click on a section's line, until the page has handled it: `open` changes at once, the event comes later."""
    page.evaluate("""s => { window.__toggled = new Promise(done => document.querySelector(s)
                         .addEventListener('toggle', () => done(true), {once: true})); }""", section)
    page.locator(section + " > summary").click()
    page.evaluate("() => window.__toggled")


@pytest.mark.parametrize("open_ids, at_load, per_minute", [
    ((), {"/api/health"}, {"/api/health": 1}),
    (("sys-health", "sys-managed"), {"/api/health"}, {"/api/health": 1}),                         # the box itself is folded
    (("sysbox",), {"/api/health?pins=1", "/api/gps/state"}, {"/api/health?pins=1": 1, "/api/gps/state": 1}),
    (("sysbox", "sys-health"), {"/api/system", "/api/gps/state"}, {"/api/system": 30, "/api/gps/state": 1}),
    (("sysbox", "sys-managed"), {"/api/system", "/api/gps"}, {"/api/system": 30, "/api/gps": 15}),
    (("sysbox", "sys-health", "sys-managed"), {"/api/system", "/api/gps"}, {"/api/system": 30, "/api/gps": 15}),
])
def test_what_is_open_decides_what_is_asked(box, open_ids, at_load, per_minute):
    page, _api, asked = box(open_ids)
    assert set(asked()) == at_load
    total = {}
    for _ in range(30):                                        # a minute, one poll interval at a time: an answer is in
        page.clock.run_for(2000)                               # before the next tick, so none is skipped
        for path, n in asked().items():
            total[path] = total.get(path, 0) + n
    assert set(total) == set(per_minute), total
    for path, n in per_minute.items():
        assert n - (1 if n > 1 else 0) <= total[path] <= n + (1 if n > 1 else 0), total


def test_a_section_opened_or_folded_changes_the_requests_at_once(box):
    page, _api, asked = box(("sysbox", "sys-health"))
    asked()
    page.locator("#sys-managed > summary").click()                                # the poll runs on, GPS joins it
    page.wait_for_function("() => document.getElementById('sys-gps-state').textContent === '3D fix'")
    assert set(asked()) == {"/api/gps"}
    _fold(page, "#sys-managed")
    assert set(asked()) == {"/api/gps/state"}
    assert _pill(page, "#sys-gps-pin") == ("GNSS", "plain")                       # the answer names no state
    _fold(page, "#sys-health")
    assert set(asked()) == {"/api/health?pins=1"}
    _fold(page, "#sysbox")
    assert set(asked()) == {"/api/health"}


def test_a_hidden_tab_asks_nothing(box):
    page, _api, asked = box()
    asked()
    show = """v => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => v});
                     document.dispatchEvent(new Event('visibilitychange')); }"""
    page.evaluate(show, True)
    page.clock.run_for(180000)
    assert asked() == {}
    page.evaluate(show, False)
    assert asked() == {"/api/health": 1}                                          # shown again: once, at once


def test_a_hidden_tab_asks_nothing_for_an_open_box_with_folded_sections(box):
    page, _api, asked = box(("sysbox",))
    both = {"/api/health?pins=1", "/api/gps/state"}
    assert set(asked()) == both
    show = """v => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => v});
                     document.dispatchEvent(new Event('visibilitychange')); }"""
    page.evaluate(show, True)
    page.clock.run_for(180000)
    assert asked() == {}
    page.evaluate(show, False)
    assert set(asked()) == both


def _pill(page, sel):
    """(text, colour) of a pill, or None while it is not shown."""
    el = page.locator(sel)
    if not el.is_visible():
        return None
    cls = [c for c in el.get_attribute("class").split() if c.startswith("pill-")]
    return el.text_content(), cls[0] if cls else "plain"


_HEAD, _LINE = "#sysbox > summary .sys-health-pill", "#sys-health > summary .sys-health-pill"


@pytest.mark.parametrize("open_ids, head, line", [
    ((), ("Temp 83 °C", "pill-bad"), None),
    (("sysbox",), None, ("Temp 83 °C", "pill-bad")),
    (("sysbox", "sys-managed"), None, ("Temp 83 °C", "pill-bad")),                 # from the fast poll's answer
    (("sysbox", "sys-health"), None, None),                                        # the open row itself is red
])
def test_a_health_problem_stands_on_the_line_that_hides_it(box, open_ids, head, line):
    page, _api, asked = box(open_ids, {"/api/health": {"health": _HOT},
                                       "/api/system": {**_OK, "temp_mc": 83000, "temp_level": "critical", "health": _HOT}})
    asked()
    page.wait_for_function("() => document.querySelector('.sys-health-pill').textContent !== ''")
    assert (_pill(page, _HEAD), _pill(page, _LINE)) == (head, line)
    if "sys-health" in open_ids:
        assert "sys-crit" in page.locator("#sys-temp-bar").evaluate("e => e.closest('tr').className")


def test_the_health_pill_goes_when_all_is_well_again_or_nothing_answers(box):
    page, api, _asked = box((), {"/api/health": {"health": {"level": "warn", "text": "Memory 85 %"}}},
                            allowed_errors=(("Failed to load resource", r"/api/health"),))
    text = "t => document.querySelector('.sys-health-pill').textContent === t"
    page.wait_for_function(text, arg="Memory 85 %")
    assert _pill(page, _HEAD) == ("Memory 85 %", "pill-warn")
    api["/api/health"] = {}
    page.clock.run_for(60000)
    page.wait_for_function(text, arg="")
    assert _pill(page, _HEAD) is None
    api["/api/health"] = {"health": _HOT}
    page.clock.run_for(60000)
    page.wait_for_function(text, arg="Temp 83 °C")
    page.route("**/api/health", lambda route: route.fulfill(status=500, body=""))
    page.clock.run_for(60000)
    page.wait_for_function(text, arg="")
    assert _pill(page, _HEAD) is None


@pytest.mark.parametrize("answer", ["status 500", "none"])
def test_the_health_pill_goes_when_the_open_sections_request_fails(box, answer):
    """Managed is open, so its fast poll also feeds the pill of the folded Health."""
    page, _api, _asked = box(("sysbox", "sys-managed"), {"/api/system": {**_OK, "health": _HOT}},
                             allowed_errors=(("Failed to load resource", r"/api/system"),))
    text = "t => document.querySelector('#sys-health > summary .sys-health-pill').textContent === t"
    page.wait_for_function(text, arg=_HOT["text"])
    page.route("**/api/system", lambda route: route.abort() if answer == "none" else route.fulfill(status=500, body=""))
    page.clock.run_for(2000)
    page.wait_for_function(text, arg="")
    assert _pill(page, _LINE) is None


def test_the_managed_line_shows_the_pins_of_its_rows_while_it_is_folded(box):
    page, _api, _asked = box(("sysbox",), {"/api/health": {"time": _TIME, "info": {"hostname": "box-1"}, "uptime_s": 60,
                                                           "cpu": {"cores": 4}}, "/api/gps/state": {"state": "no-fix", "label": "no fix"}})
    page.wait_for_function("() => document.getElementById('sys-time-pin').textContent === 'NTP'"
                           " && document.getElementById('sys-gps-pin').textContent === 'no fix'")
    assert (_pill(page, "#sys-time-pin"), _pill(page, "#sys-gps-pin")) == (("NTP", "pill-ok"), ("no fix", "pill-bad"))
    assert page.locator("#sys-info").text_content() == "box-1 · 4 cores · up 0h 1m"           # the last line stays
    page.locator("#sys-managed > summary").click()                                # the rows say it now
    page.wait_for_function("() => document.getElementById('sys-gps-state').textContent === '3D fix'")
    assert _pill(page, "#sys-time-pin") is None and _pill(page, "#sys-gps-pin") is None


def test_the_page_remembers_each_section(box):
    page, _api, _asked = box(("sysbox", "sys-health"))
    ids = ["sys-health", "sys-managed", "sys-autostart"]
    state = "ids => ids.map(i => document.getElementById(i).open)"
    assert page.evaluate(state, ids) == [True, False, False]
    for i in ids:
        page.locator(f"#{i} > summary").click()
        page.wait_for_function("([i, v]) => localStorage.getItem('lhpc:' + i) === v", arg=[i, "0" if i == "sys-health" else "1"])
    page.reload(wait_until="load")
    assert page.evaluate(state, ids) == [False, True, True]
