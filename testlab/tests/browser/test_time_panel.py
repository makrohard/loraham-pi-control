"""The Time panel in a real browser (time.js): what ticks, what stands still, and the GNSS row from /api/gps. The page's
clock is paused: only the test moves it."""
import os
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
        page, _posts = flask_page(path=PAGE, api=api, files=dict(SAVED), clock="paused",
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


def test_the_gnss_row_adds_no_age_that_is_not_a_number(panel):
    page, _api = panel(_gps(age="2.2"))                               # a control: green on the parent too
    _wait_state(page, "gnss", "available")
    page.clock.run_for(1000)
    assert _time(page, "gnss") == "Wed 01 Jul 2026, 14:00:01"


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
    page, posts = flask_page(path=PAGE, api={"/api/gps": _gps()}, files=dict(SAVED), clock="paused", run_posts=True)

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


# --- the panel waits for a source --------------------------------------------------------------------------------------

STACKS = "/stacks?open=time#time-row"
RTC = {"/sys/class/rtc/rtc0/name": "rtc-ds3231\n", "/sys/class/rtc/rtc0/since_epoch": "1797000000\n",
       "/sys/class/rtc/rtc0/hctosys": "1\n"}


# `asksOut`: the page's /api/system requests it has not acted on yet. The page also tells by a request when it acted on one:
# Playwright's own calls into the page wait for a form's answer.
ACTED = """window.asksOut = 0;
const ask = window.fetch, json = Response.prototype.json;
const acted = () => {
  const next = new MessageChannel();
  next.port1.onmessage = () => { window.asksOut -= 1; ask("/__acted__"); };
  next.port2.postMessage(0);
};
window.fetch = function (url) {
  const answer = ask.apply(window, arguments);
  if (url === "/api/system") { window.asksOut += 1; answer.then(r => { if (!r.ok) acted(); }, acted); }
  return answer;
};
Response.prototype.json = function () {
  const read = json.call(this);
  if (this.url.endsWith("/api/system")) read.then(acted, acted);
  return read;
};"""


@pytest.fixture
def waiting(flask_page, monkeypatch):
    """`waiting(path)` -> (page, box): a box with a hardware clock and an unsynced chrony. `box`: `synced` and `files`
    (the box's; /proc/uptime gives chronyd's age), which a test changes; `loads` and `asks`: the page's loads and
    /api/system requests since it opened. The pill and the answer both come from the app. The kernel's clock state, the
    list of time daemons, chrony's answer and the switch are stubbed: `flask_page` takes no /proc listing and no command
    answers."""
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService
    ticks = int(1000 * os.sysconf("SC_CLK_TCK"))
    files = {**SAVED, **RTC, "/proc/412/comm": "chronyd\n", "/proc/uptime": "1005.00 0.00\n",
             "/proc/412/stat": f"412 (chronyd) S {' '.join(['0'] * 18)} {ticks} 0\n"}
    box = {"synced": False, "files": files}

    def daemons(self, fs):
        self._chronyd_pid = "412"
        return ["chrony"]
    fakes = {
        "_kernel_time_state": lambda self: {"synced": box["synced"], "maxerror_us": 1000 if box["synced"] else 9_000_000},
        "_time_daemons": daemons,
        "_chrony_tracking": lambda self, *_: ("NTP", 0.001, True) if box["synced"] else ("", 0.0, True),
        "clock_supported": lambda self: True,
        "clock_sync": lambda self, on: ActionResult(True, "The switch was pressed")}
    for name, fake in fakes.items():
        monkeypatch.setattr(ControllerService, name, fake)

    def _open(path=STACKS, **options):
        page, _posts = flask_page(path=path, api={"/api/gps": _gps("no-fix", "no fix"), "/__acted__": {}}, files=files,
                                  clock="paused", init_script=ACTED, **options)
        # a route that stays: when a page's last one ends, Playwright hands a request a test holds back out twice
        page.route("**/__acted__", lambda route: route.fallback())
        _settle(page)                                  # the load's own requests are answered: not counted below
        box.update(loads=0, asks=0)

        def count(request):
            box["loads"] += request.is_navigation_request()
            box["asks"] += request.url.endswith("/api/system")
        page.on("request", count)
        return page, box
    return _open


def _settle(page):
    """The page has acted on each /api/system answer, and its requests so far are counted (a round trip of its own)."""
    page.wait_for_function("() => window.asksOut === 0")
    assert page.evaluate("() => fetch('/__acted__').then(r => r.status)") == 200


def _run(page, seconds, step=1):
    """The page's clock goes on by `seconds`; each step's answers are awaited. A load of the page fails it."""
    for _ in range(0, seconds, step):
        page.clock.run_for(step * 1000)
        _settle(page)


def _run_to_load(page, seconds):
    """The page's clock goes on by `seconds`, its next request, whose answer loads the page again."""
    with page.expect_event("load"):
        page.clock.run_for(seconds * 1000)
    _settle(page)


def _panel(page):
    """(open, what it waits for, the pill, the Internet row's state)"""
    return tuple(page.evaluate("""() => { const r = document.getElementById("time-row");
        return [r.open, r.dataset.waits || "", r.querySelector("summary .pill").textContent,
                r.querySelector('[data-src="ntp"] td:nth-of-type(2)').textContent.trim()]; }"""))


@pytest.mark.parametrize("path", [STACKS, PAGE])
def test_the_page_loads_once_when_a_source_takes_the_clock(waiting, path):
    page, box = waiting(path)
    assert _panel(page) == (True, "syncing", "RTC", "synchronising…")
    _run(page, 9)
    assert (box["loads"], box["asks"]) == (0, 3)
    box["synced"] = True
    _run_to_load(page, 3)
    assert box["loads"] == 1 and _panel(page) == (True, "", "NTP", "in use")
    asked = box["asks"]
    _run(page, 30, step=10)
    assert (box["loads"], box["asks"]) == (1, asked)


def test_a_panel_opened_by_hand_is_open_again_after_the_load(waiting):
    page, box = waiting("/stacks")
    page.evaluate("""() => { for (let d = document.getElementById("time-row"); d; d = d.parentElement.closest("details"))
        d.open = true; }""")
    box["synced"] = True
    _run_to_load(page, 3)
    assert _panel(page) == (True, "", "NTP", "in use")


@pytest.mark.parametrize("path", [STACKS, PAGE])
def test_the_page_loads_once_when_the_first_minute_ends_without_a_source(waiting, path):
    page, box = waiting(path)
    box["files"]["/proc/uptime"] = "1061.00 0.00\n"
    _run_to_load(page, 3)
    assert box["loads"] == 1 and _panel(page) == (True, "source", "RTC", "no usable time")
    _run(page, 40, step=10)
    assert box["loads"] == 1


def test_a_source_that_comes_after_minutes_loads_the_page_too(waiting):
    page, box = waiting()
    box["files"]["/proc/uptime"] = "1061.00 0.00\n"
    _run_to_load(page, 3)
    box.update(loads=0, asks=0)
    _run(page, 180, step=10)
    assert (box["loads"], box["asks"]) == (0, 18)
    box["synced"] = True
    _run_to_load(page, 10)
    assert box["loads"] == 1 and _panel(page)[2:] == ("NTP", "in use")


def test_a_closed_panel_or_a_hidden_tab_asks_for_no_source(waiting):
    page, box = waiting()
    summary = page.locator("#time-row > summary")
    summary.click()
    _run(page, 20, step=10)
    assert box["asks"] == 0
    page.evaluate("() => Object.defineProperty(document, 'hidden', {value: true, configurable: true})")
    summary.click()
    _run(page, 20, step=10)
    assert box["asks"] == 0
    page.evaluate("() => Object.defineProperty(document, 'hidden', {value: false, configurable: true})")
    _run(page, 1)
    assert box["asks"] == 1


@pytest.mark.parametrize("fail", [lambda route: route.abort(), lambda route: route.fulfill(status=503)], ids=["no answer", "503"])
def test_a_failed_request_changes_nothing_and_is_asked_again(waiting, fail):
    page, box = waiting(allowed_errors=(("Failed to load resource", r"/api/system"),))
    page.route("**/api/system", fail, times=1)
    box["synced"] = True
    _run(page, 3)
    assert (box["loads"], box["asks"]) == (0, 1) and _panel(page)[3] == "synchronising…"
    _run_to_load(page, 3)
    assert box["loads"] == 1


def test_a_date_being_entered_is_not_lost_to_a_reload(waiting):
    page, box = waiting()
    date = page.locator('#time-row input[type="date"]')
    before = date.input_value()
    date.fill("2026-01-02")
    date.blur()
    box["synced"] = True
    _run(page, 6)
    assert box["loads"] == 0 and date.input_value() == "2026-01-02"          # edited, without the focus
    date.fill(before)
    _run(page, 6)
    assert box["loads"] == 0                                                 # as before, with the focus
    date.blur()
    _run_to_load(page, 3)
    assert box["loads"] == 1


@pytest.mark.parametrize("then", ["focus", "close"])
def test_a_field_or_a_closed_panel_while_the_request_is_out_stops_the_reload(waiting, then):
    page, box = waiting()
    held = {}
    page.route("**/api/system", lambda route: held.update(ask=route), times=1)
    box["synced"] = True
    with page.expect_request("**/api/system"):
        page.clock.run_for(3000)
    field, summary = page.locator('#time-row input[type="time"]'), page.locator("#time-row > summary")
    field.focus() if then == "focus" else summary.click()
    page.clock.run_for(5000)
    assert box["asks"] == 1                                                  # one request at a time
    held["ask"].fallback()
    _settle(page)
    assert box["loads"] == 0
    field.blur() if then == "focus" else summary.click()
    _run_to_load(page, 3 if then == "focus" else 1)      # opened again: it asks at once
    assert box["loads"] == 1


def test_the_panel_never_asks_for_a_source_again_while_its_request_is_out(waiting):
    page, box = waiting()
    held = []

    def hold(route):
        held.append(route)
    page.route("**/api/system", hold)                                                   # from now on: never answered
    page.clock.run_for(60000)
    assert page.evaluate("() => fetch('/__acted__').then(r => r.status)") == 200        # every earlier request is counted
    assert box["asks"] == len(held) == 1


def test_a_buttons_answer_is_not_lost_to_a_reload(waiting):
    page, box = waiting(run_posts=True)
    aborted = []
    page.on("requestfailed", lambda request: aborted.append(request.method))
    held = {}
    page.route("**/api/system", lambda route: held.update(ask=route), times=1)
    page.route("**/clock/sync/off", lambda route: held.update(button=route), times=1)
    box["synced"] = True
    with page.expect_request("**/api/system"):
        page.clock.run_for(3000)
    with page.expect_request("**/clock/sync/off"):
        page.locator("#clk-switch button").click(no_wait_after=True)
    with page.expect_request("**/__acted__"):
        held["ask"].fallback()
    assert aborted == []                                # a reload cancels the click's request
    held["button"].fallback()
    page.get_by_text("The switch was pressed").first.wait_for()
