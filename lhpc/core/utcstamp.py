"""The one UTC timestamp text LHPC writes and reads, e.g. `2026-01-31T12:00:00Z` (whole seconds, `Z`): the job results,
the auto-install marker, the power record, the backup meta and the RF-log export all use it. stdlib only."""

from __future__ import annotations

import calendar
import re
import time

FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def stamp(epoch=None) -> str:
    """`epoch` (seconds since 1970; None: now) as the UTC timestamp text."""
    return time.strftime(FORMAT, time.gmtime(epoch))


def parse_epoch(ts) -> int | None:
    if not (isinstance(ts, str) and _TS_RE.match(ts)):
        return None
    try:
        return calendar.timegm(time.strptime(ts, FORMAT))
    except (ValueError, OverflowError):
        return None
