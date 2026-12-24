"""The host follows the radio values the daemon reports (`GET RADIO`, daemon 1.5.0): a change made while it runs
reaches the radio object, openHop's radio block and the values the chat node shows. The host sends its own values only
to a daemon that has not taken them yet, and those in effect to one started anew."""

import asyncio
import os
import struct
from types import SimpleNamespace

import pytest
from fake_loraham_daemon import FakeLoRaHAMDaemon
from harness import host_config, make_radio, wait_for, write_identity
from meshcore_host import loraham_radio
from meshcore_host.app import HostApp
from meshcore_host.config import HostConfig
from openhop_core.companion.constants import STATS_TYPE_RADIO

NEW = {"FREQ": "869.52525", "SF": "11", "BW": "250.0", "CR": "5", "PREAMBLE": "12", "SYNC": "0x2B", "CRC": "0",
       "LDRO": "AUTO", "POWER": "9"}


def _line(**over):
    fields = {"RADIO": "READY", "MODE": "LORA", **NEW, **over}
    return "RADIO " + " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)


def _values(radio):
    return (radio.frequency, radio.spreading_factor, radio.bandwidth, radio.coding_rate, radio.preamble_length,
            radio.syncword, radio.crc, radio.ldro, radio.txpower)


OLD_VALUES = (869618000, 8, 62500, 8, 16, 0x12, True, False, 14)
NEW_VALUES = (869525250, 11, 250000, 5, 12, 0x2B, False, None, 9)


@pytest.fixture
async def daemon(tmp_path):
    d = FakeLoRaHAMDaemon(tmp_path, tx=True)
    d.live = {}                                   # filled by the host's own SET
    await d.start()
    yield d
    await d.close()


@pytest.fixture
async def radio(daemon):
    r = make_radio(daemon)
    r.begin()
    assert await wait_for(lambda: "GET RADIO" in daemon.config_commands)
    yield r
    await r.aclose()


async def _polls(daemon, count):
    """`count` more channel reads have arrived, so the replies to all but the newest are read."""
    start = daemon.config_commands.count("GET CHANNEL NOSCAN")
    assert await wait_for(lambda: daemon.config_commands.count("GET CHANNEL NOSCAN") >= start + count)


async def test_a_live_change_reaches_the_radio_object_once(daemon, radio):
    seen = []
    radio.on_radio_change = lambda: seen.append(_values(radio))
    await _polls(daemon, 3)
    assert _values(radio) == OLD_VALUES and seen == []
    daemon.live = dict(NEW)
    assert await wait_for(lambda: seen)
    await _polls(daemon, 3)
    assert seen == [NEW_VALUES] and _values(radio) == NEW_VALUES


def _sets(daemon):
    return [c for c in daemon.config_commands if not c.startswith("GET ")]


CONFIGURED = "SET MODE=LORA FREQ=869.618 SF=8 BW=62.5 CR=8 CRC=1 PREAMBLE=16 SYNC=0x12 LDRO=0 POWER=14"
IN_EFFECT = "SET MODE=LORA FREQ=869.52525 SF=11 BW=250 CR=5 CRC=0 PREAMBLE=12 SYNC=0x2B LDRO=AUTO POWER=9"
RESULTS = ["SET TXMODE=MANAGED", "SET TXRESULT=1"]


async def _reconnect(daemon, radio, meanwhile=lambda: None):
    """The connection is lost, `meanwhile` happens, and the driver has made a new one: is TX ready on it?"""
    states = []

    def link(*state):
        if not states:
            meanwhile()
        states.append(state)
    radio.on_link_state = link
    await daemon.drop_data_connection()
    assert await wait_for(lambda: len(states) > 1)
    (_gone, connected) = states[:2]
    assert connected[0]
    return connected[1]


def _new_daemon(monkeypatch, daemon, refusal=None, pid=2 ** 22 + 1, **over):
    """Another process of the same user, with the values of its own start: NEW and `over`. The kernel names the process at
    the other end of a socket; the fake runs in this one, so that answer is replaced."""
    peer = struct.pack("3i", pid, os.getuid(), os.getgid())
    monkeypatch.setattr("asyncio.trsock.TransportSocket.getsockopt", lambda _self, *_args: peer)
    daemon.live, daemon.refusal = {**NEW, **over}, refusal


async def test_polling_only_asks_and_a_reconnect_leaves_the_radio_values_alone(daemon, radio):
    assert _sets(daemon) == [CONFIGURED, *RESULTS]
    daemon.live = dict(NEW)
    assert await wait_for(lambda: _values(radio) == NEW_VALUES)
    await _polls(daemon, 10)
    assert _sets(daemon) == [CONFIGURED, *RESULTS]
    await _reconnect(daemon, radio)
    await _polls(daemon, 3)
    assert _sets(daemon) == [CONFIGURED, *RESULTS, *RESULTS]
    assert radio.tx_ready and _values(radio) == NEW_VALUES


async def test_a_new_daemon_gets_the_values_that_were_in_effect(daemon, radio, monkeypatch):
    daemon.live = dict(NEW)
    assert await wait_for(lambda: _values(radio) == NEW_VALUES)
    await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon, SF="12", POWER="17"))
    await _polls(daemon, 3)
    assert _sets(daemon) == [CONFIGURED, *RESULTS, IN_EFFECT, *RESULTS]
    assert radio.tx_ready and _values(radio) == NEW_VALUES


async def test_a_power_and_a_frequency_set_in_fsk_go_to_a_new_daemon(daemon, radio, monkeypatch):
    """The others are those of before: PREAMBLE and SYNC set in FSK are for FSK, the daemon has none of the rest there."""
    daemon.live = {**dict.fromkeys(NEW, "-"), "MODE": "FSK", "FREQ": "869.7", "POWER": "5", "PREAMBLE": "1000", "SYNC": "0x2D"}
    assert await wait_for(lambda: radio.txpower == 5)
    assert await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon))
    assert _sets(daemon) == [CONFIGURED, *RESULTS, CONFIGURED.replace("869.618", "869.7").replace("POWER=14", "POWER=5"), *RESULTS]


async def test_a_power_lowered_right_after_a_replug_stays(daemon, radio):
    """The connection is lost while the stick is out. The daemon puts its 17 back with the stick, and the 10 comes before
    the driver has read anything."""
    daemon.live = {**daemon.live, "POWER": "17"}
    assert await wait_for(lambda: radio.txpower == 17)
    assert not await _reconnect(daemon, radio, lambda: setattr(daemon, "radio", "UNPLUGGED"))
    daemon.live = {**daemon.live, "POWER": "10"}
    daemon.radio = "READY"
    assert await radio.send(b"hello") is None                              # not sent, but it connects again
    assert await wait_for(lambda: radio.tx_ready)
    await _polls(daemon, 3)
    assert _sets(daemon) == [CONFIGURED, *RESULTS, *RESULTS, *RESULTS]
    assert daemon.live["POWER"] == "10" and radio.txpower == 10


@pytest.mark.parametrize("refusal", ["ERR BUSY", "ERR RADIO_NOT_READY", ""], ids=["busy", "not ready", "no answer"])
async def test_a_new_daemon_that_refuses_the_values_gets_no_packet_but_the_values_again(daemon, radio, monkeypatch, refusal):
    """Its status says READY all the same: the radio got ready after the refusal."""
    assert not await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon, refusal))
    assert await wait_for(lambda: radio.tx_ready)
    await _polls(daemon, 3)
    assert _sets(daemon) == [CONFIGURED, *RESULTS] * 3 and _values(radio) == OLD_VALUES


async def test_a_new_daemon_whose_radio_is_not_ready_gets_the_values_when_it_is(daemon, radio, monkeypatch):
    def unplugged():
        _new_daemon(monkeypatch, daemon, MODE="FSK")
        daemon.radio = "UNPLUGGED"
    assert not await _reconnect(daemon, radio, unplugged)
    await _polls(daemon, 10)
    assert _sets(daemon) == [CONFIGURED, *RESULTS] * 2                      # not again before it is
    daemon.radio = "READY"
    assert await wait_for(lambda: radio.tx_ready)
    assert _sets(daemon) == [CONFIGURED, *RESULTS] * 3


async def test_a_power_read_before_tx_is_ready_again_goes_to_a_new_daemon_too(daemon, radio, monkeypatch):
    daemon.live = {**daemon.live, "POWER": "17"}
    assert await wait_for(lambda: radio.txpower == 17)
    assert not await _reconnect(daemon, radio, lambda: setattr(daemon, "radio", "UNPLUGGED"))
    daemon.live = {**daemon.live, "POWER": "10"}
    daemon.radio = "READY"
    assert await wait_for(lambda: radio.txpower == 10) and not radio.tx_ready
    assert await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon))
    assert _sets(daemon) == [CONFIGURED, *RESULTS, *RESULTS, CONFIGURED.replace("POWER=14", "POWER=10"), *RESULTS]


async def test_a_radio_that_leaves_the_values_to_others_is_ready_without_an_answer(daemon):
    r = make_radio(daemon, apply_config=False)
    r.begin()
    try:
        assert await wait_for(lambda: r.tx_ready)
        assert _sets(daemon) == RESULTS
    finally:
        await r.aclose()


async def test_the_power_of_a_daemon_that_refused_the_values_is_not_taken_over(daemon, radio, monkeypatch):
    """The 10 it started with is not the 10 set once it has taken the 17: that one a third daemon gets."""
    power_17, power_10 = (CONFIGURED.replace("POWER=14", f"POWER={p}") for p in (17, 10))
    daemon.live = {**daemon.live, "POWER": "17"}
    assert await wait_for(lambda: radio.txpower == 17)
    assert not await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon, "ERR BUSY", POWER="10"))
    before_the_first_reading = []
    radio.on_link_state = lambda _connected, ready: ready and (
        before_the_first_reading.append(radio.txpower), daemon.live.update(POWER="10"))
    assert await wait_for(lambda: before_the_first_reading) and before_the_first_reading == [17]
    assert await wait_for(lambda: radio.txpower == 10)
    assert await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon, pid=2 ** 22 + 2, POWER="17"))
    assert _sets(daemon) == [CONFIGURED, *RESULTS, power_17, *RESULTS, power_17, *RESULTS, power_10, *RESULTS]


async def test_a_power_lowered_while_the_daemon_gave_no_status_goes_to_a_new_daemon(daemon, radio, monkeypatch):
    daemon.respond_to_status = False
    asked = daemon.config_commands.count("GET STATUS")
    await daemon.drop_data_connection()
    assert await wait_for(lambda: daemon.config_commands.count("GET STATUS") > asked + 1)      # it connects again and again
    assert not radio.connected
    daemon.live = {**daemon.live, "POWER": "10"}
    daemon.respond_to_status = True
    assert await wait_for(lambda: radio.txpower == 10)
    assert await _reconnect(daemon, radio, lambda: _new_daemon(monkeypatch, daemon))
    assert _sets(daemon)[-3:] == [CONFIGURED.replace("POWER=14", "POWER=10"), *RESULTS]


async def test_a_daemon_that_does_not_report_its_radio_is_never_asked(daemon):
    daemon.live = None
    r = make_radio(daemon)
    r.begin()
    try:
        await _polls(daemon, 3)
        assert "GET RADIO" not in daemon.config_commands
    finally:
        await r.aclose()


@pytest.mark.parametrize("line", [
    _line(RADIO="UNPLUGGED"), _line(MODE=None), _line(POWER=None), _line(SF="?"), _line(CRC="-"), _line(LDRO="?"),
    "STATUS " + _line()], ids=["not ready", "no mode", "cut", "unreadable", "no CRC", "unreadable LDRO", "another reply"])
def test_a_reply_that_does_not_describe_a_lora_radio_changes_nothing(line):
    r = _idle_radio()
    r._maybe_follow_radio(line)
    assert _values(r) == OLD_VALUES
    r._maybe_follow_radio(_line())                # the same reply without the flaw
    assert _values(r) == NEW_VALUES


def _idle_radio(**over):
    sockets = SimpleNamespace(data_socket="/nonexistent/data.sock", config_socket="/nonexistent/config.sock")
    r = make_radio(sockets, **over)
    r._daemon_pid = 1                             # connected to a daemon that took its values
    return r


@pytest.mark.parametrize("helper", ["upstream", "own formula"])
def test_the_airtime_uses_the_ldro_in_effect(monkeypatch, helper):
    """SF12 at 125 kHz: 32.8 ms a symbol, so AUTO means on (from 16 ms); 0 means off, whatever the symbol time."""
    if helper == "own formula":
        monkeypatch.setattr(loraham_radio, "calculate_lora_airtime_ms", None)
    r, airtime = _idle_radio(), {}
    for ldro in ("0", "1", "AUTO"):
        r._maybe_follow_radio(_line(SF="12", BW="125.0", LDRO=ldro))
        airtime[ldro] = r._calculate_airtime_ms(100)
    assert airtime["0"] < airtime["1"] == airtime["AUTO"]
    r._maybe_follow_radio(_line(SF="7", BW="125.0", LDRO="AUTO"))          # 1 ms a symbol
    short = r._calculate_airtime_ms(100)
    r._maybe_follow_radio(_line(SF="7", BW="125.0", LDRO="0"))
    assert r._calculate_airtime_ms(100) == short


async def test_the_chat_node_shows_the_values_in_effect(tmp_path, daemon):
    key_file, _ = write_identity(tmp_path)
    app = HostApp(host_config(tmp_path, daemon, key_file))
    await app.start()
    try:
        assert await wait_for(lambda: "GET RADIO" in daemon.config_commands)
        daemon.live = dict(NEW)

        async def shown():
            await app.radio.refresh_noise_floor()                          # the poll, without its 5 s
            p = app.companion.prefs
            return (p.frequency_hz, p.bandwidth_hz, p.spreading_factor, p.coding_rate, p.tx_power_dbm)
        want = (869525250, 250000, 11, 5, 9)
        for _ in range(100):
            if await shown() == want:
                break
            await asyncio.sleep(0.02)
        assert await shown() == want
    finally:
        await app.stop()


async def test_the_companion_reports_the_daemons_noise_floor(tmp_path, daemon):
    # openHop's Companion reads the radio's cached noise floor for its radio stats frame (0 when absent).
    daemon.live_rssi = -111.25
    key_file, _ = write_identity(tmp_path)
    app = HostApp(host_config(tmp_path, daemon, key_file))
    await app.start()
    try:
        async def reported():
            await app.radio.refresh_noise_floor()                          # the poll, without its 5 s
            return app.companion.get_stats(STATS_TYPE_RADIO).get("noise_floor")
        for _ in range(100):
            if await reported() == -111.25:
                break
            await asyncio.sleep(0.02)
        assert await reported() == -111.25
    finally:
        await app.stop()


# ---------------------------------------------------------------------------
# The repeater roles
# ---------------------------------------------------------------------------


@pytest.fixture
def host(tmp_path):
    pytest.importorskip("repeater.main")
    import yaml
    from meshcore_host import openhop_file
    from meshcore_host import repeater as rep
    openhop_file.path_in(tmp_path).write_text(yaml.safe_dump({"repeater": {
        "node_name": "Relay", "mode": "forward", "identity_key": bytes(64), "security": {"admin_password": "p" * 15}}}))
    host = rep._Host(HostConfig(
        name="Chat 1", bind="127.0.0.1", port=5000, key="11" * 32, frequency=869618000, bandwidth=62500,
        spreading_factor=8, coding_rate=8, txpower=14, preamble=16, mode="chat+repeater", jwt_secret="j" * 64,
        repeater_state_dir=str(tmp_path), plugins_on=False, use_gps=False, cli_lock=str(tmp_path / "cli.lock"),
        data_socket="/nonexistent/data.sock", config_socket="/nonexistent/config.sock"))
    host.radio._daemon_pid = 1                    # as in _idle_radio
    return host


def _running_parts(daemon):
    """What upstream's initialize() builds around the radio block: its config manager and its airtime budgets."""
    from repeater.airtime import AirtimeBudgets
    from repeater.config_manager import ConfigManager
    budgets = AirtimeBudgets(daemon.config)
    daemon.repeater_handler = SimpleNamespace(radio_config=dict(daemon.config["radio"]), airtime_budgets=budgets,
                                              airtime_mgr=budgets.default)
    daemon.config_manager = ConfigManager(daemon.config_path, daemon.config, daemon)


NEW_BLOCK = {"frequency": 869525250, "bandwidth": 250000, "spreading_factor": 11, "coding_rate": 5,
             "preamble_length": 12, "tx_power": 9, "sync_word": 0x2B}


def test_openhops_radio_block_airtime_and_companions_follow(host):
    daemon, block = host.daemon, host.daemon.config["radio"]
    _running_parts(daemon)
    before = daemon.repeater_handler.airtime_mgr.calculate_airtime(50)
    host.radio._maybe_follow_radio(_line())
    assert block is daemon.config["radio"] and {k: block[k] for k in NEW_BLOCK} == NEW_BLOCK
    handler = daemon.repeater_handler
    assert handler.radio_config["spreading_factor"] == 11 and handler.airtime_mgr.spreading_factor == 11
    assert handler.airtime_mgr.calculate_airtime(50) != before
    shown = daemon._get_companion_radio_settings()
    assert [shown[k] for k in ("frequency", "bandwidth", "spreading_factor", "tx_power")] == [869525250, 250000, 11, 9]


def test_a_change_while_openhop_starts_is_not_lost(host, monkeypatch, caplog):
    """Its handler exists before its config manager: a change reported in between reaches it once it has started."""
    daemon = host.daemon

    async def upstream_initialize(self):
        _running_parts(self)
        manager, self.config_manager = self.config_manager, None
        host.radio._maybe_follow_radio(_line())
        assert self.repeater_handler.airtime_mgr.spreading_factor == 8
        self.config_manager = manager
    monkeypatch.setattr(type(daemon).__mro__[1], "initialize", upstream_initialize)
    monkeypatch.setattr(host, "_chat_bridge", lambda d: None)
    asyncio.run(daemon.initialize())
    assert daemon.repeater_handler.airtime_mgr.spreading_factor == 11 and "observer failed" not in caplog.text
