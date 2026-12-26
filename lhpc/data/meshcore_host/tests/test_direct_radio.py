"""Backend `spi`: upstream's own SX1262 driver, started on a recording SPI bus and recording pins instead of a chip.
What the chip is told, what openHop may still ask of the radio, the RF log, and every way a start or a run ends."""
from __future__ import annotations

import asyncio
import signal
import socket
import sys
import tomllib
from pathlib import Path

import pytest
from meshcore_host import config as config_mod
from meshcore_host import direct_radio
from meshcore_host.__main__ import main
from meshcore_host.app import HostApp
from meshcore_host.config import ConfigError, load_config
from meshcore_host.loraham_radio import LoRaHAMRadio
from meshcore_host.radio import RadioStartError, make_radio
from openhop_core.hardware import sx1262_wrapper
from openhop_core.hardware.transports import ch341_spi_transport

SEED = "11" * 32
SYNC_WRITE = bytes.fromhex("0d07401424")                  # WriteRegister 0x0740: 0x12 in the chip's two-byte form
SYNC_READ = bytes.fromhex("1d0740")                       # ReadRegister of the same
SET_RX, SET_FREQUENCY, SET_TX_PARAMS, SET_MODULATION, SET_SLEEP = 0x82, 0x86, 0x8E, 0x8B, 0x84
# DIO3 powers the clock at 1.8 V (SetDIO3AsTcxoCtrl, its first value), DIO2 switches the antenna (SetDIO2AsRfSwitchCtrl)
CLOCK, SWITCH = bytes.fromhex("9702"), bytes.fromhex("9d01")
NO_STICK = "999:999"                                      # an address no computer has


class _Spi:
    """A bus with a chip that keeps its registers; with `no_chip` (0x00 or 0xFF) an empty one: every byte read is that."""
    def __init__(self, no_chip=None):
        self.sent, self.registers, self.no_chip = [], {}, no_chip

    def open(self, *a):
        return True

    def close(self):
        pass

    def transfer(self, data):
        self.sent.append(bytes(data))
        if self.no_chip is not None:
            return [self.no_chip] * len(data)
        register = tuple(data[1:3])
        if data[0] == 0x0D:                               # WriteRegister
            self.registers[register] = list(data[3:])
        if data[0] == 0x1D and register in self.registers:          # ReadRegister: the value after one status byte
            return [0x22] * 4 + self.registers[register][:len(data) - 4]
        return [0x22] * len(data)                         # "standby": what the start waits for

    xfer2 = transfer

    def count(self, *opcodes):
        return sum(1 for t in self.sent if t[0] in opcodes)


class _Pin:
    """One pin: a write is kept, a read says low (BUSY: the chip is ready)."""
    value = False

    def write(self, value):
        self.value = bool(value)

    def read(self):
        return False


class _Pins:
    """A GPIO manager on which every pin can be had. `irq` is what an interrupt request answers, or raises."""
    def __init__(self, irq):
        self._pins, self.irq = {}, irq

    def setup_interrupt_pin(self, pin, **kw):
        if isinstance(self.irq, BaseException):
            raise self.irq
        return self.irq

    def setup_output_pin(self, pin, initial_value=False):
        self._pins[pin] = _Pin()
        self._pins[pin].write(initial_value)
        return True

    def setup_input_pin(self, pin, **kw):
        self._pins[pin] = _Pin()
        return True

    def set_pin_high(self, pin):
        self._pins[pin].write(True)

    def set_pin_low(self, pin):
        self._pins[pin].write(False)

    def cleanup_pin(self, pin):
        self._pins.pop(pin, None)

    def cleanup_all(self):
        self._pins.clear()

    def levels(self):
        return {n: p.value for n, p in self._pins.items()}


class _Stick(_Spi):
    def __init__(self, irq="irq", no_chip=None):
        super().__init__(no_chip)
        self.gpio_manager = _Pins(irq)


def _toml(tmp_path, *lines, role="chat", board="pinedio-usb-1262", device=NO_STICK, port=5999):
    p = tmp_path / "host.toml"
    rep = "" if role == "chat" else (
        f'[repeater]\nrole = "{role}"\njwt_secret = "{"j" * 64}"\nstate_dir = "{tmp_path}/openhop"\nplugins = "off"\n'
        f'use_gps = "off"\nrestart_cmd = "lhpc restart"\ncli_lock = "{tmp_path}/cli.lock"\n')
    p.write_text(f'[companion]\nname = "Chat 1"\nport = {port}\n[identity]\nkey = "{SEED}"\n[radio]\n'
                 f'backend = "spi"\nboard = "{board}"\nusb_device = "{device}"\npreset = "eu_uk_narrow"\n'
                 + "".join(f"{line}\n" for line in lines) + rep)
    return p


def _openhop_file(tmp_path):
    yaml = pytest.importorskip("yaml")
    pytest.importorskip("repeater.main")
    from meshcore_host import openhop_file
    (tmp_path / "openhop").mkdir()
    path = openhop_file.path_in(tmp_path / "openhop")
    path.write_text(yaml.safe_dump({"repeater": {"node_name": "Relay 1", "identity_key": bytes(range(64)), "mode": "forward",
                                                 "security": {"admin_password": "p" * 15}}}))
    return path


@pytest.fixture
def stick(monkeypatch):
    """The stick `make` opens; `.opened` is what it was opened with."""
    s = _Stick()

    def opened(**kw):
        s.opened = kw
        return s
    monkeypatch.setattr(ch341_spi_transport, "CH341SPITransport", opened)
    return s


@pytest.fixture
def plugged_in(monkeypatch, tmp_path):
    """The stick's device node exists until the test removes it."""
    node = tmp_path / "node"
    node.touch()
    monkeypatch.setattr(direct_radio, "Path", lambda _p: node)
    return node


# -- the values LHPC hands over -------------------------------------------------------------------------------

@pytest.mark.parametrize("line, power", [("", 22), ("spi_txpower = -8", -8), ("spi_txpower = 14", 14)])
def test_the_config_names_board_stick_and_power(tmp_path, line, power):
    cfg = load_config(_toml(tmp_path, "txpower = 10", line, device="1:14"))
    assert (cfg.backend, cfg.board, cfg.usb_device, cfg.txpower) == ("spi", "pinedio-usb-1262", (1, 14), power)


def test_a_config_without_a_backend_is_the_daemons(tmp_path):
    p = _toml(tmp_path)
    p.write_text("\n".join(ln for ln in p.read_text().splitlines() if not ln.startswith(("backend", "board", "usb"))))
    cfg = load_config(p)
    assert (cfg.backend, cfg.txpower) == ("daemon", 14)


@pytest.mark.parametrize("old, new, name", [
    ('backend = "spi"', 'backend = "usb"', "backend"),
    ('board = "pinedio-usb-1262"', 'board = "rfm98"', "board"),
    (NO_STICK, "", "usb_device"), (NO_STICK, "1:14:2", "usb_device"), (NO_STICK, "1-1.3", "usb_device"),
    ('preset = "eu_uk_narrow"', 'preset = "eu_uk_narrow"\nspi_txpower = 23', "spi_txpower"),
    ('preset = "eu_uk_narrow"', 'preset = "eu_uk_narrow"\nspi_txpower = -9', "spi_txpower"),   # upstream's driver fails on it
])
def test_a_value_the_radio_cannot_have_is_refused_by_name(tmp_path, old, new, name):
    p = _toml(tmp_path)
    p.write_text(p.read_text().replace(old, new))
    with pytest.raises(ConfigError, match=rf"\[radio\] {name} "):
        load_config(p)


def test_the_boards_are_those_of_the_radio_models():
    """Every SX1262 board LHPC knows, with its pins. `txen` 6 of the Waveshare HAT is high in receive: upstream's rxen."""
    models = tomllib.loads((Path(direct_radio.__file__).parents[2] / "radio_models.toml").read_text())["model"]
    want = {v["preset"]: v["pins"] for m in models if m["chip"] == "sx1262" for v in m["variant"]}
    got = {}
    for preset, b in direct_radio.BOARDS.items():
        pins = {"cs": b["cs_pin"], "irq": b["irq_pin"], "gpio": b["busy_pin"], "rst": b["reset_pin"],
                "txen" if preset == direct_radio.HAT else "rxen": b["rxen_pin"]}
        got[preset] = {k: v for k, v in pins.items() if v != -1}
        assert b["txen_pin"] == -1
    assert got == want
    assert tuple(direct_radio.BOARDS) == config_mod.BOARDS and config_mod.BOARDS[0] == direct_radio.HAT


def test_the_daemons_radio_gets_every_value_of_the_config(tmp_path):
    cfg = config_mod.HostConfig(data_socket="/x/d.sock", config_socket="/x/c.sock", frequency=869525000, bandwidth=250000,
                                spreading_factor=11, coding_rate=6, txpower=13, txmaxpower=19, preamble=17, syncword=0x2B,
                                ldro=None, crc=False, enable_tx=False, rf_log=True, rf_log_path=str(tmp_path / "rf.log"))
    r = make_radio(cfg)
    assert type(r) is LoRaHAMRadio and (tmp_path / "rf.log").exists()
    assert (r.data_socket, r.config_socket, r.frequency, r.bandwidth, r.spreading_factor, r.coding_rate, r.txpower,
            r.txmaxpower, r.preamble_length, r.syncword, r.ldro, r.crc, r.enable_tx) == (
        "/x/d.sock", "/x/c.sock", 869525000, 250000, 11, 6, 13, 19, 17, 0x2B, None, False, False)


# -- what the chip is told ------------------------------------------------------------------------------------

@pytest.mark.parametrize("power", [22, 14, -8])
@pytest.mark.parametrize("board", list(direct_radio.BOARDS))
async def test_the_chip_gets_upstreams_start_and_the_sync_word(tmp_path, board, power):
    cfg = load_config(_toml(tmp_path, f"spi_txpower = {power}", board=board))
    ours, plain = _Stick(), _Stick()
    radio = direct_radio.DirectRadio(cfg)
    radio._spi_transport, radio._gpio_manager = ours, ours.gpio_manager
    assert radio.begin() is True
    started, levels = list(ours.sent), ours.gpio_manager.levels()
    await radio.aclose()
    sx1262_wrapper.SX1262Radio(
        frequency=869618000, bandwidth=62500, spreading_factor=8, coding_rate=8, preamble_length=16, tx_power=power,
        spi_transport=plain, gpio_manager=plain.gpio_manager, **direct_radio.BOARDS[board]).begin()
    clock = [] if board == "pinedio-usb-1262" else [CLOCK]            # the PineDio's clock is not on DIO3
    assert [t[:2] for t in started if t[0] in (0x97, 0x9D)] == [*clock, SWITCH]
    assert started.count(SYNC_WRITE) == 1
    assert started.index(SYNC_WRITE) < next(i for i, t in enumerate(started) if t[0] == SET_RX)
    assert [t for t in started if t != SYNC_WRITE and t[:3] != SYNC_READ] == plain.sent
    assert levels == plain.gpio_manager.levels()


async def test_the_stick_lhpc_names_is_opened_and_no_other(tmp_path, stick):
    radio = make_radio(load_config(_toml(tmp_path, device="3:21")))
    assert stick.opened == {"bus": 3, "address": 21, "set_as_global_gpio": False}
    assert (radio._spi_transport, radio._gpio_manager) == (stick, stick.gpio_manager)
    assert str(radio._stick_node) == "/dev/bus/usb/003/021"


# -- what openHop may ask of the radio -------------------------------------------------------------------------

async def test_the_chat_app_changes_nothing_on_the_chip(tmp_path, stick, plugged_in):
    from meshcore_host.app import HostApp
    app = HostApp(load_config(_toml(tmp_path)))
    app.radio.begin()
    before = stick.count(SET_FREQUENCY, SET_TX_PARAMS, SET_MODULATION)
    # the answers with which upstream's server acknowledges such a command without applying it
    assert not app.companion.supports_radio_params_mutation() and not app.companion.supports_tx_power_mutation()
    assert not app.companion.set_radio_params(868000000, 125000, 7, 5) and not app.companion.set_tx_power(10)
    assert stick.count(SET_FREQUENCY, SET_TX_PARAMS, SET_MODULATION) == before
    assert (app.radio.frequency, app.radio.txpower, app.radio.tx_power, app.radio.syncword) == (869618000, 22, 22, 0x12)
    await app.radio.aclose()


@pytest.mark.parametrize("name", ["configure_radio", "configure_radio_async", "set_frequency", "set_tx_power",
                                  "set_spreading_factor", "set_bandwidth"])
def test_no_call_that_retunes_is_offered(tmp_path, stick, name):
    assert hasattr(sx1262_wrapper.SX1262Radio, name)                     # upstream still has it under this name
    assert not hasattr(make_radio(load_config(_toml(tmp_path))), name)


@pytest.mark.parametrize("role", ["repeater", "chat+repeater"])
async def test_the_repeater_shows_a_running_radio_it_can_neither_tune_nor_lend(tmp_path, stick, plugged_in, role):
    path = _openhop_file(tmp_path)
    import yaml
    from meshcore_host import repeater as rep
    from repeater import radio_handover
    toml = _toml(tmp_path, role=role)
    if role == "repeater":
        toml.write_text(toml.read_text().replace(f'key = "{SEED}"\n', ""))
    host = rep._Host(load_config(toml))
    assert host.daemon.radio_status == "degraded"
    host.radio.begin()
    assert host.daemon.radio_status == "ok"
    before = stick.count(SET_FREQUENCY, SET_TX_PARAMS, SET_MODULATION)
    host._follow_radio(host.daemon)
    assert stick.count(SET_FREQUENCY, SET_TX_PARAMS, SET_MODULATION) == before
    written = yaml.safe_load(path.read_text())
    assert (written["radio_type"], written["radio"]["tx_power"]) == ("external", 22)
    assert "sx1262" not in written and "ch341" not in written
    ok, why = radio_handover.leasable(host.daemon.config)
    assert not ok, why
    await host.radio.aclose()


# -- the RF log -----------------------------------------------------------------------------------------------

async def test_the_rf_log_has_what_was_heard_and_sent(tmp_path, stick, monkeypatch):
    log, heard, answer = tmp_path / "rf.log", [], {}

    async def upstream_send(self, data):
        if isinstance(answer["is"], BaseException):
            raise answer["is"]
        return answer["is"]
    monkeypatch.setattr(sx1262_wrapper.SX1262Radio, "send", upstream_send)
    radio = make_radio(load_config(_toml(tmp_path, 'rf_log = "on"', f'rf_log_path = "{log}"')))
    radio.last_rssi, radio.last_snr = -71, 5.5
    radio.set_rx_callback(heard.append)
    radio.rx_callback(b"\x01\x02")                                    # as upstream's receive task calls it
    radio.set_rx_callback(None)
    radio.rx_callback(b"\x03")
    answer["is"] = {"airtime_ms": 50}
    assert await radio.send(b"\x0a") == {"airtime_ms": 50}
    for failure in (RuntimeError("TX completion timeout"), asyncio.CancelledError()):
        answer["is"] = failure
        with pytest.raises(type(failure)):
            await radio.send(b"\x0b")
    assert heard == [b"\x01\x02"]
    assert [ln.split(" ", 1)[1].split(" ascii=")[0] for ln in log.read_text().splitlines()] == [
        "RX rssi=-71.00 snr=5.50 len=2 hex=0102", "RX rssi=-71.00 snr=5.50 len=1 hex=03",
        "TX rssi=- snr=- len=1 outcome=ok hex=0a",
        "TX rssi=- snr=- len=1 outcome=unconfirmed hex=0b", "TX rssi=- snr=- len=1 outcome=unconfirmed hex=0b"]


async def test_enable_tx_off_sends_nothing(tmp_path, stick, monkeypatch):
    log = tmp_path / "rf.log"

    async def upstream_send(self, data):
        pytest.fail("sent while RX-only")
    monkeypatch.setattr(sx1262_wrapper.SX1262Radio, "send", upstream_send)
    radio = make_radio(load_config(_toml(tmp_path, "enable_tx = false", 'rf_log = "on"', f'rf_log_path = "{log}"')))
    assert await radio.send(b"\x0a") is None and log.read_text() == ""


# -- how a start or a run ends --------------------------------------------------------------------------------

@pytest.mark.parametrize("irq, why", [
    (None, "IRQ pin 10"),                                             # upstream raises RuntimeError
    (SystemExit(1), "GPIO pin"),                                      # upstream's answer to a pin in use
])
@pytest.mark.parametrize("role", ["chat", "chat+repeater"])
def test_a_radio_that_does_not_start_ends_the_program_with_one_line(tmp_path, stick, caplog, role, irq, why):
    if role != "chat":
        _openhop_file(tmp_path)
    stick.gpio_manager.irq = irq
    assert main([str(_toml(tmp_path, role=role))]) == 1
    last = [r for r in caplog.records if r.name.startswith("meshcore-host") and r.levelname == "ERROR"]
    assert len(last) == 1 and why in last[0].getMessage() and last[0].exc_info is None


async def test_an_error_without_a_text_is_a_failed_start(tmp_path, stick, plugged_in, monkeypatch):
    def begin(self):
        raise TimeoutError
    monkeypatch.setattr(sx1262_wrapper.SX1262Radio, "begin", begin)
    radio, states = make_radio(load_config(_toml(tmp_path))), []
    radio.on_link_state = lambda *a: states.append(a)
    with pytest.raises(RadioStartError, match="TimeoutError"):
        radio.begin()
    assert states == []                                               # never reported as running


@pytest.mark.parametrize("no_chip", [0x00, 0xFF])
@pytest.mark.parametrize("board", list(direct_radio.BOARDS))
async def test_a_bus_without_a_chip_is_a_failed_start(tmp_path, board, no_chip):
    # its BUSY pin reads low, as that of a chip that is ready: upstream's own check passes
    empty = _Stick(no_chip=no_chip)
    radio = direct_radio.DirectRadio(load_config(_toml(tmp_path, board=board)))
    radio._spi_transport, radio._gpio_manager = empty, empty.gpio_manager
    states = []
    radio.on_link_state = lambda *a: states.append(a)
    with pytest.raises(RadioStartError, match="does not answer"):
        radio.begin()
    assert empty.count(SET_SLEEP) == 1 and states == []               # cleaned up, never reported as running


@pytest.mark.parametrize("role", ["chat", "chat+repeater"])
def test_a_stick_that_does_not_open_ends_the_program_with_one_line(tmp_path, monkeypatch, caplog, role):
    if role != "chat":
        _openhop_file(tmp_path)

    def refused(**kw):
        raise RuntimeError("Access denied")
    monkeypatch.setattr(ch341_spi_transport, "CH341SPITransport", refused)
    assert main([str(_toml(tmp_path, role=role))]) == 1
    last = [r for r in caplog.records if r.name.startswith("meshcore-host") and r.levelname == "ERROR"]
    assert len(last) == 1 and "Access denied" in last[0].getMessage() and last[0].exc_info is None


@pytest.mark.parametrize("board, package", [("pinedio-usb-1262", "usb"), ("waveshare-sx1262", "periphery"),
                                            ("waveshare-sx1262", "spidev")])
@pytest.mark.parametrize("role", ["chat", "chat+repeater"])
def test_a_build_without_the_radio_packages_says_rebuild(tmp_path, monkeypatch, caplog, role, board, package):
    if role != "chat":
        _openhop_file(tmp_path)
    for name in ("periphery", "spidev", "usb", "usb.core"):
        monkeypatch.setitem(sys.modules, name, type(sys)(name))
    monkeypatch.setitem(sys.modules, package, None)
    assert main([str(_toml(tmp_path, role=role, board=board))]) == 2
    assert all(t in caplog.text for t in ("python3-spidev", "lhpc build meshcore", "backend = daemon"))


async def test_a_stick_pulled_out_stops_the_program(tmp_path, stick, plugged_in, monkeypatch):
    monkeypatch.setattr(direct_radio, "STICK_CHECK_S", 0.01)
    radio, term = make_radio(load_config(_toml(tmp_path))), asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, term.set)
    try:
        radio.begin()
        await asyncio.sleep(0)
        assert not radio.lost
        plugged_in.unlink()
        await asyncio.wait_for(term.wait(), 20)
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
    assert radio.lost
    await radio.aclose()


def test_a_lost_stick_is_a_failed_run(tmp_path, stick, monkeypatch, caplog):
    """The chat role end to end: it starts, its stick is not there (NO_STICK), it stops in order and reports a failure."""
    caplog.set_level("INFO")
    with socket.create_server(("127.0.0.1", 0)) as s:                 # the only test here that opens its port
        port = s.getsockname()[1]
    run = HostApp.run_until_signal                                    # without the watch it would run for ever
    monkeypatch.setattr(HostApp, "run_until_signal", lambda self: asyncio.wait_for(run(self), 20))
    assert main([str(_toml(tmp_path, port=port))]) == 1
    text = caplog.text
    assert text.index("USB stick is gone") < text.index("MeshCore host stopped")
    assert "Fatal" not in text                                        # the time limit ended it: also exit code 1


@pytest.mark.parametrize("lost", [True, False])
def test_the_repeaters_exit_code_knows_a_lost_stick(tmp_path, stick, monkeypatch, lost):
    _openhop_file(tmp_path)
    from meshcore_host import repeater as rep

    async def run(self):
        self.radio.lost = lost
    monkeypatch.setattr(rep._Host, "run", run)
    assert main([str(_toml(tmp_path, role="chat+repeater"))]) == int(lost)


async def test_the_radio_is_released_once(tmp_path, stick, plugged_in, monkeypatch):
    """Upstream's repeater calls cleanup() before this host's aclose()."""
    from openhop_core.hardware.ch341.ch341_async import CH341Async
    closed = []
    monkeypatch.setattr(CH341Async, "reset_instance", classmethod(lambda cls: closed.append(1)))
    radio = make_radio(load_config(_toml(tmp_path)))
    radio.begin()
    radio.cleanup()
    await radio.aclose()
    assert stick.count(SET_SLEEP) == 1 and closed == [1]
    await asyncio.sleep(0)
    assert radio._stick_watch.cancelled()                             # a stick pulled out now ends nothing
