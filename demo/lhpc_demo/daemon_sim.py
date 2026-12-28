"""In-memory simulated LoRaHAM daemon telemetry for the demo — the one piece that makes the
console feel LIVE without a real radio or daemon process. Produces time-varying STATUS/STATS/
CHANNEL dicts, the RADIO reply (daemon 1.5.0) and a rolling RX/TX packet feed, in the shape the
real daemon's CONF socket returns (so the dashboard's live monitor renders it unchanged). No sockets, no processes."""
from __future__ import annotations

import math

_CALLS = ("XX0LAB", "XX1AAA", "XX3XYZ", "XX5FOO", "XX0RES", "XX4BAR", "XX7XYZ", "XX2BAZ")


_T0: list = []                          # the first reading (set once), held without `global`


def _elapsed() -> float:
    """Seconds since the daemon telemetry first started — counters/feed grow from here, so
    they read as small realistic numbers (not the Unix epoch)."""
    try:
        import time
        t = time.time()                          # Pyodide maps this to Date.now()
    except Exception:
        t = 0.0
    if not _T0:
        _T0.append(t)
    return max(0.0, t - _T0[0])


def _live_rssi(band: str) -> int:
    """A plausibly wandering live noise-floor RSSI in dBm (~ -106..-78), phase-shifted
    per band so 433 and 868 don't read identically."""
    e = _elapsed()
    ph = 0.0 if band == "433" else 1.7
    return int(-92 + 14 * math.sin(e / 4.0 + ph))


def status(band: str, rid: str = "", chipfamily: str = "", sets: dict | None = None) -> dict:
    """STATUS as a daemon answers it. With its radio (`rid`, `chipfamily` in the daemon's own spelling) it is a 1.5.0
    daemon: it names itself (ID), its chip (CHIPFAMILY), the high-power permission it runs with (HIGHPOWER=0, the
    default), its radio-error mode (RADIOERR=retry, a USB stick's default: LHPC asks `GET RADIO` only then) and its
    channel (FREQ/SF/POWER, the values `radio` reports, `sets` included)."""
    e = _elapsed()
    # TX active: mostly idle, a brief burst every ~11 s (matches the beacon cadence in feed()).
    tx_active = "1" if int(e) % 11 == 0 else "0"
    out = {"RADIO": "READY", "TXMODE": "MANAGED", "TX": tx_active, "TXRESULT": "OK",
           "TXQUEUE": "0", "CADMONITOR": "1", "CADRSSI": "-90", "CADTXAFTERTIMEOUT": "0",
           "CADWAIT": "1500", "CADIDLE": "28"}
    if rid:
        r = radio(band, sets)
        out.update({"HIGHPOWER": "0", "CHIPFAMILY": chipfamily, "ID": rid, "RADIOERR": "retry",
                    "FREQ": r["FREQ"], "SF": r["SF"], "POWER": r["POWER"]})
    return out


RADIO_KEYS = ("MODE", "FREQ", "SF", "BW", "CR", "PREAMBLE", "SYNC", "CRC", "LDRO", "POWER")


def radio(band: str, sets: dict | None = None) -> dict:
    """`GET RADIO` as a 1.5.0 daemon answers it, in its field order: the health and the ten radio params in effect,
    each the last acked SET (`sets`, in the daemon's print form) else the band default; in FSK "-" for
    LoRa's own, and for PREAMBLE and SYNC until they are set there."""
    d = {"MODE": "LORA", "FREQ": "433.775" if band == "433" else "868.1", "SF": "12", "BW": "125.0", "CR": "5", "PREAMBLE": "8",
         "SYNC": "0x12", "CRC": "1", "LDRO": "1" if band == "433" else "AUTO", "POWER": "17", **(sets or {})}
    if d["MODE"] == "FSK":
        d.update({"PREAMBLE": "-", "SYNC": "-", **sets, **dict.fromkeys(("SF", "BW", "CR", "CRC", "LDRO"), "-")})
    return {"RADIO": "READY", **{k: d[k] for k in RADIO_KEYS}}


def _decimal(v: str) -> str:
    """MHz / kHz as the daemon prints them, 1-6 places: 433.900 -> 433.9, 125 -> 125.0."""
    f = float(v)
    if not math.isfinite(f):
        raise ValueError(v)
    s = f"{f:.6f}".rstrip("0")
    return s + "0" if s.endswith(".") else s


def printed(key: str, value: str) -> str | None:
    """A radio param's SET value in the daemon's print form, or None for a key `radio` has not or a value the
    daemon would refuse (it then keeps the old one, and the read-back says so)."""
    try:
        if key in ("FREQ", "BW"):
            return _decimal(value)
        if key == "SYNC":
            return f"0x{int(value, 16 if value[:2].lower() == '0x' else 10):02X}"
        if key == "LDRO" or (key == "MODE" and value in ("LORA", "FSK")):
            return value.upper()
        return str(int(value)) if key in RADIO_KEYS else None
    except ValueError:
        return None


def channel(band: str) -> dict:
    e = _elapsed()
    # CAD state: idle most of the time, "DETECTED" briefly when a packet is inbound.
    cadstate = "DETECTED" if int(e) % 5 == 0 else "IDLE"
    # Last received packet RSSI — stronger than the noise floor, drifting on its own phase.
    pktrssi = int(-74 + 9 * math.sin(e / 3.3 + (0.0 if band == "433" else 0.9)))
    # No radio params: the real CHANNEL has none (they are in `radio`).
    return {"LIVERSSI": str(_live_rssi(band)), "CADSTATE": cadstate, "PACKETRSSI": str(pktrssi)}


def stats(band: str) -> dict:
    e = _elapsed()
    n = int(e)
    snr = round(6.0 + 3.0 * math.sin(e / 2.7), 1)
    rx = 128 + n // 2                             # a packet ~ every 2 s, from a small base
    txok = 24 + n // 7                            # a beacon ~ every 7 s
    txerr = n // 130                              # the rare failed transmit
    return {"RSSI": str(_live_rssi(band)), "SNR": str(snr), "RX": str(rx), "RXDROPS": "0",
            "TXOK": str(txok), "TXERR": str(txerr), "UPTIME": str(n)}


def feed(band: str, lines: int) -> list:
    """A rolling tail of RX/TX log lines (a new one ~ every 2 s), in the real daemon's
    `[RX<band>]` / `[TX<band>]` token format the feed filter expects."""
    n = max(1, min(lines, 60))
    base = int(_elapsed() // 2) + n              # grow from a small base so seq starts sane
    out = []
    for i in range(n):
        k = base - (n - 1 - i)
        if k < 0:
            continue
        if k % 5 == 0:
            out.append(f"[TX{band}] seq={k} DL0LAB-9>APDR16: !4812.34N/01623.45E# "
                       f"beacon  result=TXOK")
        else:
            call = _CALLS[k % len(_CALLS)]
            rssi = -92 + (k * 7) % 22
            out.append(f"[RX{band}] seq={k} RX_PACKET {call}>APRS "
                       f"rssi={rssi} snr={6 + k % 4}: msg #{k}")
    return out[-n:]
