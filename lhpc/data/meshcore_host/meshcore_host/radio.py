"""The one radio of this process: the LoRaHAM daemon's (loraham_radio) or, with `backend = "spi"`, a radio openHop's
own driver drives (direct_radio, whose hardware modules are imported for that backend only)."""

from __future__ import annotations

from .config import ConfigError, HostConfig
from .loraham_radio import LoRaHAMRadio


class RadioStartError(RuntimeError):
    """The radio this process drives itself did not start; the message is the whole report."""


def make_radio(cfg: HostConfig):
    """The radio object both roles run on, not started yet."""
    if cfg.backend == "spi":
        try:
            from .direct_radio import make
            return make(cfg)
        except ImportError as exc:
            raise ConfigError("this MeshCore build cannot drive a radio itself: install python3-spidev when it is missing, "
                              f"run lhpc build meshcore, or keep backend = daemon ({exc})") from exc
    return LoRaHAMRadio(
        data_socket=cfg.data_socket,
        config_socket=cfg.config_socket,
        frequency=cfg.frequency,
        bandwidth=cfg.bandwidth,
        spreading_factor=cfg.spreading_factor,
        coding_rate=cfg.coding_rate,
        txpower=cfg.txpower,
        txmaxpower=cfg.txmaxpower,
        crc=cfg.crc,
        preamble=cfg.preamble,
        syncword=cfg.syncword,
        ldro=cfg.ldro,
        enable_tx=cfg.enable_tx,
        rf_log_path=cfg.rf_log_path if cfg.rf_log else "",
    )
