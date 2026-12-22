"""`rflog.last_rx`: the RSSI and SNR of the last frame a radio's running daemon received, read from its RF log. The file
keeps earlier runs and holds what a stranger sent, so the cases are: when its newest line is this run's at all, that a
payload never passes for a line, and that a file LHPC cannot or must not read gives no answer and no error."""
import pytest
import radios_fixture

from lhpc.core import instances, rflog
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.restart_required import marker_path
from lhpc.core.services import ControllerService

T = "2026-09-12T16:03:44.129Z"
RX = {"RX": "1"}                                         # STATS of a daemon that counted a frame


def _rx(rssi="-67.00", snr="13.00", ascii_="....", n=4):
    return f'{T} RX rssi={rssi} snr={snr} len={n} band=433 hex={"2e" * n} ascii="{ascii_}"\n'


def _tx(n=4):
    return f'{T} TX rssi=- snr=- len={n} outcome=ok band=433 hex={"2e" * n} ascii="{"." * n}"\n'


@pytest.fixture
def svc(tmp_path):
    radios_fixture.write(tmp_path)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _log(tmp_path, text, rid="r1"):
    f = tmp_path / "logs" / rid / "rf-daemon.log"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    return f


@pytest.mark.parametrize("text, want", [
    (_rx("-90.00", "1.00") + _rx() + _tx() * 50, {"rssi": -67, "snr": 13}),               # the newest, behind what was sent
    (_rx("-119.60", "-12.75"), {"rssi": -120, "snr": -13}),                               # whole numbers
    (_rx(snr="-327.68"), {"rssi": -67, "snr": None}),                                     # FSK: the daemon has no SNR
    (_rx("-80.00") + _rx(rssi="-327.68"), None),                                          # never the packet before it
    (_rx() + "not a line\n" + '{"rssi":-1,"snr":1}\n', {"rssi": -67, "snr": 13}),         # an unknown line is passed over
    (_tx() * 3, None), ("", None)])
def test_the_newest_received_line_is_the_answer(svc, tmp_path, text, want):
    _log(tmp_path, text)
    assert rflog.last_rx(svc, "r1", RX) == want


FORGED = "x RX rssi=-1.00 snr=1.00 len=1 band=433 hex=2e ascii=...."                      # the daemon writes a sent " as .


def test_a_payload_never_passes_for_a_received_line(svc, tmp_path):
    _log(tmp_path, _rx() + _tx().replace('ascii="....', f'ascii="{FORGED}'))
    assert rflog.last_rx(svc, "r1", RX) == {"rssi": -67, "snr": 13}
    _log(tmp_path, _rx(ascii_=FORGED))
    assert rflog.last_rx(svc, "r1", RX) == {"rssi": -67, "snr": 13}


def test_a_line_cut_by_the_look_back_is_no_line_even_when_it_starts_inside_a_payload(svc, tmp_path):
    sent = _tx(255) * 2000
    cut = f"{FORGED}\"\n"                                  # what is left of a received line's payload
    room = 256 * 1024 - len(cut)
    text = _rx(ascii_="...." + FORGED) + sent[-room:]
    assert text[-256 * 1024:].startswith(cut)            # the look-back begins exactly at the forged text
    _log(tmp_path, text)
    assert rflog.last_rx(svc, "r1", RX) is None


def test_the_look_back_reaches_over_256_of_the_longest_sent_lines(svc, tmp_path):
    _log(tmp_path, _rx() + _tx(255) * 256)
    assert rflog.last_rx(svc, "r1", RX) == {"rssi": -67, "snr": 13}
    _log(tmp_path, _rx() + _tx(255) * 2000)
    assert rflog.last_rx(svc, "r1", RX) is None           # beyond it


@pytest.mark.parametrize("stats", [{}, {"RX": "0"}, {"RX": "?"}, {"RX": ""}])
def test_a_run_that_counted_no_frame_shows_none_of_an_earlier_runs(svc, tmp_path, stats):
    _log(tmp_path, _rx())
    assert rflog.last_rx(svc, "r1", stats) is None
    assert rflog.last_rx(svc, "r1", RX) is not None


def test_a_daemon_that_does_not_log_shows_none_of_an_earlier_runs(svc, tmp_path, monkeypatch):
    # its switch is read at its start: off, and on again without a restart, both leave the file as an earlier run left it
    _log(tmp_path, _rx())
    assert rflog.last_rx(svc, "r1", RX) == {"rssi": -67, "snr": 13}
    assert svc.set_rflog("daemon", "off").ok
    assert rflog.last_rx(svc, "r1", RX) is None
    monkeypatch.setattr(instances, "instance_runs", lambda s, c, i, b="": getattr(i, "rid", "") == "r1")
    assert svc.set_rflog("daemon", "on").ok
    assert svc.restart_required("daemon@r1")["params"] == ["rf_log"]
    assert rflog.last_rx(svc, "r1", RX) is None


def test_a_restart_marker_that_does_not_read_is_no_answer(svc, tmp_path):
    # it cannot say whether the switch changed since the daemon's start
    _log(tmp_path, _rx())
    assert rflog.last_rx(svc, "r1", RX) == {"rssi": -67, "snr": 13}
    f = marker_path(svc._paths, "daemon@r1")
    f.parent.mkdir(parents=True)
    f.write_text("{broken")
    assert rflog.last_rx(svc, "r1", RX) is None


def test_a_log_that_is_missing_rolled_over_or_a_link_is_no_answer(svc, tmp_path):
    assert rflog.last_rx(svc, "r1", RX) is None           # no logs/r1
    f = _log(tmp_path, _rx())
    assert rflog.last_rx(svc, "r1", RX) == {"rssi": -67, "snr": 13}
    f.rename(f.with_name("rf-daemon.log.1"))
    f.write_text("")
    assert rflog.last_rx(svc, "r1", RX) is None           # just rolled over
    f.unlink()
    assert rflog.last_rx(svc, "r1", RX) is None
    real = _log(tmp_path, _rx(), rid="elsewhere")
    f.symlink_to(real)
    assert rflog.last_rx(svc, "r1", RX) is None           # a linked file
    f.unlink()
    f.with_name("rf-daemon.log.1").unlink()
    f.parent.rmdir()
    f.parent.symlink_to(real.parent, target_is_directory=True)
    assert rflog.last_rx(svc, "r1", RX) is None           # a linked logs/r1


def test_a_settings_file_that_does_not_read_is_no_answer(svc, tmp_path):
    _log(tmp_path, _rx())
    assert rflog.last_rx(svc, "r1", RX) is not None
    f = tmp_path / "config" / "stacks" / "daemon@r1.toml"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("= broken\n")
    assert rflog.last_rx(svc, "r1", RX) is None
