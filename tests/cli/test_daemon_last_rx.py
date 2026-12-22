"""`lhpc daemon <rid>` shows the last received packet and the receive counts as Home's RX-TX Monitor does. Which line of
the RF log is the answer is `rflog.last_rx`'s, tested in tests/core/test_rflog_last_rx.py."""
import pytest
import radios_fixture

from lhpc.adapters.cli import main as cli
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


class _Conf:
    """The CONF sockets of r1's and r2's daemon; `stats` is what follows `STATS UPTIME=9 `, None = nothing answers."""

    def __init__(self, stats):
        self.stats = stats

    def request(self, path, payload, timeout, maxb):
        rid = path.rsplit("-", 1)[-1].removesuffix(".sock")
        if self.stats is None:
            return b""
        if payload == b"GET STATUS\n":
            return f"STATUS RADIO=READY ID={rid} BOUND=- TX=0 TXMODE=MANAGED CADRSSI=-90 CADWAIT=1500 CADIDLE=250\n".encode()
        if payload == b"GET STATS\n":
            return f"STATS UPTIME=9 {self.stats}\n".encode()
        return b"CHANNEL RADIO=READY CADSTATE=FREE PACKETRSSI=-111 LIVERSSI=-103\n"      # -111: the noise, no packet

    def send(self, *a): ...


@pytest.fixture
def daemon(tmp_path, monkeypatch, capsys):
    """daemon(rid, stats) -> the command's (exit status, output lines)."""
    radios_fixture.write(tmp_path)
    conf, system = _Conf(""), FakeSystem().system
    system.unix = conf
    monkeypatch.setattr(cli, "ControllerService",
                        lambda *a, **k: ControllerService(system=system, paths=Paths(runtime_root=tmp_path)))

    def run(rid="r1", stats="RX=3 RXDROPS=2 TXOK=5 TXERR=1"):
        conf.stats = stats
        capsys.readouterr()
        rc = cli.main(["daemon", rid])
        return rc, capsys.readouterr().out.splitlines()
    return run


def _log(root, rid="r1", rssi="-67.00", snr="13.00"):
    f = root / "logs" / rid / "rf-daemon.log"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f'2026-09-12T16:03:44.129Z RX rssi={rssi} snr={snr} len=1 band=433 hex=2e ascii="."\n')


def _line(out, head):
    (line,) = [ln for ln in out if ln.startswith(head)]
    return line


@pytest.mark.parametrize("snr, shown", [("13.00", "-67 dBm SNR 13"), ("0.00", "-67 dBm SNR 0"),
                                        ("-327.68", "-67 dBm")])                       # no SNR: FSK
def test_the_last_packet_stands_beside_the_live_rssi(daemon, tmp_path, snr, shown):
    _log(tmp_path, snr=snr)
    rc, out = daemon()
    assert rc == 0
    assert _line(out, "RSSI:") == f"RSSI:  live -103 dBm   Last RX {shown}   CAD threshold -90 dBm"
    assert "-111" not in "\n".join(out)


def test_no_known_packet_is_a_dash(daemon, tmp_path, monkeypatch):
    _log(tmp_path)
    assert "Last RX -67 dBm SNR 13 " in _line(daemon()[1], "RSSI:")
    assert "Last RX -   CAD" in _line(daemon(stats="RX=0 RXDROPS=0")[1], "RSSI:")      # none since the daemon's start
    assert cli.main(["rflog", "--all", "off"]) == 0
    assert "Last RX -   CAD" in _line(daemon()[1], "RSSI:")                            # the RF log is off


def test_each_radio_shows_its_own_packet(daemon, tmp_path):
    _log(tmp_path, "r1")
    _log(tmp_path, "r2", rssi="-90.00")
    assert "Last RX -67 dBm" in _line(daemon("r1")[1], "RSSI:")
    assert "Last RX -90 dBm" in _line(daemon("r2")[1], "RSSI:")


def test_the_stats_line_counts_received_packets_and_receive_errors(daemon):
    assert _line(daemon()[1], "Stats:") == "Stats: RX ok / err 3 / 2  TXOK 5  TXERR 1  uptime 9s"
    assert "RX ok / err 3 / ?  TXOK" in _line(daemon(stats="RX=3 TXOK=5 TXERR=1")[1], "Stats:")     # no such field


def test_a_daemon_that_does_not_answer_shows_no_values(daemon, tmp_path):
    _log(tmp_path)                                              # an earlier run's packet
    assert daemon()[0] == 0
    rc, out = daemon(stats=None)
    assert rc == 1 and out[0].startswith("ERR   daemon ") and "not reachable" in out[0]
    assert out[1:] == ["", "Next:", "  lhpc stack start daemon@r1"]
