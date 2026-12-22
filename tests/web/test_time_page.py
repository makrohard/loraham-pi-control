"""The Time page (Apps > LoRaHAM Pi Control > Time): the clock's state and one row per time source."""
import os

import pytest
from htmlq import parse

from lhpc.core import clock_controls
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService

PAGE = "/stacks/controller/menu/time-row"
CHRONY = "/usr/lib/systemd/system/chrony.service"
CHRONY_ON = "/etc/systemd/system/multi-user.target.wants/chrony.service"
NTP = {("chronyc", "-n", "-c", "tracking"): CommandResult(
    0, "C0A8B201,192.0.2.1,3,1790461010.9,-0.0002,0,0,-27.9,0.01,0.1,0.02,0.0005,64.4,Normal\n", "")}
GNSS = {key: CommandResult(0, r.stdout.replace("192.0.2.1", "GPS"), "") for key, r in NTP.items()}
RTC = {"/sys/class/rtc/rtc0/name": "rtc-ds3231\n", "/sys/class/rtc/rtc0/since_epoch": "1797000000\n"}
SAVED = {"/etc/fake-hwclock.data": "2026-10-08 17:17:01\n"}
RIGHT = {("pkcheck", "--action-id", a, "--process", str(os.getpid())): CommandResult(0, "", "")
         for a in clock_controls.ACTIONS}
UNIT = "/etc/systemd/system/lhpc-clock-save.service"              # the clock save unit (deps.CLOCK_SAVE_UNIT_PATH)
CHRONYD = {"dirs": {"/proc": ["412"]}, "files": {"/proc/412/comm": "chronyd\n"}}


@pytest.fixture
def page(web, monkeypatch):
    """`page(synced, **fake)` -> the page's document; the box's zone is Berlin."""
    import time
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()

    def _open(synced=False, *, url=PAGE, **fake):
        files = {**fake.pop("files", {}), **fake.pop("more", {})}
        fake["paths"] = {"/usr/bin/pkcheck", UNIT, *fake.pop("paths", ())}
        monkeypatch.setattr(ControllerService, "_kernel_time_state",
                            lambda self: {"synced": synced, "maxerror_us": 1000 if synced else 9_000_000})
        response = web(system=FakeSystem(files=files, **fake).system).get(url)
        assert response.status_code == 200
        return parse(response.get_data(as_text=True))
    yield _open
    monkeypatch.undo()
    time.tzset()


def _cells(doc, source):
    (row,) = doc.within(doc.by_id("time-row")).find("tr", **{"data-src": source})
    return doc.within(row).find("td")


def _row(doc, source):
    """(time, state) of one source's row, as text."""
    return tuple(cell.text for cell in _cells(doc, source)[:2])


def _button(doc, source):
    """Where the row's "Use this" posts to, "" without one, with " hidden" while time.js has to show it."""
    forms = doc.within(_cells(doc, source)[-1]).find("form")
    return forms[0]["action"] + (" hidden" if forms[0].has_attr("hidden") else "") if forms else ""


def _pill(doc):
    return doc.within(doc.by_id("time-row")).find("summary")[0].text


def test_ntp_holds_the_clock(page):
    doc = page(True, commands=NTP, more={**RTC, **SAVED}, **CHRONYD)
    assert _pill(doc) == "Time NTP"
    when, state = _row(doc, "ntp")
    assert when and state == "in use"
    assert _row(doc, "gnss") == ("", "…")                       # time.js asks the receiver, the page does not
    assert _row(doc, "rtc") == ("Fri 11 Dec 2026, 15:40:00", "available")
    assert _row(doc, "saved") == ("Thu 08 Oct 2026, 19:17:01", "available")     # summer time, as it was then
    assert _row(doc, "browser") == ("", "")


def test_gnss_holds_the_clock(page):
    doc = page(True, commands=GNSS, **CHRONYD)
    assert _pill(doc) == "Time GNSS"
    assert _row(doc, "gnss") == ("", "in use")
    assert _row(doc, "ntp") == ("", "not in use")


def test_the_hardware_clock_set_the_clock(page):
    doc = page(more={**RTC, "/sys/class/rtc/rtc0/hctosys": "1\n"})
    assert _pill(doc) == "Time RTC"
    assert _row(doc, "rtc")[1] == "in use"


def test_an_offline_box_without_any_source(page):
    doc = page(paths={CHRONY, CHRONY_ON})
    assert _pill(doc) == "Time none"
    assert _row(doc, "ntp") == ("", "no usable time")
    assert _row(doc, "rtc") == ("", "none")
    assert _row(doc, "saved") == ("", "none")


def test_the_switch_is_off(page):
    # the kernel still says synced: that is the last sync's leftover, no row is in use
    doc = page(True, paths={CHRONY}, more={**RTC, **SAVED})
    assert _pill(doc) == "Time manual"
    assert _row(doc, "ntp") == ("", "switched off")
    assert "in use" not in [_row(doc, s)[1] for s in ("ntp", "gnss", "rtc", "saved", "browser")]


def test_no_sync_service_is_installed(page):
    assert _row(page(), "ntp") == ("", "not installed")


def test_a_hardware_clock_in_local_time_and_unreadable_times_show_no_time(page):
    local = page(more={**RTC, "/etc/adjtime": "0.0 0 0.0\n0\nLOCAL\n"})
    when, state = _row(local, "rtc")
    assert when == "" and state.startswith("not usable") and "local time" in state
    odd = page(more={**RTC, "/sys/class/rtc/rtc0/since_epoch": "?\n", "/etc/fake-hwclock.data": "?\n"})
    assert (_row(odd, "rtc"), _row(odd, "saved")) == (("", "not readable"), ("", "not readable"))


def test_a_source_that_is_not_known_is_not_called_unreachable(page):
    assert _row(page(True, **CHRONYD), "ntp") == ("", "not known")        # chronyc does not answer


def _chrony(age_s, after_boot_s=25):
    """A chronyd that has run `age_s` seconds and took no reference yet; the box started `after_boot_s` before it."""
    ticks = int(after_boot_s * os.sysconf("SC_CLK_TCK"))
    unsynced = "00000000,,0,0.0,0.0,0.0,0.000000000,-27.9,0.0,0.0,1.0,1.0,0.0,Not synchronised\n"
    return {"dirs": {"/proc": ["412"]}, "paths": {CHRONY, CHRONY_ON},
            "files": {"/proc/412/comm": "chronyd\n", "/proc/uptime": f"{after_boot_s + age_s}.00 2000.00\n",
                      "/proc/412/stat": f"412 (chronyd) S {' '.join(['0'] * 18)} {ticks} 0\n"},
            "commands": {("chronyc", "-n", "-c", "tracking"): CommandResult(0, unsynced, "")}}


def _waits(doc):
    """What the panel says it waits for, "" for nothing."""
    panel = doc.by_id("time-row")
    return panel["data-waits"] if panel.has_attr("data-waits") else ""


@pytest.mark.parametrize("clock", [{**RTC, "/sys/class/rtc/rtc0/hctosys": "1\n"}, {}], ids=["hardware clock", "none"])
def test_in_chronys_first_minute_the_internet_row_is_synchronising(page, clock):
    doc = page(more=clock, **_chrony(4))
    assert _row(doc, "ntp") == ("", "synchronising…") and _waits(doc) == "syncing"
    (pill,) = doc.within(_cells(doc, "ntp")[1]).find("span")
    assert "pill-warn" not in pill["class"]
    later = page(more={**clock, **SAVED}, **_chrony(61))
    assert _row(later, "ntp") == ("", "no usable time") and _waits(later) == "source"


def test_a_chronyd_started_long_after_the_boot_is_synchronising_without_a_hardware_clock_too(page):
    assert _row(page(**_chrony(4, after_boot_s=1000)), "ntp") == ("", "synchronising…")
    assert _row(page(**_chrony(61, after_boot_s=1000)), "ntp") == ("", "not known")


def test_the_panel_waits_for_a_source_of_another_time_daemon_too(page):
    doc = page(more=SAVED, dirs={"/proc": ["7"]}, files={"/proc/7/comm": "systemd-timesyn\n"})
    assert _row(doc, "ntp") == ("", "no usable time") and _waits(doc) == "source"


@pytest.mark.parametrize("synced, fake", [
    (True, {**CHRONYD, "commands": NTP}), (True, {**CHRONYD, "commands": GNSS}), (False, {"paths": {CHRONY}}), (False, {})],
    ids=["ntp", "gnss", "switched off", "not installed"])
def test_the_panel_waits_for_nothing_when_a_source_holds_the_clock_or_none_can(page, synced, fake):
    doc = page(synced, **fake)
    assert _row(doc, "ntp")[1] and _waits(doc) == ""


def test_home_links_to_the_page_and_the_panels_script_is_loaded(page):
    home = page(url="/")
    assert home.within(home.by_id("sys-time-row")).find("a")[0]["href"] == "/stacks?open=time#time-row"
    for url in (PAGE, "/stacks?open=time"):
        doc = page(url=url)
        assert doc.by_id("time-row").has_attr("open"), url
        assert any((s["src"] or "").split("?")[0].endswith("/time.js") for s in doc.find("script")), url


def test_the_panel_names_the_clock_in_the_boxs_zone_and_in_utc(page, monkeypatch):
    monkeypatch.setattr("time.time", lambda: 1_800_000_000.0)
    doc = page(True, commands=NTP, **CHRONYD)
    clock = {el["data-clk"]: el.text for el in doc.within(doc.by_id("time-row")).find("span") if el["data-clk"]}
    assert clock == {"now": "Fri 15 Jan 2027, 09:00:00", "utc": "08:00:00"}
    assert _row(doc, "ntp")[0] == clock["now"]                  # the row in use shows the clock's own time
    assert "(CET)" in doc.within(doc.by_id("time-row")).find("p")[0].text
    assert doc.by_id("time-row")["data-offset"] == "3600"


# --- "Use this" and the switch --------------------------------------------------------------------------------------

def test_each_usable_row_has_a_button_and_the_row_in_use_has_none(page):
    doc = page(True, commands={**NTP, **RIGHT}, more={**RTC, **SAVED}, **CHRONYD)
    assert {s: _button(doc, s) for s in ("ntp", "gnss", "rtc", "saved", "browser", "hand")} == {
        "ntp": "", "gnss": "/clock/use/gnss hidden", "rtc": "/clock/use/rtc", "saved": "/clock/use/saved",
        "browser": "/clock/use/browser hidden", "hand": "/clock/use/hand"}
    doc = page(commands=RIGHT, paths={CHRONY, CHRONY_ON})
    assert [_button(doc, s) for s in ("ntp", "rtc", "saved")] == ["", "", ""]          # no usable time
    assert _button(page(True, commands={**GNSS, **RIGHT}, **CHRONYD), "gnss") == ""


def _switch(doc):
    box = doc.by_id("clk-switch")
    return box.text, [f["action"] for f in doc.within(box).find("form")]


def test_the_switch_stands_last_and_names_its_other_state(page, monkeypatch):
    running = []
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, sid: sid in running)
    text, posts = _switch(page(True, commands={**NTP, **RIGHT}, paths={CHRONY, CHRONY_ON}, **CHRONYD))
    assert posts == ["/clock/sync/off"] and "Switching on can move the clock" not in text
    off = dict(commands=RIGHT, paths={CHRONY})
    doc = page(**off)
    text, posts = _switch(doc)
    assert posts == ["/clock/sync/on"] and "Switching on can move the clock" not in text
    assert _button(doc, "ntp") == "/clock/sync/on"                     # the Internet row: the same click
    assert doc.by_id("clk-switch").index > doc.within(doc.by_id("time-row")).find("tr")[-1].end
    running.append("reticulum")
    assert "Switching on can move the clock" in _switch(page(**off))[0]
    on = page(True, commands={**NTP, **RIGHT}, paths={CHRONY, CHRONY_ON}, **CHRONYD)
    assert "Switching on can move the clock" not in _switch(on)[0]


def test_only_a_button_that_acts_at_once_shows_that_it_works(page):
    doc = page(commands=RIGHT, paths={CHRONY}, more={**RTC, **SAVED})
    box = doc.within(doc.by_id("time-row"))
    label = {f["action"]: (f.has_attr("data-busy-form"), box.within(f).find("button")[0]["data-busy-label"])
             for f in box.find("form", method="post")}
    assert label.pop("/clock/sync/on") == (True, "Switching…")
    assert label and set(label.values()) == {(False, None)}                 # "Use this" opens the confirm page


def test_without_a_sync_service_the_switch_links_the_dependencies(page):
    doc = page(commands=RIGHT)
    text, posts = _switch(doc)
    assert posts == [] and "No time sync service is installed" in text
    assert doc.within(doc.by_id("clk-switch")).find("a")[0]["href"].endswith("/menu/controller-system-deps")


@pytest.mark.parametrize("held", [(), clock_controls.ACTIONS[:1], clock_controls.ACTIONS[1:]])
def test_without_both_rights_the_page_has_the_command_and_no_button(page, web, csrf, held):
    commands = {key: r for key, r in RIGHT.items() if key[2] in held}
    doc = page(commands=commands, paths={CHRONY}, more={**RTC, **SAVED})
    assert doc.within(doc.by_id("time-row")).find("form") == []
    assert "49-lhpc-clock.rules" in doc.by_id("clk-rule").text
    assert "49-lhpc-clock.rules" not in str(_switch(page(commands=RIGHT))[0])
    client = web(system=FakeSystem(commands=commands, paths={"/usr/bin/pkcheck", UNIT}).system)
    for url in ("/clock/sync/on", "/clock/use/hand"):
        assert client.post(url, data={"_csrf": csrf(client)}).status_code == 404


def test_both_rights_without_the_save_unit_give_the_command_and_no_button(web, csrf):
    client = web(system=FakeSystem(commands=RIGHT, paths={"/usr/bin/pkcheck", CHRONY}, files={**RTC, **SAVED}).system)
    doc = parse(client.get(PAGE).get_data(as_text=True))
    assert doc.within(doc.by_id("time-row")).find("form") == []
    assert UNIT in doc.by_id("clk-rule").text and doc.by_id("clk-repair") is None
    for url in ("/clock/sync/on", "/clock/use/hand"):
        assert client.post(url, data={"_csrf": csrf(client)}).status_code == 404


def test_with_both_rights_and_the_unit_the_command_waits_folded_under_install_or_repair(page):
    doc = page(commands=RIGHT, paths={CHRONY}, more={**RTC, **SAVED})
    assert doc.within(doc.by_id("time-row")).find("form") != [] and doc.by_id("clk-rule") is None
    repair = doc.by_id("clk-repair")
    assert repair is not None
    assert repair.tag == "details" and not repair.has_attr("open") and "Install or repair" in repair.text
    cmd = doc.within(repair).by_id("clk-repair-cmd")
    assert UNIT in cmd.text and "49-lhpc-clock.rules" in cmd.text
    assert doc.within(doc.by_id("clk-switch")).by_id("clk-repair") is None


@pytest.fixture
def clock(web, csrf, monkeypatch):
    """(post(url, **form), the service calls it caused); the clock is never touched."""
    from lhpc.core.service_base import ActionResult
    calls = []
    real = ControllerService.clock_use

    def _use(self, row, value="", apply=False):
        calls.append((row, value, apply))
        return ActionResult(True, "The clock is set") if apply else real(self, row, value)
    monkeypatch.setattr(ControllerService, "clock_use", _use)
    monkeypatch.setattr(ControllerService, "clock_sync",
                        lambda self, on: calls.append(("sync", on)) or ActionResult(True, "switched"))
    client = web(system=FakeSystem(commands=RIGHT, paths={CHRONY, "/usr/bin/pkcheck", UNIT}, files=SAVED).system)

    def post(url, **form):
        return client.post(url, data={"_csrf": csrf(client), "return": PAGE, **form})
    post.client = client
    return post, calls


def test_a_row_asks_first_and_then_sets_what_was_asked(clock):
    post, calls = clock
    answer = post("/clock/use/hand", date="2026-12-20", time="16:52")
    doc = parse(answer.get_data(as_text=True))
    assert calls == [("hand", "2026-12-20 16:52", False)]
    assert "Sun 20 Dec 2026, 16:52" in doc.text
    assert "is switched off, so this time stays" in doc.text and "running stacks see the jump" in doc.text
    form = next(f for f in doc.find("form") if f["action"] == "/clock/use/hand")
    sent = {i["name"]: i["value"] for i in doc.within(form).find("input") if i["name"] != "_csrf"}
    assert doc.within(form).find("button")[0]["value"] == "slot-clock-hand"
    assert sent == {"return": PAGE, "confirmed": "yes", "shown_value": "2026-12-20 16:52"}
    done = post("/clock/use/hand", **sent)
    assert calls[1:] == [("hand", "2026-12-20 16:52", True)]
    assert done.status_code == 302 and done.headers["Location"].endswith(PAGE + "#time-row")


@pytest.mark.parametrize("ok, crl", [(True, "acted"), (True, "left"), (False, "acted"), (False, "left")])
def test_a_set_the_crl_check_did_not_find_current_answers_itself_and_goes_on_later(clock, monkeypatch, ok, crl):
    """After a tried set the CRL check acted (nginx's reload may end after the answer) or left the CRL out of date: a
    redirect's new connection could meet the old list, so the answer carries the result, a failure too, and says what
    to do if the Time page then shows a certificate error."""
    from lhpc.core.service_base import ActionResult
    post, _calls = clock
    said = "The clock is set: Sat 30 Jan 2027, 04:01:00." if ok else "Setting the clock failed: no answer in time."
    monkeypatch.setattr(ControllerService, "clock_use", lambda self, row, value="", apply=False: ActionResult(
        ok, said, data={"crl": crl}))
    done = post("/clock/use/hand", confirmed="yes", shown_value="2027-01-30 04:01")
    assert done.status_code == 200, done.status_code
    delay, url = done.headers["Refresh"].split(";")
    assert int(delay) == 5 and url.strip() == "url=/stacks?open=time#time-row"            # the page says 5 seconds
    doc = parse(done.get_data(as_text=True))
    assert said in doc.text and "5 seconds" in doc.text
    assert "certificate error" in doc.text and "again in a few minutes" in doc.text     # a failed or slow reload
    assert any(a["href"] == "/stacks?open=time#time-row" for a in doc.find("a"))


def test_a_set_that_worked_with_a_current_crl_goes_back_to_the_time_page(clock, monkeypatch):
    from lhpc.core.service_base import ActionResult
    post, _calls = clock
    monkeypatch.setattr(ControllerService, "clock_use", lambda self, row, value="", apply=False: ActionResult(
        True, "said", data={"crl": "current"}))
    done = post("/clock/use/hand", confirmed="yes", shown_value="2027-01-30 04:01")
    assert done.status_code == 302 and done.headers["Location"].endswith(PAGE + "#time-row")


def test_a_tried_set_that_failed_answers_itself_also_with_a_current_crl(clock, monkeypatch):
    """A timed-out set may still set the clock after the CRL check found the CRL current: the answer must not hang on a
    redirect's new connection."""
    from lhpc.core.service_base import ActionResult
    post, _calls = clock
    said = "Setting the clock failed: no answer in time. It reads Sat 30 Jan 2027, 04:01:00 now."
    monkeypatch.setattr(ControllerService, "clock_use", lambda self, row, value="", apply=False: ActionResult(
        False, said, data={"crl": "current"}))
    done = post("/clock/use/hand", confirmed="yes", shown_value="2027-01-30 04:01")
    assert done.status_code == 200 and int(done.headers["Refresh"].split(";")[0]) == 5
    assert said in parse(done.get_data(as_text=True)).text


def test_a_failed_switch_off_tried_no_set_and_goes_back_to_the_time_page(clock, monkeypatch):
    from lhpc.core.service_base import ActionResult
    post, _calls = clock
    monkeypatch.setattr(ControllerService, "clock_use", lambda self, row, value="", apply=False: ActionResult(
        False, "Setting the clock failed: Access denied.", data={"crl": ""}))
    done = post("/clock/use/hand", confirmed="yes", shown_value="2027-01-30 04:01")
    assert done.status_code == 302 and done.headers["Location"].endswith(PAGE + "#time-row")


def test_the_saved_row_sends_back_the_time_it_showed(clock):
    post, calls = clock
    doc = parse(post("/clock/use/saved").get_data(as_text=True))
    value = next(i["value"] for i in doc.find("input") if i["name"] == "shown_value")
    post("/clock/use/saved", confirmed="yes", shown_value=value)
    assert calls[-1] == ("saved", "1791479821.0", True)


def test_a_refused_time_comes_back_to_the_page_without_a_question(clock):
    post, calls = clock
    answer = post("/clock/use/browser", shown_value="soon", _slot="slot-clock-browser")
    assert answer.status_code == 302 and answer.headers["Location"].endswith("#time-row")
    assert calls == [("browser", "soon", False)]
    doc = parse(post.client.get(answer.headers["Location"].split("#")[0]).get_data(as_text=True))
    (banner,) = doc.find("div", class_="panel-result")
    rows = doc.within(doc.by_id("time-row")).find("tr")
    here = next(i for i, r in enumerate(rows) if r["data-src"] == "browser")
    assert rows[here + 1].index < banner.index <= rows[here + 1].end           # right under the row clicked
    assert "The clock was not set" in banner.text and banner.has_class("depnote-warn")


def test_the_switch_acts_at_once_and_returns_to_the_page(clock):
    post, calls = clock
    for word, on in (("on", True), ("off", False)):
        calls.clear()
        assert post(f"/clock/sync/{word}").status_code == 302
        assert calls == [("sync", on)]


def test_only_known_rows_with_a_token_are_taken(clock):
    post, calls = clock
    for url in ("/clock/use/ntp", "/clock/use/zone", "/clock/sync/maybe", "/clock/zone/on"):
        assert post(url).status_code == 404, url
    for url in ("/clock/use/hand", "/clock/sync/off"):
        assert post.client.post(url).status_code == 400, url
    assert calls == []
