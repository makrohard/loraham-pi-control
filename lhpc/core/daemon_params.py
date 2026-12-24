"""Per-stack daemon radio-parameter catalogue and view logic (pure, no I/O).

LHPC applies a stack's radio parameters (MODE, FREQ, SF, BW, CR, CRC, LDRO, PREAMBLE, SYNC, POWER, TXMODE) after
the daemon is up and before the stack's own components start. What a stack's own program or node sets itself
(`APP_SETS`) is greyed in its panel and never saved; every other row is the operator's and reaches the stack at its
start.

The defaults follow each app's own source. Ownership, apply time and defaults: `docs/stacks/daemon.md`. Values are
validated by `daemon_control` before any apply.
"""

from __future__ import annotations

import math
import re
from decimal import Decimal

# Display groups (ordered, coherent: modulation → channel → framing → power; then TX → CAD).
# Every name is a valid daemon CONF key (see daemon_control).
RADIO_PARAMS = ("MODE", "FREQ", "SF", "BW", "CR", "CRC", "LDRO", "PREAMBLE", "SYNC", "POWER")
LBT_PARAMS = ("TXMODE", "TXQUEUE", "CADMONITOR", "CADRSSI", "CADWAIT", "CADIDLE",
              "CADTXAFTERTIMEOUT")
ALL_PARAMS = RADIO_PARAMS + LBT_PARAMS

# What a stack's own program or node sets itself (MeshCom: its firmware and bridge; Meshtastic: its node's preset; Chat:
# the values fixed in its source; Reticulum: its interface, `reticulum_preamble`). Such a row is shown, greyed and
# read-only; a save leaves it out and clears one stored earlier.
_NODE = RADIO_PARAMS[:-1]
APP_SETS = {"meshcom": (*_NODE, "TXMODE", "TXQUEUE"), "meshtastic": _NODE, "meshcore": ("MODE", "TXMODE"), "kiss": ("MODE",),
            "chat": _NODE[2:], "reticulum": ("PREAMBLE",)}
# Where a stack's own config already holds such a row: that key is its one store, the panel shows and saves it.
OWN_KEYS = {"kiss": {"FREQ": "rx_freq"}, "chat": {"FREQ": "file_rx_freq"},
            "meshcore": {"FREQ": "file_frequency", "POWER": "file_txpower"},
            "voice": {n: f"file_{n.lower()}" for n in RADIO_PARAMS[1:]}}
# The panel's one FREQ is both directions; a split stays on the Config page.
TX_KEY = {"kiss": "tx_freq", "chat": "file_tx_freq"}
# The rows an app puts back to its start values (KISS: every frequency switch or reconnect; Chat: every message): on the
# app's own page they take effect at its next start (Apply live leaves them out), on the daemon's page POWER alone.
AT_START = {"kiss": RADIO_PARAMS, "chat": ("FREQ",)}
# {stack: (the rows it puts back while it runs, when)}. At every connect to the daemon Reticulum's interface sends the
# values it started with, MeshCom's and Meshtastic's bridges the node's present settings; Reticulum and Meshtastic also
# whenever the radio is READY again. MeshCore's radio driver sends its radio values only to a daemon that has not taken
# them yet, TXMODE and TXRESULT at every connect.
_CONNECTS, _REPLUG = "when it connects to the radio again", ", for example after a USB replug"
PUT_BACK = {"kiss": (RADIO_PARAMS, "at a frequency switch or reconnect"),
            "chat": (("FREQ", *APP_SETS["chat"]), "at its next message"),
            "meshcom": ((*RADIO_PARAMS, "TXMODE", "TXQUEUE"), _CONNECTS),
            "meshcore": (("TXMODE", "TXRESULT"), _CONNECTS), "reticulum": (ALL_PARAMS, _CONNECTS + _REPLUG),
            "meshtastic": (RADIO_PARAMS, _CONNECTS + _REPLUG)}
# How a POWER set live is kept there; for Meshtastic, which one counts.
KEEP_POWER = {"meshcom": "To keep a POWER, stop MeshCom, save it in MeshCom's Settings, then start MeshCom.",
              "reticulum": "To keep a POWER, at most 14 dBm, apply it here, press Save Reticulum, "
                           "then restart Reticulum.",
              "meshtastic": "Meshtastic's POWER is the TX power set in the node (0: the highest allowed), at most the "
                            "saved POWER and the region's limit; below the radio's minimum it does not transmit "
                            "and sends no POWER."}
# Reticulum on the daemon: its interface is the one runtime applier — it sends the
# panel's values (rendered into its config section, `section_values`) at every (re)connect. So every row but PREAMBLE
# (APP_SETS) is operator-owned, takes effect at the radio's next (re)connect, and is Save-only: no LHPC SET, no Apply live.
SAVE_ONLY = frozenset({"reticulum"})
# Meshtastic on the daemon: its bridge is the one runtime applier of the radio rows (SET + read-back, from meshtasticd's
# preset), so LHPC applies only TXMODE and the LBT rows at start, never the radio rows, and there is no Apply
# live. Its POWER is the bridge's TX ceiling (`{daemon:power}`, --max-power), read at the bridge's start, never SET.
APP_APPLIED = frozenset({"meshtastic"})
# The TX power ceiling Meshtastic's bridge takes (loraham-meshtastic-bridge radio.py check_max_power): with another one it
# does not start. Its panel offers these, or less where the radio allows less (`power_limits`).
BRIDGE_POWER = {"meshtastic": (1, 17)}
# The apps that do not send their radio values when they connect to a daemon started anew: Chat sends some at its next
# message, never its POWER, Voice sends them at its own start.
SILENT = frozenset({"chat", "voice"})


def start_sets(stack_id: str, applies: dict, running: bool = False) -> dict:
    """The params of `applies` (its `_daemon_param_applies`) LHPC SETs at the start of `stack_id`: all of them, but for
    an APP_APPLIED stack TXMODE and the LBT rows only (its bridge SETs the radio rows; POWER is its ceiling).
    `running`: the stack runs, and its daemon was started anew. It gets the radio rows from the app then, but for a
    SILENT one: a SET of LHPC could come after the app's and replace what the app sent."""
    if stack_id in APP_APPLIED or (running and stack_id not in SILENT):
        return {n: v for n, v in applies.items() if n in LBT_PARAMS}
    return applies


def running_client(clients: list, stack_id: str) -> tuple:
    """(stack, what the start of `stack_id` says) of a daemon started anew under the running `clients` of its band: the one
    known to be on its radio (`voice@r2`). A client without its radio may be on another one, so with none or more than one
    known it stays `stack_id`: the daemon, as a stack is refused beside such a client ("must be stopped first")."""
    sure = [d for d in clients if "@" in d]
    if len(sure) == 1:
        return sure[0].partition("@")[0], f" in use by {sure[0]} — daemon started with its settings"
    return stack_id, f": no radio values sent, as {', '.join(clients)} may use it — restart the stack"


def put_back_line(stack_id: str, name: str) -> str:
    """What the daemon's page and its one-value Apply of `name` say while `stack_id` runs and puts its own value back, ""
    when it does not."""
    rows, when = PUT_BACK.get(stack_id, ((), ""))
    if name not in rows:
        return ""
    keep = KEEP_POWER.get(stack_id, "") if name == "POWER" else ""
    return f"{LABELS[stack_id]} puts its own {name} back {when}. {keep}".rstrip()


def apply_live_refusal(stack_id: str) -> str:
    """Why `stack_id`'s daemon parameters have no Apply live ("" when they have one), after "<instance>'s daemon
    parameters "."""
    if stack_id in SAVE_ONLY:
        return ("apply at Save: a radio joined to the Reticulum node reloads them at once, the node's own radio at the "
                "node's restart")
    if stack_id in APP_APPLIED:
        return "apply at its next start: its bridge sets the radio, LHPC sends TXMODE and the LBT rows once before it"
    return ""

# Params rendered as a dropdown (fixed enum or small discrete range). Must match daemon_control.
DROPDOWN_CHOICES = {
    "MODE": ("LORA", "FSK"),
    "SF": ("7", "8", "9", "10", "11", "12"),
    "BW": ("7.8", "10.4", "15.6", "20.8", "31.25", "41.7", "62.5", "125.0", "250.0", "500.0"),
    "CR": ("5", "6", "7", "8"),
    "CRC": ("0", "1"),
    "LDRO": ("AUTO", "0", "1"),
    "TXMODE": ("MANAGED", "DIRECT"),
    "TXQUEUE": ("0", "1"),
    "CADMONITOR": ("0", "1"),
    "CADTXAFTERTIMEOUT": ("0", "1"),
}

# Params rendered as a bounded number input (min, max). Server-side validation is authoritative
# (daemon_control.validate_set); these bounds are a client-side convenience only.
#
# POWER is the exception that must not be read from this table directly: its range depends on the
# chip fitted (SX127x 2..17, SX1262 0..20), so `numeric_range()` below resolves it per family.
# The value here is the union, for a caller that does not know the family.
NUMERIC_RANGE = {
    "FREQ": ("150", "960"),        # MHz (decimal)
    "PREAMBLE": ("6", "65535"),
    "POWER": ("0", "22"),
    "CADRSSI": ("-130", "0"),
    "CADWAIT": ("50", "5000"),
    "CADIDLE": ("0", "2000"),
}


def numeric_range(name: str, family: str = "",
                  high_power: bool = False, power_top: int | None = None) -> tuple[str, str] | None:
    """Bounds for a numeric param, narrowed to the chip family where the chip matters.

    Delegates POWER to `daemon_control.int_range` so the input the operator sees and the gate
    that admits the SET cannot drift apart. `family` "" keeps the union. With the band's high-power
    switch saved on, the SX127x upper bound shown is 20 (the disjoint extra the switch unlocks);
    18 and 19 inside that span are still refused by the server gate, which the row's
    description says. A model's raised top (`power_top`, the Meshstick's 22) is shown only with the switch on.
    """
    if name == "POWER":
        from . import daemon_control
        lo, hi = daemon_control.int_range("POWER", family)
        hi = max(hi, power_top) if power_top is not None and high_power else hi   # Meshstick 21-22: its grant
        if high_power:
            extra = daemon_control._POWER_EXTRA.get(family, frozenset())
            if extra:
                hi = max([hi, *extra])
        return (str(lo), str(hi))
    return NUMERIC_RANGE.get(name)


def power_limits(stack_id: str, family: str = "") -> tuple[int, int] | None:
    """(lowest, highest) POWER of a BRIDGE_POWER stack on a radio of chip `family`: what its bridge and the chip both
    take. None for any other stack."""
    if stack_id not in BRIDGE_POWER:
        return None
    from . import daemon_control
    (lo, hi), (chip_lo, chip_hi) = BRIDGE_POWER[stack_id], daemon_control.int_range("POWER", family)
    return max(lo, chip_lo), min(hi, chip_hi)


# Short per-field help shown next to each input.
PARAM_DESC = {
    "MODE": "Modulation — LoRa (FSK switches off LoRa and breaks the stacks).",
    "FREQ": "Centre frequency, MHz.",
    "SF": "Spreading factor 7–12 (higher = longer range, slower).",
    "BW": "Bandwidth, kHz.",
    "CR": "Coding rate 4/x, 5–8 (higher = more error correction).",
    "CRC": "Payload CRC: on (1) / off (0).",
    "LDRO": "Low-data-rate optimize: 0 / 1 / AUTO.",
    "PREAMBLE": "Preamble length, symbols.",
    "SYNC": "LoRa sync word / network id, e.g. 0x12.",
    "POWER": ("TX power, dBm (the chip's setting). SX127x: 2–17, or exactly 20 with the band's "
              "high-power switch on — 18 and 19 are refused by the daemon. SX1262: 0–20 (Meshstick: 21–22 with "
              "its high-power switch on)."),
    "TXMODE": "MANAGED = listen-before-talk; DIRECT = transmit immediately.",
    "TXQUEUE": "Queue outgoing frames instead of dropping when busy: 0 / 1.",
    "CADMONITOR": "Continuous channel-activity monitor: 0 / 1.",
    "CADRSSI": "Channel-busy RSSI threshold, dBm (-130..0).",
    "CADWAIT": "Longest listen-before-talk wait, ms.",
    "CADIDLE": "Confirmed channel-idle window before TX, ms.",
    "CADTXAFTERTIMEOUT": "Transmit anyway after a CAD/LBT timeout: 0 / 1.",
}

# The daemon's settings LHPC keeps no value for: the last rows of the daemon's own page, with the one-value Apply alone.
LIVE_ONLY = {
    "TXRESULT": "Report the result of every transmission to the data clients: 0 / 1. Not saved.",
    "GETRSSI": "Stream the live RSSI to the config socket's clients: 0 / 1. Not saved.",
    "CADPOLL": "Time between two channel checks, ms. Not saved.",
}

# Daemon base defaults for params no client forces. Band-specific under "433"/"868";
# band-independent under "_". Values match the daemon's own boot defaults.
_BASE = {
    "433": {"FREQ": "433.175"},
    "868": {"FREQ": "869.525"},
    "_": {"MODE": "LORA", "LDRO": "AUTO", "CADWAIT": "1500", "CADIDLE": "250",
          "TXQUEUE": "1", "CADMONITOR": "0", "CADRSSI": "-90", "CADTXAFTERTIMEOUT": "0"},
}

# The LoRaHAM amateur profile chat/kiss both SET (band-independent).
_LORAHAM = {"TXMODE": "MANAGED", "SF": "12", "BW": "125.0", "CR": "5",
            "CRC": "1", "LDRO": "AUTO", "PREAMBLE": "8", "SYNC": "0x12", "POWER": "17"}

# Per-stack, per-band values the app SETs (from each app's source). "*" = any band.
STACK_DEFAULTS: dict[str, dict[str, dict[str, str]]] = {
    "chat":  {"*": dict(_LORAHAM), "433": {"FREQ": "433.775"}},
    "kiss":  {"*": dict(_LORAHAM), "433": {"FREQ": "433.775"}},
    "voice": {
        "433": {"TXMODE": "DIRECT", "FREQ": "434.700", "SF": "7", "BW": "125.0", "CR": "5",
                "CRC": "1", "LDRO": "AUTO", "PREAMBLE": "8", "SYNC": "0x12", "POWER": "17"},
    },
    "meshcom": {
        # Shared across bands (MeshCom firmware: LoRa, MANAGED, CRC on, ~28 ms single-CAD).
        "*": {"MODE": "LORA", "TXMODE": "MANAGED", "TXQUEUE": "1", "CRC": "1", "LDRO": "0",
              "SYNC": "0x2B", "PREAMBLE": "8", "CADIDLE": "28"},
        # The firmware's default country (EU8): SF11 / BW250 / CR4:6.
        "433": {"FREQ": "433.175", "SF": "11", "BW": "250.0", "CR": "6", "POWER": "17"},
    },
    "meshcore": {
        # PREAMBLE 16 / POWER 14: what every preset in the MeshCore host applies on connect
        # (eu_uk_long/medium/narrow), so the daemon starts on the values the app then sets.
        "868": {"TXMODE": "MANAGED", "FREQ": "869.618", "SF": "8", "BW": "62.5", "CR": "8",
                "CRC": "1", "LDRO": "0", "PREAMBLE": "16", "SYNC": "0x12", "POWER": "14"},
    },
    # The daemon has no app overwriting it; its base config = the LoRaHAM amateur baseline
    # (the daemon boots with only FREQ set, so these give it a sane, editable starting radio
    # config). Never greyed. FREQ / CADWAIT / CADIDLE come from _BASE.
    "daemon": {"*": {"TXMODE": "MANAGED", "SF": "12", "BW": "125.0", "CR": "5",
                     "CRC": "1", "PREAMBLE": "8", "SYNC": "0x12", "POWER": "17"}},
    # Meshtastic LongFast, as its bridge SETs it (firmware RadioInterface.cpp: the EU_433 / EU_868 regions, the preset's
    # SF11 / BW250 / CR5, preamble 16, sync 0x2B; the default slot's centre). POWER = the bridge's ceiling. Send after a
    # CAD timeout and a 1 s CAD wait: meshtasticd does not resend a frame the daemon refused (Meshtastic only).
    "meshtastic": {
        "*": {"MODE": "LORA", "TXMODE": "MANAGED", "SF": "11", "BW": "250.0", "CR": "5", "CRC": "1", "LDRO": "AUTO",
              "PREAMBLE": "16", "SYNC": "0x2B", "POWER": "17", "CADWAIT": "1000", "CADTXAFTERTIMEOUT": "1"},
        "433": {"FREQ": "433.875"},
        "868": {"FREQ": "869.525"},
    },
    # The Reticulum profile. No PREAMBLE: the interface derives it (`reticulum_preamble`). POWER = the band cap. 868 only:
    # Reticulum runs on 868 only.
    "reticulum": {
        "*": {"MODE": "LORA", "TXMODE": "MANAGED", "SF": "8", "BW": "125.0", "CR": "5", "CRC": "1", "LDRO": "AUTO",
              "SYNC": "0x12", "TXQUEUE": "1", "CADIDLE": "50", "CADTXAFTERTIMEOUT": "0"},
        "868": {"FREQ": "868.500", "POWER": "14"},
    },
}

# What each MeshCore RF preset changes against the defaults above (the host's RF_PRESETS; a test keeps them equal).
MESHCORE_PRESETS = {"eu_uk_narrow": {},
                    "eu_uk_medium": {"FREQ": "869.525", "SF": "10", "BW": "250.0", "CR": "5"},
                    "eu_uk_long": {"FREQ": "869.525", "SF": "11", "BW": "250.0", "CR": "5"}}

# The lowest txpower Reticulum's interface accepts (loraham-rns-interface section.py MIN_TXPOWER): a rendered POWER
# below it is refused, never raised.
RETICULUM_MIN_POWER = 2

# Stacks that talk to the daemon (get a panel). The `daemon` stack itself is handled per-radio
# (its base config, nothing greyed). A stack with a backend (meshtastic, reticulum, meshcore) has its panel on `daemon` only.
CLIENT_STACKS = ("chat", "kiss", "voice", "meshcom", "meshcore", "reticulum", "meshtastic")
# Their short names on the pages.
LABELS = {"chat": "Chat", "kiss": "KISS", "voice": "Voice", "meshcom": "MeshCom", "meshcore": "MeshCore",
          "reticulum": "Reticulum", "meshtastic": "Meshtastic"}

# A SAVE_ONLY panel's param -> its key in the interface's config section (the seam's spelling, loraham-rns-interface
# section.py). MODE is not rendered: Reticulum is LoRa only (its panel offers LORA alone).
SECTION_KEYS = {"FREQ": "frequency", "BW": "bandwidth", "SF": "spreadingfactor", "CR": "codingrate",
                "POWER": "txpower", "PREAMBLE": "preamble", "SYNC": "syncword", "CRC": "crc", "LDRO": "ldro",
                "TXMODE": "txmode", "TXQUEUE": "txqueue", "CADIDLE": "cadidle", "CADWAIT": "cadwait",
                "CADRSSI": "cadrssi", "CADMONITOR": "cadmonitor", "CADTXAFTERTIMEOUT": "cadtxaftertimeout"}


def own_value(stack_id: str, name: str, value: str, store: bool = False) -> str:
    """Panel value <-> the stack's own spelling: MeshCore keeps FREQ in Hz, Voice writes LDRO AUTO as 2."""
    if stack_id == "meshcore" and name == "FREQ" and value:
        return f"{(Decimal(value) * 1_000_000).normalize():f}" if store else re.sub(r"(\.\d{3}\d*?)0+$", r"\1", f"{int(value) / 1_000_000:.6f}")
    if stack_id == "voice" and name == "LDRO":
        return {"AUTO": "2"}.get(value, value) if store else {"2": "AUTO"}.get(value, value)
    return value


def setter(stack_id: str) -> str:
    """Who sets `stack_id`'s greyed rows (APP_SETS), as its panel and a refused save name it."""
    return LABELS[stack_id] + ("'s node" if stack_id in ("meshcom", "meshtastic") else "")


RETICULUM_PREAMBLE_DESC = "Preamble length, symbols: from SF and BW with RNode framing, else 8."


def reticulum_preamble(sf: str, bw: str, framing: bool) -> str:
    """The PREAMBLE Reticulum's interface uses for SF and BW (kHz): with RNode framing the RNode firmware's, 24 ms in symbols
    and at least 18 (loraham-rns-interface framing.py `rnode_preamble`; for SF 7-12 and BW up to 500 kHz CR changes
    nothing), else 8. For the panel and a live SET: at its start the interface calculates its own."""
    return str(max(18, math.ceil(24 * float(bw) / 2 ** int(sf)))) if framing else "8"


def is_client(stack_id: str) -> bool:
    return stack_id in CLIENT_STACKS


def default_value(stack_id: str, band: str, name: str, power_default: int | None = None) -> str:
    """The value the app will set (or the daemon base) for `name` on `band` — the displayed
    default. Empty string when nothing defines it. A POWER default is at most the radio's model default
    (`power_default`: USB 14, SPI 17), the lower of the two."""
    per = STACK_DEFAULTS.get(stack_id, {})
    for key in (band, "*"):
        if name in per.get(key, {}):
            v = per[key][name]
            return str(min(int(v), power_default)) if name == "POWER" and power_default is not None else v
    if name in _BASE.get(band, {}):
        return _BASE[band][name]
    return _BASE["_"].get(name, "")


def stack_view(stack_id: str, band: str, overrides: dict[str, str] | None = None,
               family: str = "", high_power: bool = False, power_default: int | None = None,
               power_top: int | None = None) -> list[dict]:
    """Grouped, ordered parameter rows for one stack+band; `overrides` are persisted operator values. Each row: name,
    group, value (override or default), default, app_owned (APP_SETS: greyed, read-only), at_start (a value that takes
    effect at the stack's next start), desc.

    `family` ("sx127x" / "sx1262") narrows the POWER input to what the fitted chip accepts; ""
    shows the union of both."""
    overrides = overrides or {}
    rows: list[dict] = []
    for group, names in (("radio", RADIO_PARAMS), ("lbt", LBT_PARAMS)):
        for name in names:
            dv = default_value(stack_id, band, name, power_default)
            num = numeric_range(name, family, high_power, power_top)
            desc, limits = PARAM_DESC.get(name, ""), power_limits(stack_id, family) if name == "POWER" else None
            if limits:
                num = (str(limits[0]), str(limits[1]))
                desc = f"The highest TX power {setter(stack_id)} can use, dBm: {num[0]}–{num[1]} on this radio."
            rows.append({"name": name, "group": group,
                         "value": overrides.get(name) or dv, "default": dv,
                         "app_owned": name in APP_SETS.get(stack_id, ()),
                         "at_start": name in AT_START.get(stack_id, ()) or stack_id in SAVE_ONLY,
                         "desc": desc,
                         "choices": ["LORA"] if name == "MODE" and stack_id in SAVE_ONLY
                         else list(DROPDOWN_CHOICES.get(name, ())),
                         "num": {"min": num[0], "max": num[1]} if num else None})
    return rows


def section_values(rows, raw: bool = False) -> dict[str, str]:
    """{section key: value} of a panel's `rows` (stack_view): FREQ MHz -> Hz and BW kHz -> Hz (`raw`: as shown), the
    rest as shown. A row without a value is left out (the interface's default)."""
    from decimal import Decimal
    out = {}
    for r in rows:
        key, value = SECTION_KEYS.get(r["name"]), str(r["value"]).strip()
        if key and value:
            scale = None if raw else {"FREQ": 1_000_000, "BW": 1000}.get(r["name"])
            out[key] = str(int(Decimal(value) * scale)) if scale else value
    return out

