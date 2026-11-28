"""Per-stack daemon radio-parameter catalogue and view logic (pure, no I/O).

Per-stack daemon radio-parameter catalogue and view logic (pure, no I/O). Which params are app-owned vs operator-owned, when lhpc applies them and where the defaults come from is documented in `docs/stacks/daemon.md`; values are validated by `daemon_control` before any apply., after
the daemon is up and before the stack's own components start. radio parameters (MODE, FREQ, SF, BW, CR, CRC, LDRO, PREAMBLE, SYNC, POWER, TXMODE) — so those are marked
**app-owned**: lhpc still applies them, but the app overwrites them on connect (the panel greys
them only as a visual hint). The LBT/CAD tuning (OPERATOR_PARAMS) is operator-owned:
the app does not touch it, so it sticks.

Every value here is editable and persists per stack+band; the app-owned DEFAULTS are taken from
each app's ORIGINAL source (cross-checked against upstream) so lhpc's values match what the app
sets — see `docs/stacks/daemon.md`. Values are validated by `daemon_control` before any apply; this
module is data + selection only and performs no I/O.
"""

from __future__ import annotations

# Display groups (ordered, coherent: modulation → channel → framing → power; then TX → CAD).
# Every name is a valid daemon CONF key (see daemon_control).
RADIO_PARAMS = ("MODE", "FREQ", "SF", "BW", "CR", "CRC", "LDRO", "PREAMBLE", "SYNC", "POWER")
LBT_PARAMS = ("TXMODE", "TXQUEUE", "CADMONITOR", "CADRSSI", "CADWAIT", "CADIDLE",
              "CADTXAFTERTIMEOUT")
ALL_PARAMS = RADIO_PARAMS + LBT_PARAMS

# Operator-owned params: the client app never SETs these, so they are never greyed/overwritten.
OPERATOR_PARAMS = ("CADWAIT", "CADIDLE", "TXQUEUE", "CADMONITOR", "CADRSSI", "CADTXAFTERTIMEOUT")

# RADIO-POWER (his P4; plan audit B1): the stacks whose POWER the operator owns (the app takes LHPC's: never greyed),
# and of those the ones whose app puts its start-time POWER back on every frequency switch or reconnect, so a POWER
# change takes effect at their next start (Apply live leaves it out).
POWER_OWNED = frozenset({"chat", "kiss", "meshtastic"})
POWER_AT_START = frozenset({"kiss"})
# Reticulum on the daemon (plan reti v21 §1b R7, §1d RED-2): its interface is the one runtime applier — it sends the
# panel's values (rendered into its config section, `section_values`) at every (re)connect. So every row is
# operator-owned, takes effect at the radio's next (re)connect, and is Save-only: no LHPC SET, no Apply live.
SAVE_ONLY = frozenset({"reticulum"})
# Meshtastic on the daemon: its bridge is the one runtime applier of the radio rows (SET + read-back, from meshtasticd's
# preset), so LHPC applies only TXMODE and the OPERATOR_PARAMS at start, never the radio rows, and there is no Apply
# live. Its POWER is the bridge's TX ceiling (`{daemon:power}`, --max-power), read at the bridge's start, never SET.
APP_APPLIED = frozenset({"meshtastic"})


def start_sets(stack_id: str, applies: dict) -> dict:
    """The params of `applies` (its `_daemon_param_applies`) LHPC SETs at the start of `stack_id`: all of them, but for
    an APP_APPLIED stack TXMODE and the LBT rows only (its bridge SETs the radio rows; POWER is its ceiling)."""
    return applies if stack_id not in APP_APPLIED else {n: v for n, v in applies.items() if n in LBT_PARAMS}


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
    that admits the SET cannot drift apart — showing 0..20 beside a gate that refuses 0 is the
    defect this exists to prevent. `family` "" keeps the union. With the band's high-power
    switch saved on, the SX127x upper bound shown is 20 (the disjoint extra the switch unlocks);
    18 and 19 inside that span are still refused by the server gate, which the row's
    description says. A model's raised top (`power_top`, the Meshstick's 22) is shown only with the switch on.
    """
    if name == "POWER":
        from . import daemon_control
        lo, hi = daemon_control.int_range("POWER", family)
        hi = max(hi, power_top) if power_top is not None and high_power else hi   # Meshstick 21-22: its grant (1.5.0)
        if high_power:
            extra = daemon_control._POWER_EXTRA.get(family, frozenset())
            if extra:
                hi = max([hi, *extra])
        return (str(lo), str(hi))
    return NUMERIC_RANGE.get(name)
# SYNC is free text (hex or decimal byte).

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
    "chat":  {"*": dict(_LORAHAM)},
    "kiss":  {"*": dict(_LORAHAM)},
    "voice": {
        "433": {"TXMODE": "DIRECT", "FREQ": "434.700", "SF": "7", "BW": "125.0", "CR": "5",
                "CRC": "1", "LDRO": "AUTO", "PREAMBLE": "8", "SYNC": "0x12", "POWER": "17"},
    },
    "meshcom": {
        # Shared across bands (MeshCom firmware: LoRa, MANAGED, CRC on, ~28 ms single-CAD).
        "*": {"MODE": "LORA", "TXMODE": "MANAGED", "CRC": "1", "LDRO": "AUTO",
              "SYNC": "0x2B", "PREAMBLE": "8", "CADIDLE": "28"},
        # DACH MeshCom 433 (firmware region OE/UK): SF10 / BW125 / CR4:6.
        "433": {"FREQ": "433.175", "SF": "10", "BW": "125.0", "CR": "6", "POWER": "17"},
    },
    "meshcore": {
        # PREAMBLE 16 / POWER 14 are what every preset in the MeshCore host actually
        # applies on connect (eu_uk_long/medium/narrow all do). Declaring 8/20 made the daemon
        # start on a preamble and a power the app then overwrote — a mismatch.
        "868": {"TXMODE": "MANAGED", "FREQ": "869.618", "SF": "8", "BW": "62.5", "CR": "8",
                "CRC": "1", "LDRO": "AUTO", "PREAMBLE": "16", "SYNC": "0x12", "POWER": "14"},
    },
    # The daemon has no app overwriting it; its base config = the LoRaHAM amateur baseline
    # (the daemon boots with only FREQ set, so these give it a sane, editable starting radio
    # config). Never greyed. FREQ / CADWAIT / CADIDLE come from _BASE.
    "daemon": {"*": {"TXMODE": "MANAGED", "SF": "12", "BW": "125.0", "CR": "5",
                     "CRC": "1", "PREAMBLE": "8", "SYNC": "0x12", "POWER": "17"}},
    # The Reticulum profile (plan reti v21 §1b). No PREAMBLE: without a saved one the interface derives it (the RNode
    # preamble for the SF/BW with RNode framing, else 8). POWER = the band cap. 868 only: Reticulum runs on 868 only.
    # Meshtastic LongFast, as its bridge SETs it (firmware RadioInterface.cpp: the EU_433 / EU_868 regions, the preset's
    # SF11 / BW250 / CR5, preamble 16, sync 0x2B; the default slot's centre). POWER = the bridge's ceiling. Send after a
    # CAD timeout and a 1 s CAD wait: meshtasticd does not resend a frame the daemon refused (Meshtastic only).
    "meshtastic": {
        "*": {"MODE": "LORA", "TXMODE": "MANAGED", "SF": "11", "BW": "250.0", "CR": "5", "CRC": "1", "LDRO": "AUTO",
              "PREAMBLE": "16", "SYNC": "0x2B", "POWER": "17", "CADWAIT": "1000", "CADTXAFTERTIMEOUT": "1"},
        "433": {"FREQ": "433.875"},
        "868": {"FREQ": "869.525"},
    },
    "reticulum": {
        "*": {"MODE": "LORA", "TXMODE": "MANAGED", "SF": "8", "BW": "125.0", "CR": "5", "CRC": "1", "LDRO": "AUTO",
              "SYNC": "0x12", "TXQUEUE": "1", "CADIDLE": "50", "CADTXAFTERTIMEOUT": "0"},
        "868": {"FREQ": "868.500", "POWER": "14"},
    },
}

# The lowest txpower Reticulum's interface accepts (loraham-rns-interface section.py MIN_TXPOWER): a rendered POWER
# below it is refused, never raised.
RETICULUM_MIN_POWER = 2

# Stacks that talk to the daemon (get a panel). The `daemon` stack itself is handled per-radio
# (its base config, nothing greyed). A stack with a backend (meshtastic, reticulum) has its panel on `daemon` only.
CLIENT_STACKS = ("chat", "kiss", "voice", "meshcom", "meshcore", "reticulum", "meshtastic")

# A SAVE_ONLY panel's param -> its key in the interface's config section (the seam's spelling, loraham-rns-interface
# section.py). MODE is not rendered: Reticulum is LoRa only (its panel offers LORA alone).
SECTION_KEYS = {"FREQ": "frequency", "BW": "bandwidth", "SF": "spreadingfactor", "CR": "codingrate",
                "POWER": "txpower", "PREAMBLE": "preamble", "SYNC": "syncword", "CRC": "crc", "LDRO": "ldro",
                "TXMODE": "txmode", "TXQUEUE": "txqueue", "CADIDLE": "cadidle", "CADWAIT": "cadwait",
                "CADRSSI": "cadrssi", "CADMONITOR": "cadmonitor", "CADTXAFTERTIMEOUT": "cadtxaftertimeout"}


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


def _app_owned(stack_id: str, band: str, name: str) -> bool:
    """True when the client app SETs this param after start (so the panel greys it, and it is
    overwritten). The daemon has no app (never greyed); LBT timing is never app-owned; an APP_APPLIED app owns its
    radio rows only (LHPC applies its TXMODE)."""
    if (not is_client(stack_id) or stack_id in SAVE_ONLY or name in OPERATOR_PARAMS
            or (name == "POWER" and stack_id in POWER_OWNED)
            or (stack_id in APP_APPLIED and name not in RADIO_PARAMS)):
        return False
    per = STACK_DEFAULTS.get(stack_id, {})
    return any(name in per.get(key, {}) for key in (band, "*"))


def stack_view(stack_id: str, band: str, overrides: dict[str, str] | None = None,
               family: str = "", high_power: bool = False, power_default: int | None = None,
               power_top: int | None = None) -> list[dict]:
    """Grouped, ordered parameter rows for one stack+band. Every param is editable; `overrides`
    are persisted operator values. Each row: name, group, value (override or default), default,
    app_owned (greyed hint — still applied, but the app overwrites it), at_start (a POWER that takes effect at the
    stack's next start), desc.

    `family` ("sx127x" / "sx1262") narrows the POWER input to what the fitted chip accepts; ""
    shows the union of both."""
    overrides = overrides or {}
    rows: list[dict] = []
    for group, names in (("radio", RADIO_PARAMS), ("lbt", LBT_PARAMS)):
        for name in names:
            dv = default_value(stack_id, band, name, power_default)
            num = numeric_range(name, family, high_power, power_top)
            rows.append({"name": name, "group": group,
                         "value": overrides.get(name) or dv, "default": dv,
                         "app_owned": _app_owned(stack_id, band, name),
                         "at_start": (name == "POWER" and stack_id in POWER_AT_START) or stack_id in SAVE_ONLY,
                         "desc": PARAM_DESC.get(name, ""),
                         "choices": ["LORA"] if name == "MODE" and stack_id in SAVE_ONLY
                         else list(DROPDOWN_CHOICES.get(name, ())),
                         "num": {"min": num[0], "max": num[1]} if num else None})
    return rows


def section_values(rows) -> dict[str, str]:
    """{section key: value} of a SAVE_ONLY panel's `rows` (stack_view), in the interface's units: FREQ MHz -> Hz,
    BW kHz -> Hz, the rest as shown. A row without a value is left out (the interface's default)."""
    from decimal import Decimal
    out = {}
    for r in rows:
        key, value = SECTION_KEYS.get(r["name"]), str(r["value"]).strip()
        if key and value:
            scale = {"FREQ": 1_000_000, "BW": 1000}.get(r["name"])
            out[key] = str(int(Decimal(value) * scale)) if scale else value
    return out

