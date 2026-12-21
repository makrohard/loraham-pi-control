"""The Time panel in a real browser (time.js): what ticks, what stands still, and the GNSS row from /api/gps. The page's
clock is paused: only the test moves it."""
import time

import pytest

PAGE = "/stacks/controller/menu/time-row"
SAVED = {"/etc/fake-hwclock.data": "2026-10-08 17:17:01\n"}


def _gps(state="3d", label="3D fix", at="2026-07-01T12:00:00.000Z", dated=True, age=None):
    return {"state": state, "label": label, "time": at, "time_has_date": dated, "time_age": age}


@pytest.fixture
def panel(flask_page, monkeypatch):
    """`panel(gps)` -> (page, the /api/gps answers, which a test may change, the list of GPS requests); the box is in
    Berlin, the browser in New York."""
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()

    def _open(gps, **page_options):
        api = {"/api/gps": gps}
        page, _posts = flask_page(path=PAGE, api=api, files=SAVED, clock="paused",
                                  context_options={"timezone_id": "America/New_York"}, **page_options)
        return page, api
    yield _open
    monkeypatch.undo()
    time.tzset()


def _time(page, row):
    return page.locator(f'#time-row [data-clk="{row}"]').text_content()


def _state(page, row):
    return page.locator(f'#time-row [data-src="{row}"] [data-state]').text_content()


def _wait_state(page, row, text):
    page.wait_for_function("""([r, t]) => document.querySelector(`#time-row [data-src="${r}"] [data-state]`)
        .textContent === t""", arg=[row, text])


def _seconds(text):
    return time.mktime(time.strptime(text, "%a %d %b %Y, %H:%M:%S"))


def test_the_clock_and_the_browsers_time_tick_and_the_saved_time_stands_still(panel):
    page, _api = panel(_gps())
    before = {row: _time(page, row) for row in ("now", "browser", "saved")}
    page.clock.run_for(5000)
    after = {row: _time(page, row) for row in before}
    assert _seconds(after["now"]) - _seconds(before["now"]) == 5
    assert _seconds(after["browser"]) - _seconds(before["browser"]) == 5
    assert _time(page, "utc") == time.strftime("%H:%M:%S", time.gmtime(_seconds(after["now"])))
    assert after["saved"] == before["saved"] == "Thu 08 Oct 2026, 19:17:01"
    # the box's zone, not the browser's
    assert abs(_seconds(after["browser"]) - page.evaluate("() => Date.now()") / 1000) < 2


def test_the_gnss_row_shows_the_receivers_time_and_drops_it_with_the_fix(panel):
    page, api = panel(_gps())
    _wait_state(page, "gnss", "available")
    page.clock.run_for(1000)
    assert _time(page, "gnss") == "Wed 01 Jul 2026, 14:00:01"         # summer time there, whatever the season here
    for answer, state in ((_gps("no-fix", "no fix"), "no fix"), (_gps(at="12:00:00", dated=False), "no date"),
                          (_gps(at=None, dated=True), "no date"),
                          (_gps("fix", "fix, size unknown"), "fix, size unknown")):
        api["/api/gps"] = answer
        page.clock.run_for(10_000)
        _wait_state(page, "gnss", state)
        assert _time(page, "gnss") == ""
        page.clock.run_for(2000)
        assert _time(page, "gnss") == ""
        api["/api/gps"] = _gps()
        page.clock.run_for(10_000)
        _wait_state(page, "gnss", "available")


def test_the_gnss_row_counts_the_receivers_time_on_by_its_age(panel):
    page, _api = panel(_gps(age=2.2))
    _wait_state(page, "gnss", "available")
    page.clock.run_for(1000)
    assert _time(page, "gnss") == "Wed 01 Jul 2026, 14:00:03"         # 12:00:00, 2.2 s old when read, 1 s later


def test_a_failed_request_clears_the_gnss_row_and_the_next_one_fills_it_again(panel):
    page, _api = panel(_gps(), allowed_errors=(("Failed to load resource", r"/api/gps"),))
    _wait_state(page, "gnss", "available")
    page.route("**/api/gps", lambda route: route.abort(), times=1)
    page.clock.run_for(10_000)
    _wait_state(page, "gnss", "not known")
    assert _time(page, "gnss") == ""
    page.clock.run_for(10_000)
    _wait_state(page, "gnss", "available")


def test_a_closed_panel_asks_nothing_and_an_open_one_every_ten_seconds(panel):
    page, api = panel(_gps())
    _wait_state(page, "gnss", "available")           # the load's own request is answered: not counted below
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/api/gps") else None)
    page.route("**/__settled__", lambda route: route.fulfill(status=204, body=""))

    def asks():
        """The requests so far; a round trip of the page's own first, so each one it sent before is counted."""
        assert page.evaluate("() => fetch('/__settled__').then(r => r.status)") == 204
        return len(asked)
    summary = page.locator("#time-row > summary")
    summary.click()
    page.clock.run_for(25_000)
    assert asks() == 0
    api["/api/gps"] = _gps("no-fix", "no fix")
    summary.click()
    page.clock.run_for(1000)
    _wait_state(page, "gnss", "no fix")              # answered: the ten seconds count from here
    assert asks() == 1
    page.clock.run_for(9000)
    assert asks() == 1
    api["/api/gps"] = _gps()
    page.clock.run_for(1000)
    _wait_state(page, "gnss", "available")
    assert asks() == 2
    summary.click()
    page.clock.run_for(25_000)
    assert asks() == 2


# --- "Use this" -----------------------------------------------------------------------------------------------------

def _button(page, row):
    return page.locator(f'#time-row [data-src="{row}"] button')


@pytest.fixture
def allowed(monkeypatch):
    """The box gives LHPC's user the right to set the clock; nothing sets it here."""
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService
    real = ControllerService.clock_use
    monkeypatch.setattr(ControllerService, "clock_supported", lambda self: True)
    monkeypatch.setattr(ControllerService, "clock_use", lambda self, row, value="", apply=False:
                        ActionResult(True, "The clock is set") if apply else real(self, row, value))


def test_the_gnss_button_comes_and_goes_with_the_receivers_time(allowed, panel):
    page, api = panel(_gps())
    _wait_state(page, "gnss", "available")
    assert _button(page, "gnss").is_visible() and _button(page, "browser").is_visible()
    for answer, state, shown in ((_gps("no-fix", "no fix"), "no fix", False), (_gps(), "available", True),
                                 (_gps(at=None, dated=True), "no date", False)):
        api["/api/gps"] = answer
        page.clock.run_for(10_000)
        _wait_state(page, "gnss", state)
        assert _button(page, "gnss").is_visible() is shown


def test_the_browsers_time_is_taken_at_each_click(allowed, flask_page):
    from urllib.parse import parse_qs
    page, posts = flask_page(path=PAGE, api={"/api/gps": _gps()}, files=SAVED, clock="paused", run_posts=True)

    def click(name):
        now = page.evaluate("() => Date.now()") / 1000
        page.get_by_role("button", name=name).click()
        return now
    first = page.evaluate("() => Date.now()") / 1000
    _button(page, "browser").click()
    page.wait_for_url("**/clock/use/browser")
    page.clock.run_for(20_000)
    second = click("Yes, set the time")
    page.wait_for_url("**/stacks/controller/menu/time-row*")
    sent = [float(parse_qs(body)["shown_value"][0]) for _path, body in posts]
    assert sent == pytest.approx([first, second], abs=1) and second - first >= 20
