"""The radio with `backend = "spi"`: openHop's own SX1262 driver on a HAT or a CH341 USB stick, without the LoRaHAM daemon.

`DirectRadio` is upstream's `SX1262Radio` plus what this host needs: LHPC's RF log and RX-only switch, a start that
fails with one plain line, the network's sync word, and none of the calls that would retune the chip (LHPC owns the
radio values, as on the daemon). Upstream's defaults hold for the rest: CRC on, LDRO by its own rule, its own
listen-before-talk.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from openhop_core.hardware.sx1262_wrapper import SX1262Radio

from .config import HostConfig
from .radio import RadioStartError
from .rflog import RfLog

logger = logging.getLogger("meshcore-host.radio")

# Preset name (radio_models.toml) -> the board as upstream's constructor takes it. Pin numbers are GPIOs on the HAT and
# CH341 pins on the sticks. The Waveshare HAT's GPIO 6 is high in receive and low in send, which upstream names `rxen`.
HAT = "waveshare-sx1262"
BOARDS = {
    HAT: {"cs_pin": 21, "reset_pin": 18, "busy_pin": 20, "irq_pin": 16, "txen_pin": -1, "rxen_pin": 6,
          "use_dio2_rf": True, "use_dio3_tcxo": True, "dio3_tcxo_voltage": 1.8},
    "meshstick-1262": {"cs_pin": 0, "reset_pin": 2, "busy_pin": 4, "irq_pin": 6, "txen_pin": -1, "rxen_pin": 1,
                       "use_dio2_rf": True, "use_dio3_tcxo": True, "dio3_tcxo_voltage": 1.8},
    "pinedio-usb-1262": {"cs_pin": 0, "reset_pin": -1, "busy_pin": 11, "irq_pin": 10, "txen_pin": -1, "rxen_pin": -1,
                         "use_dio2_rf": True, "use_dio3_tcxo": False},
}
REG_SYNC_WORD = 0x0740
STICK_CHECK_S = 5.0


def make(cfg: HostConfig) -> DirectRadio:
    """The radio of `cfg`, not started; a stick is opened here. ImportError names a missing hardware package: without
    these upstream would run on stand-in pins."""
    if cfg.board == HAT:
        import periphery  # noqa: F401
        import spidev  # noqa: F401
        return DirectRadio(cfg)
    import usb.core  # noqa: F401
    from openhop_core.hardware.transports.ch341_spi_transport import CH341SPITransport
    bus, address = cfg.usb_device
    try:
        stick = CH341SPITransport(bus=bus, address=address, set_as_global_gpio=False)
    except RuntimeError as exc:
        raise RadioStartError(f"the USB stick does not open: {exc}") from exc
    return DirectRadio(cfg, stick)


class _NotOffered:
    """Upstream asks a radio by attribute whether it can be retuned; this one answers no, as LoRaHAMRadio does."""

    def __get__(self, obj, owner=None):
        raise AttributeError("LHPC sets this radio's values; they change with a restart")


class DirectRadio(SX1262Radio):
    configure_radio = configure_radio_async = _NotOffered()
    set_frequency = set_tx_power = set_spreading_factor = set_bandwidth = _NotOffered()

    def __init__(self, cfg: HostConfig, stick=None) -> None:
        super().__init__(
            frequency=cfg.frequency, bandwidth=cfg.bandwidth, spreading_factor=cfg.spreading_factor,
            coding_rate=cfg.coding_rate, preamble_length=cfg.preamble, sync_word=cfg.syncword, tx_power=cfg.txpower,
            spi_transport=stick, gpio_manager=stick.gpio_manager if stick else None, **BOARDS[cfg.board])
        self.enable_tx = cfg.enable_tx
        self.on_link_state = None               # called with (connected, tx_ready), as LoRaHAMRadio does
        self.on_radio_change = None             # never called: the values change with a restart only
        self.lost = False                       # the stick went away while running
        self._stick_node = Path("/dev/bus/usb/{:03d}/{:03d}".format(*cfg.usb_device)) if stick else None
        self._stick_watch: asyncio.Task | None = None
        self._cleaned = False
        self._rflog = RfLog()
        if cfg.rf_log:
            self._rflog.open(cfg.rf_log_path)

    # LoRaHAMRadio's names for upstream's values
    @property
    def txpower(self) -> int:
        return self.tx_power

    @property
    def syncword(self) -> int:
        return self.sync_word

    def begin(self) -> bool:
        """Start the chip and its receive task. Requires a running loop."""
        if self._initialized:
            return True
        try:
            why = "" if super().begin() else "the chip does not answer"
        except Exception as exc:
            why = str(exc) or type(exc).__name__
        except SystemExit:                      # upstream's answer to a GPIO pin it cannot have
            why = "a GPIO pin is in use or not allowed, see the lines above"
        if why:
            self.cleanup()
            raise RadioStartError(f"openHop could not start the radio: {why}")
        if self._stick_node is not None:
            self._stick_watch = asyncio.get_running_loop().create_task(self._watch_stick(), name="USB stick watch")
        if self.on_link_state is not None:
            self.on_link_state(True, True)
        return True

    def _basic_radio_setup(self, use_busy_check: bool = False) -> bool:
        """Upstream's, then the sync word, which upstream leaves at what the chip holds: a stick without a reset pin
        keeps the last program's. Read back, it also tells that a chip is there: upstream asks the BUSY pin only, and
        that one can read low without a chip."""
        if not super()._basic_radio_setup(use_busy_check):
            return False
        # SX126x form of a one-byte sync word: each nibble followed by a 4 (0x12 -> 0x14 0x24)
        word = (self.sync_word & 0xF0 | 4, (self.sync_word & 0x0F) << 4 | 4)
        self.lora.writeRegister(REG_SYNC_WORD, word, 2)
        return tuple(self.lora.readRegister(REG_SYNC_WORD, 2)) == word

    async def _watch_stick(self) -> None:
        """Stop the program when the stick is gone: upstream would stay up and hear nothing."""
        while self._stick_node.exists():
            await asyncio.sleep(STICK_CHECK_S)
        logger.error("the radio's USB stick is gone (%s): stopping", self._stick_node)
        self.lost = True
        os.kill(os.getpid(), signal.SIGTERM)

    async def send(self, data: bytes) -> dict | None:
        """Upstream's send, with the RF log line; None without a transmission while RX-only. A send that raised or was
        cancelled may have been on the air: `unconfirmed`."""
        data = bytes(data)
        if not self.enable_tx:
            logger.debug("TX disabled (RX-only mode); packet discarded")
            return None
        try:
            result = await super().send(data)
        except BaseException:
            self._rflog.tx("unconfirmed", data)
            raise
        self._rflog.tx("ok", data)
        return result

    def set_rx_callback(self, callback) -> None:
        def received(data):
            self._rflog.rx(self.last_rssi, self.last_snr, data)
            if callback is not None:
                callback(data)
        super().set_rx_callback(received)

    def cleanup(self) -> None:
        """Release chip, pins and stick, once: upstream's repeater calls this too, and a second sleep command waits for a
        chip that already sleeps."""
        if self._cleaned:
            return
        self._cleaned = True
        super().cleanup()
        if self._stick_node is not None:
            from openhop_core.hardware.ch341.ch341_async import CH341Async
            CH341Async.reset_instance()

    async def aclose(self) -> None:
        if self._stick_watch is not None:
            self._stick_watch.cancel()
        await asyncio.to_thread(self.cleanup)
        self._rflog.close()
