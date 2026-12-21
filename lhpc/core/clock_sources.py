"""Where the box's clock can get its time from, read from files only (`System.fs`).

Each reader answers None for a source that is absent, unreadable or odd: no time is ever guessed.
"""

from __future__ import annotations

import calendar
import datetime
import time

_MAX_SMALL = 4 * 1024
_UNIT_DIR = "/usr/lib/systemd/system/"
# The sync services the system's own NTP switch handles on a Pi and a PC, each with the link that enables it.
_SYNC_UNITS = {"chrony.service": "multi-user.target.wants", "systemd-timesyncd.service": "sysinit.target.wants"}
_EPOCH_MAX = 2 ** 32          # past this a reading is garbage, not a time


def sync_state(fs, daemons: list) -> str:
    """The NTP switch as the system holds it: "on", "off", or "" when no sync service is installed.

    On = a time daemon runs, or an installed service is enabled: a crashed chrony stays on. A link whose
    service is not installed counts for nothing (installing chrony leaves timesyncd's behind)."""
    if daemons:
        return "on"
    installed = [(unit, wants) for unit, wants in _SYNC_UNITS.items() if fs.exists(_UNIT_DIR + unit)]
    if any(fs.exists(f"/etc/systemd/system/{wants}/{unit}") for unit, wants in installed):
        return "on"
    return "off" if installed else ""


def rtc_keeps_local_time(fs) -> bool:
    """The hardware clock holds local time, not UTC (a PC that also runs Windows): third line of /etc/adjtime."""
    return fs.read_text("/etc/adjtime", _MAX_SMALL).splitlines()[2:3] == ["LOCAL"]


def rtc_epoch(fs) -> float | None:
    """The hardware clock's time now; None also while it keeps local time."""
    if rtc_keeps_local_time(fs):
        return None
    text = fs.read_text("/sys/class/rtc/rtc0/since_epoch", _MAX_SMALL).strip()
    if not (text.isascii() and text.isdigit()):
        return None
    return float(text) if 0 < int(text) < _EPOCH_MAX else None


def saved_epoch(fs) -> float | None:
    """The time fake-hwclock saved last ("YYYY-MM-DD HH:MM:SS", UTC)."""
    text = fs.read_text("/etc/fake-hwclock.data", _MAX_SMALL).strip()
    try:
        epoch = calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None
    return float(epoch) if 0 < epoch < _EPOCH_MAX else None


def gnss_epoch(gps: dict) -> float | None:
    """The receiver's time from a GPS Monitor snapshot (`gps_monitor`), only with a 2D or 3D fix and a full date;
    counted on by the snapshot's `time_age` (the seconds since that time came in) when it has one."""
    if gps.get("state") not in ("2d", "3d") or not gps.get("time_has_date"):
        return None
    try:
        at = datetime.datetime.fromisoformat(str(gps.get("time")).removesuffix("Z"))
    except ValueError:
        return None
    age = gps.get("time_age")
    lag = age if isinstance(age, (int, float)) and not isinstance(age, bool) else 0.0
    return at.replace(tzinfo=datetime.UTC).timestamp() + lag
