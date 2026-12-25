"""The GPS Monitor's gpsd side: the bounded JSON reader against the fake gpsd, the view for every
source, the ownership helper's corrected contract, and the NMEA window. No hardware anywhere."""

import contextlib
import copy
import json
import socket
import types

import pytest

from lhpc.core import gps as _gps
from lhpc.core import system_box
from lhpc.core.config import save_gps
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

VERSION = b'{"class":"VERSION","release":"3.25","proto_major":3,"proto_minor":15}\n'
DEV_A = b'{"class":"DEVICES","devices":[{"path":"/dev/ttyACM0","driver":"u-blox"}]}\n'
DEV_AB = (b'{"class":"DEVICES","devices":[{"path":"/dev/ttyACM0"},'
          b'{"path":"/dev/ttyACM1"}]}\n')
DEV_NONE = b'{"class":"DEVICES","devices":[]}\n'


def _tpv(mode, lat=51.5, lon=-0.12, device="/dev/ttyACM0", **extra):
    d = {"class": "TPV", "mode": mode, "time": "2026-09-19T12:34:56.000Z"}
    if device:
        d["device"] = device
    if mode >= 2:
        d.update(lat=lat, lon=lon)
    d.update(extra)
    return (json.dumps(d) + "\n").encode()


def _sky(sats, device="/dev/ttyACM0", **extra):
    d = {"class": "SKY", "satellites": sats}
    if device:
        d["device"] = device
    d.update(extra)
    return (json.dumps(d) + "\n").encode()


def _sat(prn, el=45, az=180, ss=30, used=True):
    return {"PRN": prn, "el": el, "az": az, "ss": ss, "used": used}


@contextlib.contextmanager
def _refusing_port():
    """A loopback port that refuses every connection: bound here and never listening, so no other
    process can be serving it (a fixed "unused" port such as 1 is a guess about the host)."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        yield s.getsockname()[1]
    finally:
        s.close()


def _snap(fake_gpsd, *lines, timeout=1.2):
    srv = fake_gpsd(json_lines=[VERSION, *lines])
    return _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=timeout)


# --- the four-way contract ---------------------------------------------------------------------

def test_connection_failure_is_unavailable():
    with _refusing_port() as port:
        r = _gps.gpsd_snapshot("127.0.0.1", port, timeout=0.5)
    assert not r["ok"] and r["state"] == "unavailable" and r["error"]


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_an_unsupported_address_family_falls_through_to_the_next_address(fake_gpsd, monkeypatch):
    """`localhost` resolving to ::1 first on a box with IPv6 disabled: the IPv6 socket cannot even
    be created, and the IPv4 address after it must still be tried."""
    import errno
    srv = fake_gpsd(json_lines=[VERSION, DEV_A, _tpv(3)])
    real_socket = socket.socket

    def _socket(family=-1, *a, **k):
        if family == socket.AF_INET6:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        return real_socket(family, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", srv.port, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", srv.port))])
    monkeypatch.setattr(socket, "socket", _socket)
    r = _gps.gpsd_snapshot("localhost", srv.port, timeout=1.2)
    assert r["ok"] and r["state"] == "3d", r


def test_empty_devices_is_no_device_and_exits_early(fake_gpsd):
    r = _snap(fake_gpsd, DEV_NONE, _tpv(3))
    assert r["ok"] and r["state"] == "no-device" and r["lat"] is None


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_device_listed_but_no_tpv_is_no_data_not_receiver(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _sky([_sat(1)]))
    assert r["state"] == "gpsd-no-data" and r["devices"] == ["/dev/ttyACM0"]


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_tpv_without_sky_is_a_fix_with_satellites_na(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _tpv(3, altMSL=120.5))
    assert r["state"] == "3d" and r["lat"] == 51.5 and r["sats_seen"] is None
    assert r["alt"] == 120.5 and r["alt_kind"] == "msl"


# --- the last satellite list per device bridges a window without one -------------------------
# gpsd sends a satellite SKY only every few seconds (5.00 s on the field box), so a 2.5 s window
# can miss it. One fake gpsd serves both polls; its lines change between the two connections.

def _two_polls(fake_gpsd, first, second):
    srv = fake_gpsd(json_lines=[VERSION, DEV_A, _tpv(3), *first])
    _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=1.2)
    srv.json_lines = [VERSION, DEV_A, _tpv(3), *second]
    return _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=1.2)


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_a_window_without_a_satellite_report_keeps_the_last_list(fake_gpsd):
    r = _two_polls(fake_gpsd, [_sky([_sat(3), _sat(7), _sat(12)])], [])
    assert [s["prn"] for s in r["satellites"]] == [3, 7, 12] and r["sats_seen"] == 3


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_a_dop_only_report_does_not_replace_the_last_list(fake_gpsd):
    r = _two_polls(fake_gpsd, [_sky([_sat(3)])],
                   [(json.dumps({"class": "SKY", "device": "/dev/ttyACM0", "hdop": 1.1}) + "\n").encode()])
    assert [s["prn"] for s in r["satellites"]] == [3]


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_a_list_older_than_the_stale_bound_is_not_used(fake_gpsd, monkeypatch):
    monkeypatch.setattr(_gps, "SKY_MEMO_S", 0.0)
    r = _two_polls(fake_gpsd, [_sky([_sat(3)])], [])
    assert r["satellites"] == [] and r["sats_seen"] is None


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_the_age_bound_counts_from_the_start_of_the_read_that_saw_the_list(fake_gpsd, monkeypatch):
    # Each poll reads for its whole 1.2 s budget. The list may have arrived at the first read's
    # start, so at the second read's end it can be ~2.4 s old: a 1.5 s bound must refuse it (a stamp
    # taken at the first read's END would make it look 1.2 s old and serve it).
    monkeypatch.setattr(_gps, "SKY_MEMO_S", 1.5)
    r = _two_polls(fake_gpsd, [_sky([_sat(3)])], [])
    assert r["satellites"] == [] and r["sats_seen"] is None


@pytest.mark.parametrize("second, prns", [([_sky([_sat(5)])], [5]), ([_sky([])], [])],
                         ids=["a new list wins", "an empty list is the truth"])
@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_a_satellite_report_in_the_window_replaces_the_last_list(fake_gpsd, second, prns):
    r = _two_polls(fake_gpsd, [_sky([_sat(3)])], second)
    assert [s["prn"] for s in r["satellites"]] == prns


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_the_last_list_belongs_to_one_gpsd(fake_gpsd):
    _snap(fake_gpsd, DEV_A, _tpv(3), _sky([_sat(3)]))
    r = _snap(fake_gpsd, DEV_A, _tpv(3))                      # another fake gpsd: another port
    assert r["satellites"] == [] and r["sats_seen"] is None


# --- collecting for the whole budget, per device ---------------------------------------------

@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_a_later_tpv_in_the_session_wins(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _tpv(1), _tpv(3))
    assert r["state"] == "3d"


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_losing_the_fix_clears_position_and_altitude(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _tpv(3, altMSL=10.0), _tpv(1))
    assert r["state"] == "no-fix" and r["lat"] is None and r["alt"] is None


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_mode_1_with_coordinates_renders_no_position(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _tpv(1, lat=51.5, lon=-0.12) if False else
              (json.dumps({"class": "TPV", "device": "/dev/ttyACM0", "mode": 1,
                           "lat": 51.5, "lon": -0.12}) + "\n").encode())
    assert r["state"] == "no-fix" and r["lat"] is None


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_sky_from_another_device_never_joins_a_tpv(fake_gpsd):
    r = _snap(fake_gpsd, DEV_AB, _tpv(3, device="/dev/ttyACM0"),
              _sky([_sat(7)], device="/dev/ttyACM1"))
    assert r["state"] == "3d" and r["device"] == "/dev/ttyACM0" and r["satellites"] == []


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_two_tpv_devices_are_ambiguous_never_merged(fake_gpsd):
    r = _snap(fake_gpsd, DEV_AB, _tpv(3, device="/dev/ttyACM0"),
              _tpv(2, lat=1.0, lon=2.0, device="/dev/ttyACM1"))
    assert r["state"] == "ambiguous" and r["lat"] is None and not r["nmea_ok"]
    assert "/dev/ttyACM0" in r["note"] and "/dev/ttyACM1" in r["note"]


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_untagged_tpv_with_one_device_is_attributed(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _tpv(3, device=None))
    assert r["state"] == "3d" and r["device"] == "/dev/ttyACM0" and r["nmea_ok"]


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_untagged_tpv_beside_several_devices_keeps_the_ambiguity(fake_gpsd):
    r = _snap(fake_gpsd, DEV_AB, _tpv(3, device="/dev/ttyACM0"), _tpv(3, device=None))
    assert r["state"] == "3d" and r["device"] == "/dev/ttyACM0"
    assert not r["nmea_ok"] and "unresolved" in r["note"]
    r2 = _snap(fake_gpsd, DEV_AB, _tpv(3, device=None))
    assert r2["state"] == "ambiguous"


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_non_gps_device_in_the_list_does_not_become_a_receiver(fake_gpsd):
    devs = (b'{"class":"DEVICES","devices":[{"path":"/dev/ttyACM0"},'
            b'{"path":"tcp://ais.example:1234","flags":4}]}\n')
    r = _snap(fake_gpsd, devs)
    assert r["state"] == "gpsd-no-data"


# --- fields, framing, finiteness ---------------------------------------------------------------

@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_altitude_datum_order_and_legacy_fallback(fake_gpsd):
    assert _snap(fake_gpsd, DEV_A, _tpv(3, altHAE=50.0))["alt_kind"] == "hae"
    r = _snap(fake_gpsd, DEV_A, _tpv(3, alt=33.0))
    assert r["alt"] == 33.0 and r["alt_kind"] == "legacy"
    r = _snap(fake_gpsd, DEV_A, _tpv(3, altMSL=1.0, altHAE=2.0, alt=3.0))
    assert r["alt"] == 1.0 and r["alt_kind"] == "msl"


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 2.40 s serial)
def test_an_altitude_too_large_for_a_float_is_skipped_for_the_next_datum(fake_gpsd):
    # L24 F1, the class: a 401-digit JSON integer is not a finite number (math.isfinite raised).
    r = _snap(fake_gpsd, DEV_A, _tpv(3, altMSL=10 ** 400, altHAE=2.0))
    assert r["alt"] == 2.0 and r["alt_kind"] == "hae"
    r = _snap(fake_gpsd, DEV_A, _tpv(3, altMSL=True, altHAE=2.0))     # a bool is no altitude (never 1.0 m)
    assert r["alt"] == 2.0 and r["alt_kind"] == "hae"


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_sky_counts_come_from_gpsd_when_present_and_bad_points_are_skipped(fake_gpsd):
    sats = [_sat(1), _sat(2, el=float("nan")) if False else {"PRN": 2, "el": "x", "az": 10, "ss": 5},
            {"PRN": 3, "el": 200, "az": 10, "ss": 5}, {"PRN": 4, "el": 10, "az": 370, "ss": -3},
            {"PRN": 5, "az": 90, "ss": 20, "used": False}]
    r = _snap(fake_gpsd, DEV_A, _tpv(3), _sky(sats, uSat=7, nSat=12))
    assert r["sats_used"] == 7 and r["sats_seen"] == 12
    by = {s["prn"]: s for s in r["satellites"]}
    assert by[2]["el"] is None and by[3]["el"] is None
    assert by[4]["az"] == 10.0 and by[4]["ss"] is None
    assert by[5]["el"] is None and by[5]["used"] is False


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_out_of_range_coordinates_are_not_a_position(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, _tpv(3, lat=95.0, lon=10.0))
    assert r["state"] == "3d" and r["lat"] is None       # mode says fix; the value is unusable


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.50 s serial)
def test_a_report_fragmented_across_reads_is_reassembled(fake_gpsd):
    big = _sky([_sat(i) for i in range(1, 200)])           # well above 4 KB
    assert len(big) > 4096
    chunks = [big[i:i + 1000] for i in range(0, len(big), 1000)]
    srv = fake_gpsd(json_lines=[VERSION, DEV_A, _tpv(3), *chunks])
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=1.5)
    assert r["state"] == "3d" and r["sats_seen"] == 199


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_a_truncated_oversized_report_is_dropped_without_an_exception(fake_gpsd):
    junk = b'{"class":"SKY","device":"/dev/ttyACM0","satellites":[' + b'{"PRN":1},' * 3000
    r = _snap(fake_gpsd, DEV_A, _tpv(3), junk[:12000] + b"\n", _tpv(2))
    assert r["ok"] and r["state"] == "2d" and r["satellites"] == []


@pytest.mark.slow                   # timed wait (CPU share 0.00 of 1.20 s serial)
def test_malformed_json_lines_are_skipped(fake_gpsd):
    r = _snap(fake_gpsd, DEV_A, b'{"class":"TPV",,,\n', b"garbage\n", _tpv(3))
    assert r["state"] == "3d"


def test_unsupported_protocol_major_is_unavailable(fake_gpsd):
    srv = fake_gpsd(json_lines=[b'{"class":"VERSION","proto_major":4,"proto_minor":0}\n', DEV_A])
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=1.0)
    assert r["state"] == "unavailable" and "protocol" in r["error"]


@pytest.mark.wallclock("a silent gpsd: the budget's real end is the claim")
def test_a_silent_gpsd_exhausts_the_budget_as_unavailable(fake_gpsd):
    import time
    srv = fake_gpsd(silent=True)
    t0 = time.monotonic()
    r = _gps.gpsd_snapshot("127.0.0.1", srv.port, timeout=0.6)
    assert r["state"] == "unavailable" and time.monotonic() - t0 < 2.0


# --- the NMEA window ---------------------------------------------------------------------------

def test_nmea_window_keeps_only_checksum_valid_sentences_and_is_bounded(fake_gpsd):
    good = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
    srv = fake_gpsd(sentences=[good, "$GPGGA,bad,no,checksum", "not a sentence"])
    lines = _gps.gpsd_nmea_window("127.0.0.1", srv.port, max_lines=5, timeout=1.0)
    assert lines and all(line == good for line in lines) and len(lines) <= 5


# --- the view for every source -----------------------------------------------------------------

def _svc(tmp_path, **gps):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    if gps:
        save_gps(p, **gps)
    return ControllerService(system=FakeSystem().system, paths=p)


def test_off_and_fixed_need_no_socket(tmp_path, monkeypatch):
    monkeypatch.setattr(_gps, "gpsd_snapshot", lambda *a, **k: pytest.fail("socket opened"))
    assert _svc(tmp_path, source="off").gps_monitor()["state"] == "off"
    m = _svc(tmp_path, source="fixed", fixed_lat="51.5", fixed_lon="-0.12",
             fixed_alt="45").gps_monitor()
    assert m["state"] == "fixed" and m["lat"] == 51.5 and m["alt"] == 45.0 and m["alt_kind"] == "msl"
    assert m["label"] == "fixed position (configured)"


def test_auto_probes_live_without_touching_config(tmp_path, monkeypatch):
    svc = _svc(tmp_path)                                   # default source: auto
    cfg_before = copy.deepcopy(svc.config())
    monkeypatch.setattr(_gps, "local_gpsd_listening", lambda: False)
    assert svc.gps_monitor()["state"] == "auto-off"
    monkeypatch.setattr(_gps, "local_gpsd_listening", lambda: True)
    monkeypatch.setattr(_gps, "gpsd_snapshot",
                        lambda h, p, **k: {**_EMPTY, "ok": True, "state": "3d",
                                                   "lat": 1.0, "lon": 2.0})
    m = svc.gps_monitor()
    assert m["state"] == "3d" and m["resolved_source"] == "gpsd"
    assert svc.config() == cfg_before                     # the effective config is unchanged
    assert "[gps]" not in ((tmp_path / "config" / "local.toml").read_text()
                            if (tmp_path / "config" / "local.toml").exists() else "")   # nothing persisted


_EMPTY = {"ok": False, "error": "", "state": "unavailable", "devices": [], "device": None,
          "mode": None, "lat": None, "lon": None, "alt": None, "alt_kind": None, "time": None,
          "time_age": None, "time_has_date": False, "sats_used": None, "sats_seen": None, "satellites": [],
          "nmea": [], "nmea_ok": True, "note": ""}


def test_an_early_answer_keeps_its_own_state_and_error_through_the_monitor(tmp_path, fake_gpsd):
    """A control: green on the parent, red when gpsd_snapshot's first dict lacks the key."""
    srv = fake_gpsd(json_lines=[VERSION, DEV_NONE])
    m = _svc(tmp_path, source="gpsd", host="127.0.0.1", port=srv.port).gps_monitor()
    assert m["state"] == "no-device" and m["error"] == ""
    with _refusing_port() as port:
        m = _svc(tmp_path / "u", source="gpsd", host="127.0.0.1", port=port).gps_monitor()
    assert m["state"] == "unavailable" and m["error"] and "monitor failed" not in m["error"]


def test_gpsd_source_unreachable_is_unavailable_and_never_raises(tmp_path):
    with _refusing_port() as port:
        m = _svc(tmp_path, source="gpsd", host="127.0.0.1", port=port).gps_monitor()
    assert m["state"] == "unavailable" and m["label"] == "gpsd unavailable" and not m["nmea_ok"]


# --- the state alone, for the GNSS pin (`system_box.gnss`, `state_only`) ----------------------------------

def _read(monkeypatch, fake_clock, script):
    monkeypatch.setattr(_gps.time, "monotonic", fake_clock.monotonic)
    monkeypatch.setattr(_gps, "_gpsd_lines", _scripted_read(fake_clock, script))
    _gps._SKY_MEMO.clear()
    start = fake_clock.monotonic()
    got = _gps.gpsd_snapshot("gpsd.test", 2947, state_only=True)
    return got["state"], round(fake_clock.monotonic() - start, 3)


@pytest.mark.parametrize("script, state, ended", [
    ([(0.0, DEV_A), (0.3, _tpv(3)), (1.0, _tpv(3))], "3d", 0.3),                           # ends at the first 3D fix
    ([(0.0, DEV_A), (0.3, _tpv(1)), (0.1, _tpv(3))], "3d", 0.4),                           # not at a report without one
    ([(0.0, DEV_A), (0.3, _tpv(2)), (0.1, _tpv(3))], "3d", 0.4),                           # nor at 2D
    ([(0.0, DEV_A), (0.3, _tpv(2))], "2d", 2.5),
    ([(0.0, DEV_A), (0.3, _tpv(1))], "no-fix", 2.5),
    ([(0.0, DEV_A)], "gpsd-no-data", 2.5),
    ([(0.0, DEV_AB), (0.3, _tpv(3)), (0.6, _tpv(3, device="/dev/ttyACM1"))], "ambiguous", 2.5),
])
def test_a_state_read_ends_at_a_3d_fix_and_never_waits_for_satellites(fake_clock, monkeypatch, script, state, ended):
    assert _read(monkeypatch, fake_clock, script) == (state, ended)


def test_a_state_read_leaves_no_satellite_list_for_the_monitor(fake_clock, monkeypatch):
    """It can end within gpsd's burst of growing lists: a part of one must not become the Monitor's list."""
    assert _read(monkeypatch, fake_clock, [(0.0, DEV_A), (0.2, _sky([_sat(3)])), (0.1, _tpv(3))])[0] == "3d"
    assert _gps._SKY_MEMO == {}


def test_the_pins_state_is_the_monitors_state_and_label(tmp_path, monkeypatch):
    monkeypatch.setattr(_gps, "local_gpsd_listening", lambda: False)
    assert system_box.gnss(_svc(tmp_path)) == {"state": "auto-off", "label": _gps.monitor_label("auto-off")}
    svc = _svc(tmp_path / "g", source="gpsd", host="127.0.0.1", port=2947)
    asked = []

    def snapshot(state):
        return lambda h, p, **k: (asked.append(k), {**_EMPTY, "ok": True, "state": state})[1]
    monkeypatch.setattr(_gps, "gpsd_snapshot", snapshot("no-fix"))
    assert system_box.gnss(svc) == {"state": "no-fix", "label": "no fix"} and asked == [{"state_only": True}]
    monkeypatch.setattr(_gps, "gpsd_snapshot", snapshot("gpsd-no-data"))
    assert system_box.gnss(svc) == {"state": "", "label": ""}                     # it may only be waking its receiver


def test_the_pins_state_never_opens_a_direct_receiver(tmp_path, monkeypatch):
    svc = _svc(tmp_path, source="nmea", device="/dev/ttyACM0", nmea_baud=9600)
    monkeypatch.setattr(ControllerService, "_gps_monitor_nmea", lambda self: pytest.fail("the Monitor's read ran"))
    monkeypatch.setattr(ControllerService, "_gps_direct_sample", lambda self, plan: pytest.fail("the receiver was opened"))
    monkeypatch.setattr(ControllerService, "_all_gps_feed_ids", lambda self: {"meshcom-gps"})
    monkeypatch.setattr(_gps, "feed_state_dirs", lambda paths, consumer: ["/run/a", "/run/b"])
    monkeypatch.setattr(ControllerService, "_gps_feed_monitor", lambda self, consumer, state_dir="": None)
    assert system_box.gnss(svc) == {"state": "", "label": ""}                     # no feed runs: only the Monitor can tell
    monkeypatch.setattr(ControllerService, "_gps_feed_monitor", lambda self, consumer, state_dir="":
                        {"ok": True, "state": "2d"} if state_dir == "/run/b" else None)
    assert system_box.gnss(svc) == {"state": "2d", "label": "2D fix"}


def test_gps_nmea_is_a_plain_list_and_gpsd_only(tmp_path, monkeypatch):
    assert _svc(tmp_path, source="off").gps_nmea() == []
    assert _svc(tmp_path, source="fixed", fixed_lat="1", fixed_lon="2").gps_nmea() == []
    monkeypatch.setattr(_gps, "gpsd_nmea_window", lambda h, p, **k: ["$GPGGA,x*00"])
    assert _svc(tmp_path, source="gpsd", host="127.0.0.1", port=2947).gps_nmea() == ["$GPGGA,x*00"]


# --- the ownership helper's corrected contract ------------------------------------------------

def test_ownership_matching_alias_is_owned(tmp_path, monkeypatch):
    dev = str(tmp_path / "tty")
    monkeypatch.setattr(_gps, "device_lock_key", lambda p: ("serial.dev.4:64", "") if p in (dev, "/dev/alias") else ("", "no"))
    monkeypatch.setattr(_gps, "gpsd_devices", lambda h, p, timeout=3.0: (["/dev/alias"], ""))
    assert _gps.gpsd_owns_device(dev, "127.0.0.1", 2947) == (True, "/dev/alias")


def test_ownership_unresolvable_local_path_is_indeterminate(monkeypatch):
    monkeypatch.setattr(_gps, "device_lock_key",
                        lambda p: ("serial.dev.4:64", "") if p == "/dev/mine" else ("", "gone"))
    monkeypatch.setattr(_gps, "gpsd_devices", lambda h, p, timeout=3.0: (["/dev/vanished"], ""))
    owned, detail = _gps.gpsd_owns_device("/dev/mine", "127.0.0.1", 2947)
    assert owned is None and "cannot establish" in detail


def test_ownership_network_source_and_unrelated_device_are_free(monkeypatch):
    keys = {"/dev/mine": ("serial.dev.4:64", ""), "/dev/other": ("serial.dev.4:65", "")}
    monkeypatch.setattr(_gps, "device_lock_key", lambda p: keys.get(p, ("", "no")))
    monkeypatch.setattr(_gps, "gpsd_devices",
                        lambda h, p, timeout=3.0: (["/dev/other", "tcp://feed:2000"], ""))
    assert _gps.gpsd_owns_device("/dev/mine", "127.0.0.1", 2947) == (False, "")


def test_ownership_refused_connection_is_free_timeout_is_indeterminate(monkeypatch):
    monkeypatch.setattr(_gps, "device_lock_key", lambda p: ("serial.dev.4:64", ""))
    monkeypatch.setattr(_gps, "gpsd_devices",
                        lambda h, p, timeout=3.0: ([], "ConnectionRefusedError: [Errno 111]"))
    assert _gps.gpsd_owns_device("/dev/mine", "127.0.0.1", 2947)[0] is False
    monkeypatch.setattr(_gps, "gpsd_devices", lambda h, p, timeout=3.0: ([], "TimeoutError: x"))
    assert _gps.gpsd_owns_device("/dev/mine", "127.0.0.1", 2947)[0] is None


# --- the time's age ----------------------------------------------------------------------------

def _scripted_read(clock, script):
    """`_gpsd_lines` for one read: each (seconds later, gpsd line) in turn on `clock`, then quiet to the deadline."""
    def lines(host, port, request, deadline):
        for later, line in script:
            clock.advance(later)
            yield "json", json.loads(line)
        clock.advance(max(0.0, deadline - clock.monotonic()))
    return lines


def test_the_time_carries_the_age_of_its_last_tpv_at_the_end_of_the_read(fake_clock, monkeypatch):
    monkeypatch.setattr(_gps, "time", types.SimpleNamespace(monotonic=fake_clock.monotonic))
    monkeypatch.setattr(_gps, "_SKY_MEMO", {})
    monkeypatch.setattr(_gps, "_gpsd_lines", _scripted_read(fake_clock, [
        (0.0, VERSION), (0.0, DEV_A), (0.3, _tpv(3, time="2026-09-19T12:34:56.000Z")),
        (1.0, _tpv(3, time="2026-09-19T12:34:57.000Z")), (0.0, _sky([_sat(1)]))]))
    r = _gps.gpsd_snapshot("gpsd.test", 2947, timeout=2.5)          # TPVs at 0.3 and 1.3, the read ends at 2.5
    assert r["state"] == "3d" and r["time"] == "2026-09-19T12:34:57.000Z"
    assert r["time_age"] == pytest.approx(1.2, abs=1e-9)

