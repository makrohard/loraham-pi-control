"""LoRaHAM daemon radio backend for openHop Core.

Implements openHop's ``LoRaRadio`` contract (``openhop_core.hardware.base``) on top of the
LoRaHAM daemon's framed data + config Unix sockets, so an openHop Companion node can use
the daemon-owned radio through the LoRaHAM daemon's sockets.

This adapter is deliberately MeshCore-protocol agnostic: it moves opaque RF payload bytes
and per-packet RSSI/SNR between the daemon and openHop. Packet parsing, routing, ACK/PATH/
TRACE, crypto and Companion semantics all live in openHop Core.

Daemon wire protocol (loraham_daemon framed_data.h, v111+):
    frame   = [type u8][payload_len u16 LE][payload]
    types   = RX_PACKET 0x01, TX_PACKET 0x02, ERROR 0x03, TX_RESULT 0x04
    RX_PACKET payload  = [rssi_cdbm i16 LE][snr_cdb i16 LE][RF bytes]
    TX_RESULT payload  = [status u8][flags u8][seq u16 LE]
Config socket is line-based ASCII (SET/GET). Channel access (LBT/CAD) is delegated to the
daemon's MANAGED TX mode; every TX_PACKET is answered by exactly one TX_RESULT.

TX is allowed only after the connect handshake verified RADIO=READY, TXMODE=MANAGED,
TXRESULT=1 and a usable CADWAIT (all global per-band daemon state another client could have
changed) — until then TX fails cleanly while RX keeps working.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import socket
import stat
import struct
from collections import deque
from collections.abc import Callable

from .rflog import RfLog

logger = logging.getLogger("LoRaHAMRadio")

try:  # openHop base class when available; adapter also works standalone (tests).
    from openhop_core.hardware.base import LoRaRadio as _LoRaRadioBase
    from openhop_core.protocol.packet_utils import calculate_lora_airtime_ms
except ImportError:  # pragma: no cover - exercised only without openhop installed
    _LoRaRadioBase = object
    calculate_lora_airtime_ms = None

FRAMED_DATA_HEADER_LEN = 3
FRAMED_DATA_TYPE_RX_PACKET = 0x01
FRAMED_DATA_TYPE_TX_PACKET = 0x02
FRAMED_DATA_TYPE_ERROR = 0x03
FRAMED_DATA_TYPE_TX_RESULT = 0x04
FRAMED_DATA_TYPES = {
    FRAMED_DATA_TYPE_RX_PACKET,
    FRAMED_DATA_TYPE_TX_PACKET,
    FRAMED_DATA_TYPE_ERROR,
    FRAMED_DATA_TYPE_TX_RESULT,
}

# RX_PACKET payload: [rssi_cdbm i16 LE][snr_cdb i16 LE][RF payload].
FRAMED_DATA_RX_META_LEN = 4
# TX_RESULT payload: [status u8][flags u8][seq u16 LE].
FRAMED_DATA_TX_RESULT_PAYLOAD_LEN = 4
# Sentinel for unavailable RSSI/SNR, in centi-units.
FRAMED_DATA_SIGNAL_UNAVAILABLE = -32768

# TX_RESULT wire status codes (loraham_daemon framed_data.h, v111). On-the-wire values,
# NOT the daemon's internal TxResult enum. There is no CAD_TIMEOUT status: a not-sent
# MANAGED TX reports CHANNEL_BUSY (2); a send-after-timeout reports OK (0) with the
# CAD_TIMEOUT flag.
TX_RESULT_STATUS_OK = 0
TX_RESULT_STATUS_BUSY = 1
TX_RESULT_STATUS_CHANNEL_BUSY = 2
TX_RESULT_STATUS_RADIO_NOT_READY = 3
TX_RESULT_STATUS_RADIO_ERROR = 4
TX_RESULT_STATUS_INVALID_PACKET = 5
TX_RESULT_STATUS_INVALID_BAND = 6

# Resolves a pending TX future when the daemon link dropped with the frame already
# written: distinct from None (an ERROR frame) so the RF log can say `unconfirmed`.
_TX_LINK_LOST = object()

# TX_RESULT flag bits (informational; status is authoritative).
TX_RESULT_FLAG_MANAGED = 0x01
TX_RESULT_FLAG_DEFERRED = 0x02
TX_RESULT_FLAG_CAD_TIMEOUT = 0x04

# Daemon CADWAIT default (seconds) if the status reply does not report it.
DEFAULT_CADWAIT_S = 1.5
# The daemon's CAD poll sleep (ms) and CAD symbol count when its status reply does not report
# them: the daemon's own poll default, and RadioLib's SX126x CAD length (an SX127x scan, reported
# as `-`, is shorter). A daemon up to 1.6.1 reports no CADSYM.
DEFAULT_CADPOLL_MS = 50
DEFAULT_CADSYM = 4
# Per CAD probe, on top of the scan itself: quiesce, SPI and RX restore. Measured 15-40 ms on a
# box; this is more than twice that.
CAD_PROBE_OVERHEAD_S = 0.100

# How often to ask the daemon (GET CHANNEL NOSCAN) for a fresh live-channel RSSI to keep
# get_noise_floor() current. NOSCAN reports LIVERSSI without entering CAD: the plain `GET CHANNEL`
# runs a CAD scan on an idle receiver, which destroys a frame that is arriving; polled every 5 s
# that way it cost ~46 % of received frames at SF12/BW125 (measured on a Zero 2 W).
NOISE_POLL_INTERVAL_S = 5.0

# CRC and LDRO in a `GET RADIO` reply (LDRO can be AUTO too).
_LIVE_FLAG = {"1": True, "0": False}

# Daemon live-RSSI sentinel (config_status_live_rssi_dbm) returned when the radio is
# TX-busy or its mutex is contended — not a real measurement, so it is never cached.
LIVE_RSSI_UNAVAILABLE_DBM = -200.0

# Largest RF payload the daemon protocol can carry (LoRa maximum).
MAX_RF_PAYLOAD = 255

# Bounded RX buffer for the wait_for_rx() fallback path. The primary delivery path is the
# RX callback (openHop's Dispatcher registers one); this queue only matters for callers
# without a callback, and must never grow without bound if nobody drains it.
RX_QUEUE_MAX = 64

VALID_BANDWIDTHS_HZ = {
    7800, 10400, 15600, 20800, 31250, 41700, 62500, 125000, 250000, 500000,
}


def resolve_socket_path(configured: str) -> str:
    """systemd deployments serve the daemon sockets under /run/loraham; a direct/user start in
    the folder its LORAHAM_SOCKET_DIR names. Prefer the /run/loraham path when the socket
    already exists there, else the configured path.

    LOCKSTEP: this policy also lives in lhpc/core/daemon_control.py
    (_prefer_run_socket). It must stay runtime-resolved here (the daemon can restart
    under either namespace while this app runs), so a daemon socket-dir change must
    be applied to both sites."""
    if not configured:
        return configured
    run = os.path.join("/run/loraham", os.path.basename(configured))
    try:
        if stat.S_ISSOCK(os.stat(run).st_mode):
            return run
    except OSError:
        pass
    return configured


def _peer_pid(writer: asyncio.StreamWriter) -> int:
    """The process at the other end of a Unix socket."""
    peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("3i", peer)[0]


def managed_tx_worst_case_s(cadwait_ms: int, cadpoll_ms: int, cad_symbols: int,
                            sf: int, bw_hz: float) -> float:
    """Longest time (s) the daemon's MANAGED mode holds a frame on a busy channel.

    The daemon counts ticks, not time: ceil(CADWAIT / CADPOLL) ticks, each one CAD probe plus a
    CADPOLL sleep, with no sleep after the last tick. A probe is the scan (cad_symbols symbols)
    plus CAD_PROBE_OVERHEAD_S. A poll interval of 0 gives 0 ticks, as in the daemon.
    """
    if cadpoll_ms <= 0 or cadwait_ms <= 0:
        return 0.0
    ticks = (cadwait_ms + cadpoll_ms - 1) // cadpoll_ms
    probe_s = cad_symbols * (2 ** sf) / bw_hz + CAD_PROBE_OVERHEAD_S
    return ticks * probe_s + (ticks - 1) * cadpoll_ms / 1000.0


class LoRaHAMRadio(_LoRaRadioBase):
    """openHop radio backend speaking the LoRaHAM daemon socket protocol."""

    def __init__(
        self,
        *,
        data_socket: str,
        config_socket: str,
        frequency: int,
        bandwidth: int,
        spreading_factor: int,
        coding_rate: int,
        txpower: int,
        txmaxpower: int | None = None,
        crc: bool = True,
        preamble: int = 16,
        syncword: int = 0x12,
        ldro: bool | None = False,
        enable_tx: bool = False,
        apply_config: bool = True,
        connect_timeout: float = 5.0,
        reconnect_delay: float = 5.0,
        tx_result_margin: float = 1.0,
        max_packet_size: int = 255,
        noise_poll_interval: float = NOISE_POLL_INTERVAL_S,
        resolve_sockets: bool = True,
        rf_log_path: str = "",
    ) -> None:
        # Configured paths are kept as given; resolution against /run/loraham
        # happens on EVERY connect attempt (the daemon can restart under either
        # namespace while this app runs).
        self._configured_data_socket = data_socket
        self._configured_config_socket = config_socket
        self._resolve_sockets = resolve_sockets
        self.data_socket = data_socket
        self.config_socket = config_socket
        # Canonical names: openHop's Dispatcher reads spreading_factor / bandwidth /
        # coding_rate / preamble_length from the radio via getattr for airtime maths
        # (flood RX delay, TX budget, retransmit jitter) — they MUST exist under
        # exactly these names or silent wrong fallbacks (SF10/250k/CR5/8) apply.
        self.frequency = frequency
        self.bandwidth = bandwidth
        self.spreading_factor = spreading_factor
        self.coding_rate = coding_rate
        self.crc = crc
        self.preamble_length = preamble
        self.syncword = syncword
        self.ldro = ldro
        self.txpower = txpower
        self.txmaxpower = txpower if txmaxpower is None else txmaxpower
        self.enable_tx = enable_tx
        self.apply_config = apply_config
        self.connect_timeout = connect_timeout
        self.reconnect_delay = reconnect_delay
        self.tx_result_margin = tx_result_margin
        self.max_packet_size = max_packet_size
        self._noise_poll_interval = noise_poll_interval

        self._validate_config()
        # The radio values a daemon gets that has not taken them yet: the configured ones, later those set live since.
        self._config_command = self._format_config_command()
        # The pid of the daemon that took them; None: the one connected now did not, and runs on those of its own start.
        self._daemon_pid: int | None = None

        # The RF log is opened before the daemon link: a path that cannot be
        # opened fails startup, like every other LoRaHAM writer. Empty = off.
        self._rflog = RfLog()
        if rf_log_path:
            self._rflog.open(rf_log_path)
        self._frame_submitted = False

        self._rx_callback: Callable | None = None
        self._rx_queue: deque = deque(maxlen=RX_QUEUE_MAX)
        self._rx_available = asyncio.Event()
        self._last_rssi = 0
        self._last_snr = 0.0
        # Cached idle-channel RSSI (dBm) from the daemon's live-RSSI reads; None
        # until the first CHANNEL reply and reset on disconnect.
        self._noise_floor: float | None = None

        self._data_reader: asyncio.StreamReader | None = None
        self._data_writer: asyncio.StreamWriter | None = None
        self._config_reader: asyncio.StreamReader | None = None
        self._config_writer: asyncio.StreamWriter | None = None

        self._running = False
        self._closed = False
        self._manager_task: asyncio.Task | None = None
        # Serialises the whole TX transaction (arm pending -> write -> await -> consume)
        # so at most one _pending_tx_result exists at any time even if sends overlap.
        self._tx_lock = asyncio.Lock()
        self._cadwait_s = DEFAULT_CADWAIT_S
        self._cadpoll_ms = DEFAULT_CADPOLL_MS
        self._cadsym = DEFAULT_CADSYM
        self._tx_ready = False
        self._connected = False
        self._pending_tx_result: asyncio.Future | None = None

        # Optional observer: called with (connected: bool, tx_ready: bool) on every
        # connection state change, for host-level readiness reporting.
        self.on_link_state: Callable[[bool, bool], None] | None = None
        # Optional observer: called after the radio values here changed to what the daemon reports.
        self.on_radio_change: Callable[[], None] | None = None
        # Whether the connected daemon answers GET RADIO (1.5.0; its STATUS has RADIOERR= since then).
        self._reports_radio = False

    # ------------------------------------------------------------------
    # Config validation
    # ------------------------------------------------------------------

    def _validate_config(self) -> None:
        for name in ("data_socket", "config_socket"):
            value = getattr(self, name)
            if not isinstance(value, str) or value == "":
                raise ValueError(f"{name} must be a non-empty string")
        for name in ("frequency", "spreading_factor", "bandwidth", "coding_rate",
                     "preamble_length", "syncword",
                     "txpower", "txmaxpower", "max_packet_size"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be an integer")  # noqa: TRY004 - config.py and the host tests catch ValueError for a bad setting
        if self.frequency <= 0:
            raise ValueError("frequency must be positive")
        if self.bandwidth not in VALID_BANDWIDTHS_HZ:
            raise ValueError("bw must be a valid SX127x LoRa bandwidth in Hz")
        if not 6 <= self.preamble_length <= 65535:
            raise ValueError("preamble must be between 6 and 65535")
        if not 7 <= self.spreading_factor <= 12:
            raise ValueError("sf must be between 7 and 12")
        if not 5 <= self.coding_rate <= 8:
            raise ValueError("cr must be between 5 and 8")
        if not 0 <= self.syncword <= 0xFF:
            raise ValueError("syncword must fit in one byte")
        if not 0 <= self.txpower <= 20:
            raise ValueError("txpower must be between 0 and 20 dBm")
        if not self.txpower <= self.txmaxpower <= 20:
            raise ValueError("txmaxpower must be between txpower and 20 dBm")
        if not 1 <= self.max_packet_size <= 255:
            raise ValueError("max_packet_size must be between 1 and 255")
        for name in ("crc", "ldro", "enable_tx", "apply_config"):
            if not isinstance(getattr(self, name), bool) and not (name == "ldro" and self.ldro is None):    # AUTO
                raise ValueError(f"{name} must be boolean")
        for name in ("connect_timeout", "reconnect_delay"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be a positive number")
        if (isinstance(self.tx_result_margin, bool)
                or not isinstance(self.tx_result_margin, (int, float))
                or self.tx_result_margin < 0):
            raise ValueError("tx_result_margin must be zero or positive")

    # ------------------------------------------------------------------
    # openHop LoRaRadio contract
    # ------------------------------------------------------------------

    # Upstream's spellings: openhop_repeater caches `radio.tx_power` for the hosted Companion's
    # self-info and openhop_core's radio_capabilities resolves `max_tx_power_dbm` — without them
    # the dashboard and the Web UI report 14 / 22 dBm whatever LHPC configured.
    @property
    def tx_power(self) -> int:
        return self.txpower

    @property
    def max_tx_power_dbm(self) -> int:
        return self.txmaxpower

    def begin(self) -> None:
        """Start the persistent daemon connection manager. Requires a running loop."""
        if self._running:
            return
        loop = asyncio.get_running_loop()
        self._running = True
        self._manager_task = loop.create_task(
            self._connection_loop(), name="LoRaHAM daemon socket manager"
        )

    async def send(self, data: bytes) -> dict | None:
        """Transmit one RF payload through the daemon and await its TX_RESULT.

        Returns a metadata dict on a confirmed successful transmission, None on any
        failure — exactly the contract openHop's Dispatcher expects.
        """
        data = bytes(data)
        if not self.enable_tx:
            logger.debug("TX disabled (RX-only mode); packet discarded")
            return None
        if not data or len(data) > self.max_packet_size:
            logger.error("TX payload size invalid: %d bytes", len(data))
            return None

        async with self._tx_lock:
            # Reject a missing or closing transport so a result of a timed-out or
            # cancelled TX cannot be inherited by a new future before the reconnect
            # handshake re-establishes a fresh stream. While that handshake runs no
            # other one is asked for: it would close the link as soon as it is up.
            if not self._connected or self._data_writer is None or self._data_writer.is_closing():
                logger.warning("Daemon data socket not connected; packet not sent")
                return None
            if not self._tx_ready:
                # Do not latch a failed handshake forever: force a reconnect,
                # which re-runs the GET STATUS handshake (paced by
                # reconnect_delay), so a transient RADIO=INITIALIZING or a
                # briefly-flipped TXMODE recovers without a socket error.
                logger.warning(
                    "Daemon TX not ready (CADWAIT/TXMODE/TXRESULT); packet not "
                    "sent, re-handshaking"
                )
                self._request_reconnect()
                return None

            airtime_ms = self._calculate_airtime_ms(len(data))
            # The daemon may hold the frame for its whole MANAGED busy wait before it answers.
            # Hardening: never shorter than CADWAIT itself, though a fast probe can make the
            # daemon's tick sum (its real bound) smaller.
            timeout = (
                max(self._cadwait_s,
                    managed_tx_worst_case_s(round(self._cadwait_s * 1000), self._cadpoll_ms,
                                            self._cadsym, self.spreading_factor, self.bandwidth))
                + (airtime_ms / 1000.0) + self.tx_result_margin
            )

            loop = asyncio.get_running_loop()
            future: asyncio.Future = loop.create_future()
            # Arm the pending slot before writing so a fast TX_RESULT is not missed.
            self._pending_tx_result = future

            # Once the whole frame is written the daemon owns it and may transmit
            # it whatever happens to this coroutine; a result lost after that
            # point is logged as `unconfirmed`, never as not radiated.
            self._frame_submitted = False       # set by _write_frame once the bytes are handed over
            try:
                await self._write_frame(FRAMED_DATA_TYPE_TX_PACKET, data)
                result = await asyncio.wait_for(future, timeout=timeout)
            except asyncio.CancelledError:
                # Clear our slot before unwinding so a late TX_RESULT cannot be
                # mis-associated with the next send(); force a fresh handshake.
                if self._pending_tx_result is future:
                    self._pending_tx_result = None
                self._set_tx_ready(False)
                self._request_reconnect()
                if self._frame_submitted:
                    self._rflog.tx("unconfirmed", data)
                raise
            except (TimeoutError, asyncio.TimeoutError):
                # asyncio.TimeoutError is only an alias of TimeoutError from 3.11 on;
                # catching both keeps the reconnect guard working on Python 3.10.
                if self._pending_tx_result is future:
                    self._pending_tx_result = None
                self._set_tx_ready(False)
                logger.warning(
                    "No TX_RESULT after %.2f s; packet result lost, reconnecting", timeout
                )
                self._request_reconnect()
                self._rflog.tx("unconfirmed", data)
                return None
            except (ConnectionError, OSError) as exc:
                # Stream error: the frame may already have reached the daemon, so a late
                # TX_RESULT could be inherited by the next send(). Invalidate and reconnect.
                if self._frame_submitted:
                    self._rflog.tx("unconfirmed", data)
                if self._pending_tx_result is future:
                    self._pending_tx_result = None
                self._set_tx_ready(False)
                logger.error("Daemon TX stream error: %s", exc)
                self._request_reconnect()
                return None
            except Exception as exc:
                # Local error before anything went out; connection stays usable.
                if self._pending_tx_result is future:
                    self._pending_tx_result = None
                logger.error("Daemon TX failed: %s", exc)
                return None

            if result is None or result is _TX_LINK_LOST:
                # Resolved by an ERROR frame (the daemon refused it: not radiated)
                # or by a connection drop (the daemon may still transmit it).
                logger.warning("TX aborted before a result was received")
                if result is _TX_LINK_LOST:
                    self._rflog.tx("unconfirmed", data)
                return None

            status, flags, seq = result
            if status == TX_RESULT_STATUS_OK:
                # OK also covers send-after-CAD-timeout (flag 0x04): transmitted.
                self._rflog.tx("ok", data)
                logger.debug(
                    "TX ok: %d bytes, airtime %.1f ms, flags=0x%02X seq=%d",
                    len(data), airtime_ms, flags, seq,
                )
                return {"airtime_ms": airtime_ms, "tx_flags": flags, "tx_seq": seq}
            if status in (TX_RESULT_STATUS_BUSY, TX_RESULT_STATUS_CHANNEL_BUSY):
                logger.info("Channel busy (status=%d); packet not sent", status)
            elif status in (TX_RESULT_STATUS_RADIO_NOT_READY, TX_RESULT_STATUS_RADIO_ERROR):
                logger.error("Daemon radio error (status=%d seq=%d)", status, seq)
            elif status in (TX_RESULT_STATUS_INVALID_PACKET, TX_RESULT_STATUS_INVALID_BAND):
                logger.error("Daemon rejected packet (status=%d seq=%d)", status, seq)
            else:
                logger.error("Unknown TX_RESULT status=%d seq=%d", status, seq)
            return None

    async def wait_for_rx(self) -> bytes:
        """Fallback RX path for callers without an RX callback.

        Raises ConnectionError once the radio has been closed, so shutdown wakes
        blocked waiters instead of hanging them forever.
        """
        while True:
            if self._rx_queue:
                rf, rssi, snr = self._rx_queue.popleft()
                if not self._rx_queue:
                    self._rx_available.clear()
                self._last_rssi = rssi
                self._last_snr = snr
                return rf
            if self._closed:
                raise ConnectionError("LoRaHAMRadio is closed")
            self._rx_available.clear()
            await self._rx_available.wait()

    def set_rx_callback(self, callback: Callable | None) -> None:
        """Register the per-packet callback: callback(data, rssi, snr)."""
        self._rx_callback = callback

    def sleep(self) -> None:
        """No-op: the daemon owns radio power management."""

    def get_last_rssi(self) -> int:
        # Same rounding as the per-packet callback values, so companion stats and
        # dispatcher-stamped packet RSSI agree for the same reception.
        return round(self._last_rssi)

    def get_last_snr(self) -> float:
        return float(self._last_snr)

    def get_noise_floor(self) -> float | None:
        """Idle-channel RSSI (dBm) cached from the daemon's live-RSSI reads.

        openHop's repeater samples this for its noise-floor history. None until
        the first CHANNEL reply is seen (or while disconnected).
        """
        return self._noise_floor

    def get_cached_noise_floor(self) -> float | None:
        """The same cached value, for openHop's CompanionRadio._get_radio_stats
        (STATS_TYPE_RADIO). None until the first CHANNEL reply is seen (or while
        disconnected), so the Companion frame keeps openHop's 0 fallback.
        """
        return self._noise_floor

    async def refresh_noise_floor(self) -> float | None:
        """Ask the daemon (GET CHANNEL NOSCAN) for a fresh channel read — never runs a CAD scan. A daemon that
        answers GET RADIO is asked for the radio values in effect too (`_maybe_follow_radio`).

        Best-effort: the reply is parsed and cached by the config reader loop
        (LIVERSSI). Mirrors the TCP radio's refresh/get pair; the noise poller
        drives this on a timer, but openHop may also call it directly.
        """
        writer = self._config_writer
        if writer is not None and not writer.is_closing():
            try:
                await self._write_config_command(
                    "GET CHANNEL NOSCAN\n" + ("GET RADIO\n" if self._reports_radio else ""))
            except Exception as exc:
                logger.debug("Noise-floor refresh failed: %s", exc)
        return self._noise_floor

    def _maybe_update_noise_floor(self, line: str) -> None:
        """Cache the daemon's live channel RSSI from a `CHANNEL …` status line.

        LIVERSSI is a chip-native idle-channel RSSI read (readLiveRssi) — the
        closest value the daemon exposes to a noise floor. The -200 dBm sentinel
        (TX-busy / mutex contended) is discarded so a real reading is kept.
        """
        if "CHANNEL" not in line.upper():
            return
        fields = self._parse_key_value_fields(line)
        raw = fields.get("LIVERSSI") or fields.get("RSSI")
        if raw is None:
            return
        try:
            value = float(raw)
        except ValueError:
            return
        if value <= LIVE_RSSI_UNAVAILABLE_DBM:
            return
        self._noise_floor = value

    def _maybe_follow_radio(self, line: str) -> None:
        """Take over the radio values of a `RADIO …` reply: a change made on LHPC's Daemon radio page reaches
        openHop's airtime numbers and the values its nodes show.

        They describe the chip only with RADIO=READY in the same reply. A reply with a field missing or with one that
        does not parse changes nothing. In FSK FREQ and POWER alone are taken over.
        """
        if not line.startswith("RADIO "):
            return
        fields = self._parse_key_value_fields(line)
        if fields.get("RADIO") != "READY":
            return
        if self._daemon_pid is None:          # it has not taken the values yet (radio not ready, or busy): again,
            self._request_reconnect()         # and the ones it started with are not taken over
            return
        try:
            live = {"frequency": round(float(fields["FREQ"]) * 1_000_000), "txpower": int(fields["POWER"])}
            if fields["MODE"] != "FSK":           # there the others have no value, PREAMBLE and SYNC one for FSK
                live |= {
                    "bandwidth": round(float(fields["BW"]) * 1000),
                    "spreading_factor": int(fields["SF"]),
                    "coding_rate": int(fields["CR"]),
                    "preamble_length": int(fields["PREAMBLE"]),
                    "syncword": int(fields["SYNC"], 16),
                    "crc": _LIVE_FLAG[fields["CRC"]],
                    "ldro": None if fields["LDRO"] == "AUTO" else _LIVE_FLAG[fields["LDRO"]],
                }
        except (KeyError, ValueError):
            return
        if all(getattr(self, name) == value for name, value in live.items()):
            return
        for name, value in live.items():
            setattr(self, name, value)
        self._config_command = self._format_config_command()
        logger.info("The daemon's radio values changed: %s", line)
        if self.on_radio_change is not None:
            try:
                self.on_radio_change()
            except Exception:
                logger.exception("on_radio_change observer failed")

    def check_radio_health(self) -> bool:
        """Periodic health probe (called by openHop's maintenance loop in a thread).

        Purely observational: reconnection is the connection manager's job.
        """
        healthy = self._connected and (self._tx_ready or not self.enable_tx)
        if not healthy:
            logger.warning(
                "Daemon link unhealthy: connected=%s tx_ready=%s (tx enabled=%s)",
                self._connected, self._tx_ready, self.enable_tx,
            )
        return healthy

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def is_connected(self) -> bool:
        """`connected` under openHop's name: it holds the node's own packets a few seconds for a link that is down. Not
        `tx_ready`: only a packet makes this adapter ask a daemon that was not ready again."""
        return self._connected

    @property
    def tx_ready(self) -> bool:
        return self._tx_ready

    async def aclose(self) -> None:
        """Orderly shutdown: stop the manager, close sockets, release waiters."""
        self._running = False
        self._closed = True
        task = self._manager_task
        self._manager_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_sockets()
        self._rflog.close()
        # Wake any wait_for_rx() waiter so it observes the closed state.
        self._rx_available.set()

    # ------------------------------------------------------------------
    # Daemon connection management
    # ------------------------------------------------------------------

    def _set_link_state(self, connected: bool, tx_ready: bool) -> None:
        changed = (connected != self._connected) or (tx_ready != self._tx_ready)
        self._connected = connected
        self._tx_ready = tx_ready
        if changed and self.on_link_state is not None:
            try:
                self.on_link_state(connected, tx_ready)
            except Exception:
                logger.exception("on_link_state observer failed")

    def _set_tx_ready(self, ready: bool) -> None:
        self._set_link_state(self._connected, ready)

    async def _open_unix_connection(self, path: str, label: str):
        logger.info("Connecting LoRaHAM %s socket: %s", label, path)
        try:
            return await asyncio.wait_for(
                asyncio.open_unix_connection(path), timeout=self.connect_timeout
            )
        except FileNotFoundError as exc:
            raise ConnectionError(f"LoRaHAM {label} socket not found: {path}") from exc
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise ConnectionError(
                f"Timed out connecting LoRaHAM {label} socket: {path}"
            ) from exc
        except OSError as exc:
            raise ConnectionError(
                f"Unable to connect LoRaHAM {label} socket {path}: {exc}"
            ) from exc

    async def _connect_sockets(self) -> None:
        self._fail_pending_tx(link_lost=True)
        self._cadwait_s = DEFAULT_CADWAIT_S
        self._set_link_state(False, False)

        if self._resolve_sockets:
            self.data_socket = resolve_socket_path(self._configured_data_socket)
            self.config_socket = resolve_socket_path(self._configured_config_socket)

        self._data_reader, self._data_writer = await self._open_unix_connection(
            self.data_socket, "data"
        )
        self._config_reader, self._config_writer = await self._open_unix_connection(
            self.config_socket, "config"
        )

        # The daemon that took the radio values has them still, also after a USB replug, or newer ones set live.
        pid = _peer_pid(self._config_writer)
        if pid != self._daemon_pid:
            self._daemon_pid = pid if not self.apply_config or await self._send_config() else None
        if self.enable_tx:
            # Delegate LBT to the daemon and ask for a per-TX result frame.
            await self._write_config_command("SET TXMODE=MANAGED\n")
            await self._write_config_command("SET TXRESULT=1\n")

        tx_ready = await self._handshake_status()
        self._set_link_state(True, tx_ready and self._daemon_pid is not None)
        logger.info("LoRaHAM daemon sockets connected (tx_ready=%s)", self._tx_ready)

    @staticmethod
    def _format_decimal(value: float) -> str:
        return f"{value:.6f}".rstrip("0").rstrip(".")

    def _format_config_command(self) -> str:
        return (
            "SET MODE=LORA "
            f"FREQ={self._format_decimal(self.frequency / 1_000_000)} "
            f"SF={self.spreading_factor} "
            f"BW={self._format_decimal(self.bandwidth / 1000)} "
            f"CR={self.coding_rate} "
            f"CRC={1 if self.crc else 0} "
            f"PREAMBLE={self.preamble_length} "
            f"SYNC=0x{self.syncword:02X} "
            f"LDRO={'AUTO' if self.ldro is None else int(self.ldro)} "
            f"POWER={self.txpower}\n"
        )

    async def _send_config(self) -> bool:
        """Send the radio values; whether the daemon took them."""
        logger.info("Applying LoRaHAM radio config: %s", self._config_command.strip())
        await self._write_config_command(self._config_command)
        try:
            answer = await asyncio.wait_for(self._config_answer(), timeout=self.connect_timeout)
        except (TimeoutError, asyncio.TimeoutError):
            answer = "no answer"
        if answer != "OK":
            logger.warning("The daemon did not take the radio values (%s); TX inhibited", answer)
        return answer == "OK"

    async def _config_answer(self) -> str:
        """The daemon's `OK` or `ERR <why>` to the command just sent."""
        while True:
            line = await self._config_reader.readline()
            if not line:
                raise ConnectionError("LoRaHAM config socket closed before the answer to the radio values")
            answer = line.decode(errors="replace").strip()
            if answer == "OK" or answer.startswith("ERR"):
                return answer

    async def _write_config_command(self, command: str) -> None:
        writer = self._config_writer
        if writer is None:
            raise ConnectionError("LoRaHAM config socket is not connected")
        writer.write(command.encode("ascii"))
        await writer.drain()

    @staticmethod
    def _parse_key_value_fields(line: str) -> dict:
        return {
            key.upper(): value.upper()
            for key, value in re.findall(r"\b([A-Z]+)=([^\s]+)", line.upper())
        }

    @staticmethod
    def _positive_int(value: str | None, default: int) -> int:
        """A status field as a positive integer; missing, AUTO, `-` or anything else -> default."""
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return number if number > 0 else default

    async def _handshake_status(self) -> bool:
        """One-shot connect handshake: `GET STATUS`, cache CADWAIT/CADPOLL/CADSYM, verify TX gates.

        Returns whether TX is ready. A daemon that sends no status is connected to again, also without TX: whether it
        reports its radio is not known, and a value set live there would never be read.
        """
        await self._write_config_command("GET STATUS\n")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.connect_timeout
        buffer = bytearray()

        while True:
            try:
                data = await asyncio.wait_for(
                    self._config_reader.read(256), timeout=deadline - loop.time()
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise ConnectionError("No daemon status reply") from exc
            if not data:
                raise ConnectionError("LoRaHAM config socket closed during status handshake")

            buffer.extend(data)
            while b"\n" in buffer:
                line, _, rest = buffer.partition(b"\n")
                buffer = bytearray(rest)
                decoded = line.decode(errors="replace").rstrip("\r")
                logger.debug("LoRaHAM config socket: %s", decoded)

                fields = self._parse_key_value_fields(decoded)
                if "CADWAIT" not in fields:
                    continue
                cadwait_ok = False
                try:
                    self._cadwait_s = max(int(fields["CADWAIT"]) / 1000.0, 0.0)
                    cadwait_ok = True
                    logger.info("LoRaHAM CADWAIT=%s ms", fields["CADWAIT"])
                except ValueError:
                    logger.warning("Bad LoRaHAM CADWAIT value: %s", fields["CADWAIT"])
                # Read anew from every handshake's reply; they size the TX_RESULT wait only and
                # never gate TX readiness.
                self._cadpoll_ms = self._positive_int(fields.get("CADPOLL"), DEFAULT_CADPOLL_MS)
                self._cadsym = self._positive_int(fields.get("CADSYM"), DEFAULT_CADSYM)
                self._reports_radio = "RADIOERR" in fields

                if not self.enable_tx:
                    return False
                radio = fields.get("RADIO")
                txmode = fields.get("TXMODE")
                txresult = fields.get("TXRESULT")
                if (cadwait_ok and radio == "READY"
                        and txmode == "MANAGED" and txresult == "1"):
                    return True
                logger.warning(
                    "LoRaHAM TX not ready: RADIO=%s CADWAIT_ok=%s TXMODE=%s "
                    "TXRESULT=%s; TX inhibited",
                    radio, cadwait_ok, txmode, txresult,
                )
                return False

    async def _config_reader_loop(self) -> None:
        buffer = bytearray()
        while True:
            data = await self._config_reader.read(256)
            if not data:
                raise ConnectionError("LoRaHAM config socket closed")
            buffer.extend(data)
            while b"\n" in buffer:
                line, _, rest = buffer.partition(b"\n")
                buffer = bytearray(rest)
                decoded = line.decode(errors="replace").rstrip("\r")
                logger.debug("LoRaHAM config socket: %s", decoded)
                self._maybe_update_noise_floor(decoded)
                self._maybe_follow_radio(decoded)
            if len(buffer) > 4096:
                logger.warning("Discarding oversized LoRaHAM config socket buffer")
                buffer.clear()

    async def _noise_poll_loop(self) -> None:
        """Refresh the cached noise floor on a timer while connected.

        Spawned per-connection alongside the reader loops and cancelled with
        them on disconnect, so it only runs while the config socket is up.
        """
        while True:
            await self.refresh_noise_floor()
            await asyncio.sleep(self._noise_poll_interval)

    async def _read_exact(self, reader: asyncio.StreamReader, size: int, label: str) -> bytes:
        try:
            return await reader.readexactly(size)
        except asyncio.IncompleteReadError as exc:
            raise ConnectionError(
                f"LoRaHAM {label} socket closed while reading {size} bytes"
            ) from exc

    def _decode_frame_header(self, header: bytes):
        frame_type, payload_len = struct.unpack("<BH", header)
        if frame_type not in FRAMED_DATA_TYPES:
            # Unknown type means framing may be lost entirely; treated as a connection
            # error by the reader loop, which forces a clean reconnect.
            raise ValueError(f"unknown LoRaHAM frame type 0x{frame_type:02X}")
        return frame_type, payload_len

    async def _read_frame(self, reader: asyncio.StreamReader, label: str):
        header = await self._read_exact(reader, FRAMED_DATA_HEADER_LEN, label)
        frame_type, payload_len = self._decode_frame_header(header)
        if payload_len == 0:
            return frame_type, b""
        # Oversize guard: RX_PACKET carries 4 metadata bytes before the RF payload.
        # RX is judged against the PROTOCOL maximum (255), not max_packet_size — that
        # is a local TX MTU and must not discard valid packets other nodes sent.
        if frame_type == FRAMED_DATA_TYPE_RX_PACKET:
            if payload_len > FRAMED_DATA_RX_META_LEN + MAX_RF_PAYLOAD:
                await self._read_exact(reader, payload_len, label)
                logger.warning("Dropping oversized LoRaHAM RX frame: %d bytes", payload_len)
                return None, b""
        elif frame_type == FRAMED_DATA_TYPE_TX_PACKET and payload_len > self.max_packet_size:
            await self._read_exact(reader, payload_len, label)
            logger.warning("Dropping oversized LoRaHAM frame: %d bytes", payload_len)
            return None, b""
        payload = await self._read_exact(reader, payload_len, label)
        return frame_type, payload

    def _handle_rx_packet(self, payload: bytes):
        if len(payload) < FRAMED_DATA_RX_META_LEN:
            logger.warning("Ignoring short LoRaHAM RX frame: %d bytes", len(payload))
            return None
        rssi_cdbm = int.from_bytes(payload[0:2], "little", signed=True)
        snr_cdb = int.from_bytes(payload[2:4], "little", signed=True)
        rf = payload[FRAMED_DATA_RX_META_LEN:]
        if not rf:
            logger.warning("Ignoring empty LoRaHAM RX packet frame")
            return None
        rssi = 0.0 if rssi_cdbm == FRAMED_DATA_SIGNAL_UNAVAILABLE else rssi_cdbm / 100.0
        snr = 0.0 if snr_cdb == FRAMED_DATA_SIGNAL_UNAVAILABLE else snr_cdb / 100.0
        return bytes(rf), rssi, snr

    async def _data_reader_loop(self) -> None:
        while True:
            frame_type, payload = await self._read_frame(self._data_reader, "data")
            if frame_type is None:
                continue
            if frame_type == FRAMED_DATA_TYPE_RX_PACKET:
                decoded = self._handle_rx_packet(payload)
                if decoded is None:
                    continue
                rf, rssi, snr = decoded
                self._last_rssi = rssi
                self._last_snr = snr
                # What the radio received — before the callback or the queue.
                self._rflog.rx(rssi, snr, rf)
                cb = self._rx_callback
                if cb is not None:
                    try:
                        cb(rf, round(rssi), snr)
                    except Exception:
                        logger.exception("RX callback failed")
                else:
                    # Bounded fallback queue (drop-oldest under overload).
                    self._rx_queue.append((rf, rssi, snr))
                    self._rx_available.set()
                continue
            if frame_type == FRAMED_DATA_TYPE_TX_RESULT:
                self._deliver_tx_result(payload)
                continue
            if frame_type == FRAMED_DATA_TYPE_ERROR:
                logger.error(
                    "LoRaHAM framed data error: %s",
                    payload.decode("utf-8", errors="replace"),
                )
                if self._pending_tx_result is not None:
                    # A daemon ERROR can arrive instead of — or in addition to — a
                    # TX_RESULT. The pairing of pending sends to results is now
                    # ambiguous (a late TX_RESULT could resolve the NEXT send), so
                    # fail the in-flight transmit AND resync with a reconnect,
                    # exactly like the timeout path.
                    self._fail_pending_tx()
                    self._set_tx_ready(False)
                    self._request_reconnect()
                continue
            logger.warning("Ignoring unexpected LoRaHAM data frame type 0x%02X", frame_type)

    def _deliver_tx_result(self, payload: bytes) -> None:
        # TX_RESULT payload is exactly 4 bytes; any other length is malformed. Ignore it
        # (do not resolve the pending future) and let the timeout act.
        if len(payload) != FRAMED_DATA_TX_RESULT_PAYLOAD_LEN:
            logger.warning("Ignoring malformed TX_RESULT frame: %d bytes", len(payload))
            return
        status, flags, seq = struct.unpack("<BBH", payload)
        future = self._pending_tx_result
        if future is None or future.done():
            logger.warning(
                "Discarding unexpected TX_RESULT (status=%d flags=0x%02X seq=%d)",
                status, flags, seq,
            )
            return
        self._pending_tx_result = None
        future.set_result((status, flags, seq))

    def _fail_pending_tx(self, *, link_lost: bool = False) -> None:
        # None: the daemon answered with ERROR, the packet was not sent. Link
        # lost: the frame reached the daemon and its result is simply unknown.
        future = self._pending_tx_result
        self._pending_tx_result = None
        if future is not None and not future.done():
            future.set_result(_TX_LINK_LOST if link_lost else None)

    def _request_reconnect(self) -> None:
        # Closing the data writer drops the transport, which makes the reader loops error
        # out so the connection loop reconnects.
        writer = self._data_writer
        if writer is not None:
            try:
                writer.close()
            except Exception as exc:
                logger.debug("Error while forcing reconnect: %s", exc)

    async def _connection_loop(self) -> None:
        while self._running:
            tasks = []
            try:
                await self._connect_sockets()
                tasks = [
                    asyncio.create_task(
                        self._data_reader_loop(), name="LoRaHAM data socket reader"
                    ),
                    asyncio.create_task(
                        self._config_reader_loop(), name="LoRaHAM config socket reader"
                    ),
                    asyncio.create_task(
                        self._noise_poll_loop(), name="LoRaHAM noise-floor poller"
                    ),
                ]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("LoRaHAM socket connection error: %s", exc)
            finally:
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                await self._close_sockets()
            if self._running:
                logger.info(
                    "Reconnecting LoRaHAM daemon sockets in %.1f s", self.reconnect_delay
                )
                await asyncio.sleep(self.reconnect_delay)

    async def _close_sockets(self) -> None:
        # Resolve any in-flight transmit so it does not hang across reconnect, and
        # require a fresh handshake before the next TX.
        self._fail_pending_tx(link_lost=True)
        self._set_link_state(False, False)
        # Drop the cached noise floor: a value read before the drop is stale, so the
        # stats path omits noise_floor (None) until the poller refreshes it after
        # reconnect.
        self._noise_floor = None

        writers = (self._data_writer, self._config_writer)
        self._data_reader = None
        self._data_writer = None
        self._config_reader = None
        self._config_writer = None
        for writer in writers:
            if writer is None:
                continue
            writer.close()
            try:
                await writer.wait_closed()
            except Exception as exc:
                logger.debug("Error while closing LoRaHAM socket: %s", exc)

    # ------------------------------------------------------------------
    # Framing / airtime helpers
    # ------------------------------------------------------------------

    def _encode_frame(self, frame_type: int, payload: bytes) -> bytes:
        payload = bytes(payload)
        return struct.pack("<BH", frame_type, len(payload)) + payload

    async def _write_frame(self, frame_type: int, payload: bytes) -> None:
        writer = self._data_writer
        if writer is None:
            raise ConnectionError("LoRaHAM data socket is not connected")
        # No extra lock: send() is the only writer and already serialises the whole
        # TX transaction under _tx_lock.
        frame = self._encode_frame(frame_type, payload)
        writer.write(frame)
        # From here the bytes belong to the transport: a drain() that fails afterwards
        # cannot prove the frame did not reach the daemon, so send() treats it as
        # submitted (`unconfirmed` in the RF log), never as "nothing went out".
        self._frame_submitted = True
        await writer.drain()

    def _calculate_airtime_ms(self, payload_len: int) -> float:
        """LoRa packet airtime in milliseconds.

        Uses openHop's RadioLib-matched helper — the SAME formula the Dispatcher
        applies for its airtime maths — so the TX_RESULT timeout agrees with the
        rest of the process. The local Semtech-formula
        fallback exists only for openhop-less standalone use.
        """
        if calculate_lora_airtime_ms is not None:
            return calculate_lora_airtime_ms(
                payload_len,
                self.spreading_factor,
                self.bandwidth,
                self.coding_rate,
                preamble_symbols=self.preamble_length,
                crc_enabled=self.crc,
                low_dr_opt=self.ldro,
            )
        symbol_time = (2 ** self.spreading_factor) / self.bandwidth  # pragma: no cover
        low_data_rate = int(symbol_time >= 0.016 if self.ldro is None else self.ldro)
        crc_enabled = 1 if self.crc else 0
        payload_symbols = 8 + max(
            math.ceil(
                ((8 * payload_len) - (4 * self.spreading_factor) + 28 + (16 * crc_enabled))
                / (4 * (self.spreading_factor - (2 * low_data_rate)))
            ) * self.coding_rate,
            0,
        )
        return (self.preamble_length + 4.25 + payload_symbols) * symbol_time * 1000

    def get_radioconfig(self) -> tuple:
        """(freq_khz, bw_hz, sf, cr, txpower_dbm, txmaxpower_dbm)."""
        return (self.frequency // 1000, self.bandwidth, self.spreading_factor, self.coding_rate, self.txpower, self.txmaxpower)
