"""The GPS Monitor's satellite list against gpsd's real cadence (field row D2).

gpsd sends a SKY every second but carries the satellite list in only every fifth one (5.0 s,
measured on the field box; the others are DOP-only). The console reads 2.5 s, then polls again 3 s
after the answer; that cycle drifts against the 5 s period and missed the list for runs of up to
~27 s, past the 20 s the memo then covered (5 of 20 polls empty on the box). A read without a list
now waits for the next one, bounded, and a list is remembered for 30 s.
"""

import json
import types

import pytest

from lhpc.core import gps as _gps

_SHIPPED_MEMO_S, _SHIPPED_WAIT_S = _gps.SKY_MEMO_S, _gps.SKY_WAIT_S     # before the isolation fixture sets its own

VERSION = b'{"class":"VERSION","release":"3.25","proto_major":3,"proto_minor":15}\n'
DEV_A = b'{"class":"DEVICES","devices":[{"path":"/dev/ttyACM0","driver":"u-blox"}]}\n'


def _line(obj) -> bytes:
    return (json.dumps(obj) + "\n").encode()


A, B = "/dev/ttyACM0", "/dev/ttyACM1"
DEV_AB = _line({"class": "DEVICES", "devices": [{"path": A}, {"path": B}]})


def _tpv(device=A) -> bytes:
    return _line({"class": "TPV", "device": device, "mode": 3, "lat": 51.5, "lon": -0.12})


def _dop_sky(device=A) -> bytes:
    return _line({"class": "SKY", "device": device, "hdop": 0.9, "uSat": 27})


def _sky(*prns, device=A) -> bytes:
    return _line({"class": "SKY", "device": device, "nSat": len(prns), "uSat": len(prns),
                  "satellites": [{"PRN": p, "el": 30, "az": 90, "ss": 30, "used": True}
                                 for p in prns]})


def _field_cadence(fake_clock, monkeypatch, list_every):
    """`_gpsd_lines` at the field's cadence on `fake_clock`: a TPV and a DOP-only SKY every second, the list in every
    `list_every`th. The field's wait and memo times are set. Returns the list of reads, one deadline each."""
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 6.0)
    monkeypatch.setattr(_gps, "SKY_MEMO_S", 30.0)
    monkeypatch.setattr(_gps, "time", types.SimpleNamespace(monotonic=fake_clock.monotonic))
    t0, reads = fake_clock.monotonic(), []

    def lines(_host, _port, _request, deadline):
        reads.append(deadline)
        yield from (("json", json.loads(ln)) for ln in (VERSION, DEV_A))
        while True:
            k = int(fake_clock.monotonic() - t0) + 1            # the next whole second of gpsd's own cadence
            if t0 + k > deadline:
                break
            fake_clock.advance(t0 + k - fake_clock.monotonic())
            for ln in (_tpv(), _dop_sky(), *([_sky(1, 2, 3)] if k % list_every == 0 else [])):
                yield "json", json.loads(ln)
        fake_clock.advance(max(0.0, deadline - fake_clock.monotonic()))
    monkeypatch.setattr(_gps, "_gpsd_lines", lines)
    return reads


# --- the bounded wait ----------------------------------------------------------------------------
# The wait is a second connection to gpsd. `preloaded_gpsd` hands each connection its script already
# written, so the budget's read never races a fake's thread; whether a read waited is its connection
# count: one connection is no wait, two are the budget's read and the wait.

def test_a_list_arriving_after_the_budget_is_waited_for(preloaded_gpsd, monkeypatch):
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 1.5)
    srv = preloaded_gpsd([VERSION, DEV_A, _tpv(), _dop_sky()],
                         [VERSION, DEV_A, _tpv(), _dop_sky(), _sky(3, 7), _tpv()])
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert r["state"] == "3d" and [s["prn"] for s in r["satellites"]] == [3, 7]
    assert r["sats_seen"] == 2 and srv.connects == 2


def test_the_wait_takes_the_whole_burst_of_a_list(preloaded_gpsd, monkeypatch):
    # gpsd sends one list as several SKYs in a row, each with more satellites (16, 26, 29, 46, 50
    # on the field box); the wait ends with the message after the burst, not at its first SKY.
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 1.5)
    srv = preloaded_gpsd([VERSION, DEV_A, _tpv(), _dop_sky()],
                         [VERSION, DEV_A, _tpv(), _dop_sky(),
                          _sky(3), _sky(3, 7), _sky(3, 7, 9), _tpv()])
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert [s["prn"] for s in r["satellites"]] == [3, 7, 9] and r["sats_seen"] == 3
    assert srv.connects == 2


def test_without_a_list_in_the_wait_the_read_ends_at_the_bound(fake_clock, monkeypatch):
    # The wait counts from the read's start, not from the end of its budget.
    reads = _field_cadence(fake_clock, monkeypatch, list_every=1000)
    t0 = fake_clock.monotonic()
    r = _gps.gpsd_snapshot("gpsd.test", 2947, timeout=2.5)
    assert r["state"] == "3d" and r["satellites"] == [] and r["sats_seen"] is None
    assert len(reads) == 2 and fake_clock.monotonic() - t0 == pytest.approx(6.0)


def test_a_remembered_list_ends_the_read_at_its_budget(preloaded_gpsd, monkeypatch):
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 3.0)
    srv = preloaded_gpsd([VERSION, DEV_A, _tpv(), _sky(5)],
                         [VERSION, DEV_A, _tpv(), _dop_sky()])
    _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert srv.connects == 1
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert srv.connects == 2 and [s["prn"] for s in r["satellites"]] == [5]      # no wait


# Two receivers on one gpsd: only the device whose position the snapshot shows decides the wait.

@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_a_receiver_without_satellite_reports_waits_once_per_memo_window(preloaded_gpsd,
                                                                         fake_clock, monkeypatch):
    # NMEA without GSV: positions and DOP-only SKYs, never a list. Waiting on every read would
    # slow every poll by the whole wait; one wait per memo window finds out, then reads are short.
    # The memo's age is on the module's clock, here the fake one; the reads still end at their
    # budgets in real time.
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 0.8)
    monkeypatch.setattr(_gps, "SKY_MEMO_S", 2.5)
    monkeypatch.setattr(_gps, "time", types.SimpleNamespace(monotonic=fake_clock.monotonic))
    srv = preloaded_gpsd([VERSION, DEV_A, _tpv(), _dop_sky()])

    def read():
        before = srv.connects
        r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
        assert r["state"] == "3d" and r["satellites"] == [] and r["sats_seen"] is None
        return srv.connects - before

    assert read() == 2                              # the one wait
    assert read() == 1                              # stamped: no wait
    fake_clock.advance(2.6)
    assert read() == 2                              # the stamp expired: one wait again


def test_another_devices_fresh_list_does_not_skip_the_wait(preloaded_gpsd, monkeypatch):
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 1.5)
    srv = preloaded_gpsd([VERSION, DEV_AB, _tpv(A), _sky(3, 7, device=A), _tpv(A)],   # A remembered
                         [VERSION, DEV_AB, _tpv(B), _dop_sky(B)],
                         [VERSION, DEV_AB, _tpv(B), _dop_sky(B), _sky(5, device=B), _tpv(B)])
    first = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert first["device"] == A and [s["prn"] for s in first["satellites"]] == [3, 7]
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert r["device"] == B and [s["prn"] for s in r["satellites"]] == [5]
    assert srv.connects == 3


def test_another_devices_list_does_not_end_the_wait(preloaded_gpsd, monkeypatch):
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 1.5)
    srv = preloaded_gpsd([VERSION, DEV_AB, _tpv(B), _dop_sky(B)],
                         [VERSION, DEV_AB, _tpv(B), _sky(3, device=A), _tpv(B),
                          _sky(5, device=B), _tpv(B)])
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert r["device"] == B and [s["prn"] for s in r["satellites"]] == [5]
    assert srv.connects == 2


def test_no_wait_without_a_position(preloaded_gpsd, monkeypatch):
    monkeypatch.setattr(_gps, "SKY_WAIT_S", 3.0)
    srv = preloaded_gpsd([VERSION, DEV_A, _dop_sky()])
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.3)
    assert r["state"] == "gpsd-no-data" and srv.connects == 1


def test_a_tpv_that_ends_the_wait_is_not_taken_and_the_kept_time_ages_on(fake_clock, monkeypatch):
    # The box's reads (M-2b): the wait often ends on the next second's TPV, which is not read; the time
    # shown is the one before it, so its age runs on to the end of the wait.
    monkeypatch.setattr(_gps, "time", types.SimpleNamespace(monotonic=fake_clock.monotonic))
    monkeypatch.setattr(_gps, "_SKY_MEMO", {})
    first = _line({"class": "TPV", "device": A, "mode": 3, "lat": 51.5, "lon": -0.12, "time": "2026-09-19T12:34:56.000Z"})
    next_ = _line({"class": "TPV", "device": A, "mode": 3, "lat": 51.5, "lon": -0.12, "time": "2026-09-19T12:34:57.000Z"})
    reads = iter([[(0.0, VERSION), (0.0, DEV_A), (0.3, first), (0.0, _dop_sky())],     # the budget's read, to 2.5
                  [(0.0, VERSION), (0.0, DEV_A), (0.5, _sky(3, 7)), (0.5, next_)]])     # the wait, ends at 3.5

    def lines(host, port, request, deadline):
        for later, line in next(reads):
            fake_clock.advance(later)
            yield "json", json.loads(line)
        fake_clock.advance(max(0.0, deadline - fake_clock.monotonic()))
    monkeypatch.setattr(_gps, "_gpsd_lines", lines)
    r = _gps.gpsd_snapshot("gpsd.test", 2947, timeout=2.5)
    assert [s["prn"] for s in r["satellites"]] == [3, 7] and r["time"] == "2026-09-19T12:34:56.000Z"
    assert r["time_age"] == pytest.approx(3.2, abs=1e-9)


def test_the_memo_covers_the_measured_worst_miss():
    # ~27 s measured (a 5.5 s read cycle against the 5.0 s list period); the wait covers a period.
    assert _SHIPPED_MEMO_S >= 30.0 and _SHIPPED_WAIT_S >= 6.0


# --- the field cadence ---------------------------------------------------------------------------

@pytest.mark.parametrize("phase", [0.2, 1.2, 2.2, 3.2, 4.2])     # s into the 5 s list period at the first poll
def test_the_console_poll_never_shows_an_empty_sky_at_the_field_cadence(fake_clock, monkeypatch, phase):
    """The row on a fake clock, with the field's own times: the list every 5 s; 20 polls, each reads 2.5 s and starts
    3 s after the previous answer."""
    _field_cadence(fake_clock, monkeypatch, list_every=5)
    fake_clock.advance(phase)
    counts = []
    for _ in range(20):
        counts.append(len(_gps.gpsd_snapshot("gpsd.test", 2947, timeout=2.5)["satellites"]))
        fake_clock.advance(3.0)
    assert counts == [3] * 20
