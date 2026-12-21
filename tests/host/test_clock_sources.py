"""The readers behind the Time page: the NTP switch, the hardware clock and the saved time, each from files."""
import pytest

from lhpc.core import clock_sources
from lhpc.core.probes.backends import FakeSystem

CHRONY = "/usr/lib/systemd/system/chrony.service"
CHRONY_ON = "/etc/systemd/system/multi-user.target.wants/chrony.service"
TIMESYNCD = "/usr/lib/systemd/system/systemd-timesyncd.service"
TIMESYNCD_ON = "/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service"
RTC = "/sys/class/rtc/rtc0/since_epoch"


def _fs(*paths, **files):
    return FakeSystem(paths=set(paths), files=files.get("files", {})).system.fs


@pytest.mark.parametrize("why, paths, daemons, expect", [
    ("chrony runs and is enabled", (CHRONY, CHRONY_ON), ["chrony"], "on"),
    ("chrony crashed: its link stays", (CHRONY, CHRONY_ON), [], "on"),
    ("timesyncd enabled, not up yet", (TIMESYNCD, TIMESYNCD_ON), [], "on"),
    ("a daemon the switch does not know", (), ["ntpd"], "on"),
    ("chrony switched off", (CHRONY,), [], "off"),
    ("chrony off, the link of the replaced timesyncd is left", (CHRONY, TIMESYNCD_ON), [], "off"),
    ("no sync service at all", (), [], ""),
    ("only a leftover link", (TIMESYNCD_ON,), [], ""),
])
def test_the_switch_is_read_from_the_systems_own_files(why, paths, daemons, expect):
    assert clock_sources.sync_state(_fs(*paths), daemons) == expect, why


@pytest.mark.parametrize("text, adjtime, expect", [
    ("1797000000\n", "", 1797000000.0),
    ("1797000000\n", "0.0 0 0.0\n0\nUTC\n", 1797000000.0),
    ("1797000000\n", "0.0 0 0.0\n0\nLOCAL\n", None),
    ("", "", None), ("soon\n", "", None), ("-5\n", "", None), ("0\n", "", None), ("9" * 30, "", None),
])
def test_the_hardware_clock_counts_only_as_a_time_in_utc(text, adjtime, expect):
    fs = _fs(files={RTC: text, "/etc/adjtime": adjtime})
    assert clock_sources.rtc_epoch(fs) == expect
    assert clock_sources.rtc_keeps_local_time(fs) == ("LOCAL" in adjtime)


@pytest.mark.parametrize("text, expect", [
    ("2026-12-20 15:17:01\n", 1797779821.0),
    ("", None), ("2026-12-20\n", None), ("2026-13-40 15:17:01\n", None), ("1969-12-31 23:00:00\n", None),
])
def test_the_saved_time_is_read_as_utc(text, expect):
    assert clock_sources.saved_epoch(_fs(files={"/etc/fake-hwclock.data": text})) == expect


@pytest.mark.parametrize("gps, expect", [
    ({"state": "3d", "time": "2026-12-20T15:17:01.000Z", "time_has_date": True}, 1797779821.0),      # gpsd
    ({"state": "2d", "time": "2026-12-20 15:17:01", "time_has_date": True}, 1797779821.0),           # a direct receiver
    ({"state": "no-fix", "time": "2026-12-20T15:17:01.000Z", "time_has_date": True}, None),
    ({"state": "3d", "time": "15:17:01", "time_has_date": False}, None),
    ({"state": "3d", "time": None, "time_has_date": True}, None),
    ({}, None),
])
def test_the_receivers_time_counts_only_with_a_fix_and_a_date(gps, expect):
    assert clock_sources.gnss_epoch(gps) == expect


@pytest.mark.parametrize("age, expect", [(1.2, 1797779822.2), (None, 1797779821.0), ("1.2", 1797779821.0),
                                         (True, 1797779821.0)])
def test_the_receivers_time_is_counted_on_by_its_age_only_when_that_is_a_number(age, expect):
    """The `None`, `"1.2"` and `True` rows are controls: green on the parent too (no age is added for them)."""
    gps = {"state": "3d", "time": "2026-12-20T15:17:01.000Z", "time_has_date": True, "time_age": age}
    assert clock_sources.gnss_epoch(gps) == pytest.approx(expect, abs=1e-6)
