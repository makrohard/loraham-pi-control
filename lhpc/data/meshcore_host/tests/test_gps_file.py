"""LHPC's position for openHop's own GPS file source."""
from __future__ import annotations

import asyncio
import calendar
import os
import stat
import time

import pytest
from meshcore_host import gps_file
from meshcore_host.config import ConfigError
from meshcore_host.gps_file import NmeaFile, sentences


def _xor(body: str) -> str:
    """NMEA's checksum, computed here independently of the module under test."""
    value = 0
    for ch in body:
        value ^= ord(ch)
    return f"{value:02X}"


def _valid(line: str) -> bool:
    body, _, cs = line[1:].partition("*")
    return _xor(body) == cs


def test_rmc_and_gga_carry_the_position_and_valid_checksums():
    now = calendar.timegm((2026, 10, 17, 12, 34, 56, 0, 0, 0))
    rmc, gga = sentences(50.5, -7.25, now).splitlines()
    rmc_body = "GPRMC,123456.00,A,5030.0000,N,00715.0000,W,0.0,0.0,171026,,,A"
    gga_body = "GPGGA,123456.00,5030.0000,N,00715.0000,W,1,08,1.0,0.0,M,0.0,M,,"
    assert (rmc, gga) == (f"${rmc_body}*{_xor(rmc_body)}", f"${gga_body}*{_xor(gga_body)}")
    assert _valid(rmc) and _valid(gga)


def test_no_position_writes_an_empty_file(tmp_path):
    f = NmeaFile(str(tmp_path / "run" / "gps.nmea"))
    f.set_position(50.5, 8.0)
    f.write()
    assert "$GPRMC" in f.path.read_text()
    assert stat.S_IMODE(f.path.stat().st_mode) == 0o600
    f.set_position(None, None)
    f.write()
    assert f.path.read_text() == ""


class _Stop(Exception):
    pass


def test_the_file_is_rewritten_every_period_with_the_current_time(tmp_path, monkeypatch):
    """Two writes, observed by an injected wait (no wall clock): each period rewrites the file and
    its sentences carry the time of that write."""
    stamps = iter([calendar.timegm((2026, 10, 17, 12, 0, s, 0, 0, 0)) for s in (0, 2)])
    monkeypatch.setattr(time, "time", lambda: next(stamps))
    seen = []

    async def wait(period):
        seen.append((period, f.path.read_text().split(",")[1]))
        if len(seen) == 2:
            raise _Stop
    f = NmeaFile(str(tmp_path / "gps.nmea"), wait=wait)
    f.set_position(50.5, 8.0)
    with pytest.raises(_Stop):
        asyncio.run(f._run())
    assert seen == [(2.0, "120000.00"), (2.0, "120002.00")]


STEP_S = 5.0                                       # a named bound for the start and for the stop


def test_stop_ends_the_loop_and_empties_the_file(tmp_path):
    """gate 2 r2a F2: the original task is held and checked inside the loop right after stop(), so
    the runner's own cancellation at shutdown cannot stand in for stop()."""
    async def run():
        waiting = asyncio.Event()

        async def wait(_period):
            waiting.set()
            await asyncio.Event().wait()           # held until stop() cancels it
        f = NmeaFile(str(tmp_path / "gps.nmea"), wait=wait)
        f.set_position(50.5, 8.0)
        f.start()
        task = f._task
        try:
            await asyncio.wait_for(waiting.wait(), STEP_S)     # the first write happened (an event)
            assert "$GPRMC" in f.path.read_text()
            await asyncio.wait_for(f.stop(), STEP_S)
            assert task.done() and f._task is None and f.path.read_text() == ""
        finally:
            if not task.done():
                task.cancel()
    asyncio.run(run())


def test_a_link_planted_at_the_tmp_name_is_not_written_through(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (tmp_path / ".gps.nmea.tmp").symlink_to(victim)
    f = NmeaFile(str(tmp_path / "gps.nmea"))
    f.set_position(50.5, 8.0)
    assert f.write() is False
    assert victim.read_text() == "keep" and not (tmp_path / "gps.nmea").exists()


def test_a_tmp_file_another_account_left_is_not_taken_over(tmp_path, monkeypatch):
    """A regular file at the tmp name that is not ours stays as it is and never becomes the GPS file."""
    planted = tmp_path / ".gps.nmea.tmp"
    planted.write_text("planted")
    uid = os.geteuid()
    monkeypatch.setattr(gps_file.os, "geteuid", lambda: uid + 1)     # the tmp now reads as another account's
    f = NmeaFile(str(tmp_path / "gps.nmea"))
    f.set_position(50.5, 8.0)
    assert f.write() is False
    assert planted.read_text() == "planted" and not (tmp_path / "gps.nmea").exists()


def test_a_tmp_file_of_ours_left_behind_is_replaced(tmp_path):
    (tmp_path / ".gps.nmea.tmp").write_text("left by an earlier write")
    f = NmeaFile(str(tmp_path / "gps.nmea"))
    f.set_position(50.5, 8.0)
    assert f.write() is True
    lines = (tmp_path / "gps.nmea").read_text().splitlines()
    assert [line[:7] for line in lines] == ["$GPRMC,", "$GPGGA,"] and all(_valid(line) for line in lines)
    assert not (tmp_path / ".gps.nmea.tmp").exists()


@pytest.mark.parametrize("case", ["foreign owner", "directory at the path", "directory at the tmp name",
                                  "our old file, directory at the tmp name"])
def test_a_gps_file_another_account_owns_refuses_the_start(tmp_path, monkeypatch, case):
    """The shared /dev/shm: a file another account created first (or a directory at the file or
    its tmp name, which blocks our write, also over our own old file) refuses the start, so openHop
    never reads a position this start did not write."""
    path = tmp_path / "gps.nmea"
    if case == "foreign owner":
        path.write_text("")
        uid = os.geteuid()
        monkeypatch.setattr(gps_file.os, "geteuid", lambda: uid + 1)
    elif case == "directory at the path":
        path.mkdir()
    else:
        if case.startswith("our old file"):
            path.write_text("$GPRMC,old\n")
        (tmp_path / ".gps.nmea.tmp").mkdir()
    f = NmeaFile(str(path), wait=lambda _period: asyncio.Event().wait())

    async def start():                             # start() runs inside the host's event loop
        try:
            f.start()
        finally:
            if f._task is not None:
                f._task.cancel()
    f.set_position(50.5, 8.0)
    with pytest.raises(ConfigError, match=str(path)):
        asyncio.run(start())
    assert f._task is None
