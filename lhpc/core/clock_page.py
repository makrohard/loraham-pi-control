"""The Time page (Apps > LoRaHAM Pi Control > Time): what sets the box's clock, and the times it could take."""

from __future__ import annotations

import getpass
import time

from . import clock_sources, deps

# The pill that says a source holds the clock -> that source's row. Under any other pill no row is in use.
_IN_USE = {"NTP": "ntp", "GNSS": "gnss", "RTC": "rtc"}


def clock_text(epoch: float, *, seconds: bool = True) -> str:
    """A time as the page shows it, in the box's own zone."""
    return time.strftime("%a %d %b %Y, %H:%M:%S" if seconds else "%a %d %b %Y, %H:%M", time.localtime(epoch))


def view(svc) -> dict:
    """The page's data: the clock's state (`_time_state`), the switch and one row per source.

    Files only, beside two cached reads: the `chronyc` one of `_time_state` and `clock_supported`. The browser
    fills what only it can know: its own time, and GNSS from /api/gps, so that a page load never waits for a
    receiver. `use` = the row has a "Use this"; time.js shows those of the two rows it fills. `waits`: the switch is on
    and no source holds the clock, "syncing" in chronyd's first minute, else "source"; time.js then asks for one."""
    fs = svc._system.fs
    now = svc._time_state(fs)
    sync = clock_sources.sync_state(fs, now.get("daemons") or [])
    in_use = _IN_USE.get(now["label"], "")
    rows = [_ntp_row(now, sync), {"id": "gnss", "label": "GNSS", "state": "…"},
            _rtc_row(fs, now["rtc_present"]), _saved_row(fs),
            {"id": "browser", "label": "This phone or computer"}]
    supported = svc.clock_supported()
    for row in rows:
        row["in_use"] = row["id"] == in_use
        usable = sync == "off" if row["id"] == "ntp" else row["id"] in ("gnss", "browser") or row.get("epoch") is not None
        row["use"] = supported and usable and not row["in_use"]
        row["text"] = clock_text(row["epoch"]) if row.get("epoch") is not None else ""
    waits = "" if sync != "on" or now["label"] in ("NTP", "GNSS") else "syncing" if now.get("syncing") else "source"
    lt = time.localtime(now["epoch"])
    return {"time": now, "sync": sync, "waits": waits, "rows": rows, "text": clock_text(now["epoch"]),
            "utc": time.strftime("%H:%M:%S", time.gmtime(now["epoch"])),
            "zone": time.strftime("%Z", lt), "offset_s": lt.tm_gmtoff,
            "date": time.strftime("%Y-%m-%d", lt), "minute": time.strftime("%H:%M", lt),
            "supported": supported, "install": deps.clock_rule_install_cmd(getpass.getuser()),
            "back_note": sync == "off" and any(svc.stack_running(s.id) for s in svc.stacks())}


def _ntp_row(now: dict, sync: str) -> dict:
    """LHPC asks no server: the row has a time only while NTP holds the clock, and it is the clock's own."""
    row = {"id": "ntp", "label": "Internet (NTP)"}
    if now["label"] == "NTP":
        return {**row, "epoch": now["epoch"]}
    if sync != "on":
        return {**row, "state": "switched off" if sync else "not installed"}
    if now.get("syncing"):
        return {**row, "state": "synchronising…"}
    if now["label"] in ("…", "dup"):               # the source is not known, or two daemons steer
        return {**row, "state": "not known"}
    if now["label"] == "GNSS":                     # chrony took GPS; a server may answer again by now
        return {**row, "state": "not in use"}
    return {**row, "state": "no usable time", "warn": True}


def _rtc_row(fs, present: bool) -> dict:
    row = {"id": "rtc", "label": "Hardware clock"}
    if not present:
        return {**row, "state": "none"}
    if clock_sources.rtc_keeps_local_time(fs):
        return {**row, "state": "not usable", "note": "It keeps local time."}
    epoch = clock_sources.rtc_epoch(fs)
    return {**row, "epoch": epoch, "state": "not readable" if epoch is None else "available"}


def _saved_row(fs) -> dict:
    row = {"id": "saved", "label": "Saved time"}
    if not fs.exists("/etc/fake-hwclock.data"):
        return {**row, "state": "none"}
    epoch = clock_sources.saved_epoch(fs)
    return {**row, "epoch": epoch, "state": "not readable" if epoch is None else "available"}
