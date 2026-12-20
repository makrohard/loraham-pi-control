"""The host follows the radio values the daemon reports (`GET RADIO`, daemon 1.5.0): a change made while it runs
reaches the radio object, openHop's radio block and the values the chat node shows; the host itself sets nothing."""

import asyncio
from types import SimpleNamespace

import pytest
from fake_loraham_daemon import FakeLoRaHAMDaemon
from harness import host_config, make_radio, wait_for, write_identity
from meshcore_host import loraham_radio
from meshcore_host.app import HostApp
from meshcore_host.config import HostConfig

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


async def test_polling_only_asks_and_a_reconnect_sends_the_configured_values(daemon, radio):
    sets = [c for c in daemon.config_commands if c.startswith("SET")]
    assert len(sets) == 3 and "FREQ=869.618 SF=8 " in sets[0]
    daemon.live = dict(NEW)
    assert await wait_for(lambda: _values(radio) == NEW_VALUES)
    await _polls(daemon, 10)
    assert [c for c in daemon.config_commands if not c.startswith("GET ")] == sets
    await daemon.drop_data_connection()
    assert await wait_for(lambda: _values(radio) == OLD_VALUES)
    assert [c for c in daemon.config_commands if not c.startswith("GET ")] == sets * 2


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
    _line(RADIO="UNPLUGGED"), _line(MODE="FSK"), _line(POWER=None), _line(SF="?"), _line(CRC="-"), _line(LDRO="?"),
    "STATUS " + _line()], ids=["not ready", "FSK", "cut", "unreadable", "no CRC", "unreadable LDRO", "another reply"])
def test_a_reply_that_does_not_describe_a_lora_radio_changes_nothing(line):
    r = _idle_radio()
    r._maybe_follow_radio(line)
    assert _values(r) == OLD_VALUES
    r._maybe_follow_radio(_line())                # the same reply without the flaw
    assert _values(r) == NEW_VALUES


def _idle_radio(**over):
    sockets = SimpleNamespace(data_socket="/nonexistent/data.sock", config_socket="/nonexistent/config.sock")
    return make_radio(sockets, **over)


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
    return rep._Host(HostConfig(
        name="Chat 1", bind="127.0.0.1", port=5000, key="11" * 32, frequency=869618000, bandwidth=62500,
        spreading_factor=8, coding_rate=8, txpower=14, preamble=16, mode="chat+repeater", jwt_secret="j" * 64,
        repeater_state_dir=str(tmp_path), plugins_on=False, use_gps=False, cli_lock=str(tmp_path / "cli.lock"),
        data_socket="/nonexistent/data.sock", config_socket="/nonexistent/config.sock"))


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
