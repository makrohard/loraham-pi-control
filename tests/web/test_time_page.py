"""The Time page (Apps > LoRaHAM Pi Control > Time): the clock's state and one row per time source."""
import pytest
from htmlq import parse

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
CHRONYD = {"dirs": {"/proc": ["412"]}, "files": {"/proc/412/comm": "chronyd\n"}}


@pytest.fixture
def page(web, monkeypatch):
    """`page(synced, **fake)` -> the page's document; the box's zone is Berlin."""
    import time
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()

    def _open(synced=False, *, url=PAGE, **fake):
        files = {**fake.pop("files", {}), **fake.pop("more", {})}
        monkeypatch.setattr(ControllerService, "_kernel_time_state",
                            lambda self: {"synced": synced, "maxerror_us": 1000 if synced else 9_000_000})
        return parse(web(system=FakeSystem(files=files, **fake).system).get(url).get_data(as_text=True))
    yield _open
    monkeypatch.undo()
    time.tzset()


def _row(doc, source):
    """(time, state) of one source's row, as text."""
    (row,) = doc.within(doc.by_id("time-row")).find("tr", **{"data-src": source})
    return tuple(cell.text for cell in doc.within(row).find("td"))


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
    assert _row(doc, "ntp") == ("", "not reachable")


def test_the_hardware_clock_set_the_clock(page):
    doc = page(more={**RTC, "/sys/class/rtc/rtc0/hctosys": "1\n"})
    assert _pill(doc) == "Time RTC"
    assert _row(doc, "rtc")[1] == "in use"


def test_an_offline_box_without_any_source(page):
    doc = page(paths={CHRONY, CHRONY_ON})
    assert _pill(doc) == "Time none"
    assert _row(doc, "ntp") == ("", "not reachable")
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
