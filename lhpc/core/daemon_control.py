"""Daemon CONF-socket monitoring and live settings.

Read side, and NOT all of it is free. `GET STATUS` and `GET STATS` are pure register/counter
reads and never touch the radio. **`GET CHANNEL` runs a CAD scan**: it takes the radio mutex, puts
the chip into CAD and re-arms RX afterwards, so it DESTROYS any frame in flight. A periodic caller
therefore costs reception — measured at 54 % delivery against 100 % at SF12/BW125 when the console
polled it every 3 s. `GET CHANNEL NOSCAN` (daemon >= 1.1.0) answers the same line without the scan
and is what every periodic caller must use; the scanning form is reserved for a deliberate,
operator-invoked measurement.

Write side (mutating): a STRICT whitelist of `SET <key>=<value>` commands applied
to the CONF socket. TX mode, CAD/LBT parameters, result/queue flags and the radio params are allowed. Enabling a TX-capable mode does not itself transmit — TX
still only happens when a client sends data — but SET is treated as a mutating
action: the web layer requires POST + CSRF + confirmation before calling it.


"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from . import known_bands
from .probes import System

_READ_TIMEOUT = 1.0
_MAX = 4096
_MAX_LINE = 1024        # max bytes in the parsed first status line
_MAX_TOKENS = 64        # max KEY=VALUE tokens parsed from a status line
_MAX_TOKEN_LEN = 128    # max bytes in a single KEY=VALUE token
_KEY_RE = re.compile(r"[A-Za-z0-9_]+")        # daemon CONF key grammar

# Live SET keys the daemon (hardening build) accepts on the CONF socket, verified
# against config_dispatch.h (TX/CAD monitoring) + config_validate.cpp/config_apply.cpp
# (radio params). NO raw passthrough.
#
# The daemon DOES reply to every command line -- `config_dispatch_reply()` writes exactly one
# newline-terminated "OK" or "ERR ..." per line, and has since before 2a0db88; `docs/conf-protocol.md`
# states it as the contract. The echo is a different thing: STATUS echoes only FREQ/SF/POWER (daemon
# 1.3.0, "-" = the band default), and only `GET RADIO` (daemon 1.5.0) echoes all nine radio params
# with the values in effect; see `read_radio` and `_RADIO_VERIFY` below.
_ALLOWED_SET: dict[str, set[str]] = {
    # TX / CAD monitoring (config_dispatch)
    "TXMODE": {"MANAGED", "DIRECT"},
    "TXRESULT": {"0", "1"},
    "TXQUEUE": {"0", "1"},
    "CADMONITOR": {"0", "1"},
    "CADTXAFTERTIMEOUT": {"0", "1"},
    # Radio parameters (config_apply)
    "MODE": {"LORA", "FSK"},
    "CRC": {"0", "1"},
    "LDRO": {"0", "1", "AUTO"},
    "GETRSSI": {"0", "1"},
    "BW": {"7.8", "10.4", "15.6", "20.8", "31.25", "41.7", "62.5",
           "125.0", "250.0", "500.0"},
}
# Numeric SET keys with an inclusive integer range.
_ALLOWED_SET_INT: dict[str, tuple[int, int]] = {
    "CADRSSI": (-130, 0),
    "CADWAIT": (50, 5000),
    "CADIDLE": (0, 2000),
    "CADPOLL": (10, 500),
    "POWER": (0, 22),          # union of every model: both chip families and the Meshstick's 22; see _POWER_RANGE
    "SF": (7, 12),
    "CR": (5, 8),
    "PREAMBLE": (6, 65535),
}

# POWER is the one key whose accepted range depends on the chip. Daemon 1.0.0
# (`config_policy.cpp:92`, `config_policy_power_valid_family`) enforces:
#
#   SX127x   2..17   below 2 RadioLib drives the RFO pin instead of PA_BOOST -- a different
#                    output path, and not the one the antenna is on, so POWER=0 meant
#                    "transmit into an unconnected pin" while reporting success. RadioLib
#                    itself rejects 18 and 19; 20 is declined because its +20 dBm path carries
#                    a duty-cycle contract the daemon does not enforce.
#   SX1262   0..20   unchanged.
#
# The entry in _ALLOWED_SET_INT stays the UNION so that a caller who does not know the family
# still admits everything the daemon might accept, and the daemon -- which knows its own
# hardware -- issues the refusal. A caller that DOES know the family gets the real answer here,
# before a doomed SET reaches the socket.
_POWER_RANGE: dict[str, tuple[int, int]] = {
    "sx127x": (2, 17),
    "sx1262": (0, 20),
}

# Daemon 1.2.0: exactly 20 joins the SX127x set when the process was started with `--high-power`
# (the datasheet's restricted +20 dBm mode; 18 and 19 stay refused — the pinned RadioLib API admits
# 2..17 and exactly 20). The contiguous range above is unchanged; this is the disjoint extra the
# permission unlocks, so a caller that holds the permission admits `_POWER_RANGE | _POWER_EXTRA`
# and one that does not admits `_POWER_RANGE` alone.
_POWER_EXTRA: dict[str, frozenset] = {
    "sx127x": frozenset({20}),
}

# Daemon 1.3.0 `--ocp MA`: the PA over-current limits each chip can represent (the daemon refuses
# anything else, nothing is rounded). SX127x 0 = protection off.
OCP_LEGAL_TEXT = {"sx127x": "0 (off), 45..120 in steps of 5, 130..240 in steps of 10",
                  "sx1262": "5..140 in steps of 5"}


def ocp_ma(value) -> int | None:
    """The mA a saved or typed `--ocp` value names: a canonical decimal (ASCII digits only, no leading
    zero, no sign or space, at most 3 digits: the largest legal value is 240), else None.
    `str.isdigit` alone admits "²", which `int` refuses; a very long string makes `int` raise too."""
    if not (isinstance(value, str) and 0 < len(value) <= 3 and value.isascii() and value.isdigit()):
        return None
    return int(value) if str(int(value)) == value else None


def ocp_valid(ma: int, family: str = "") -> bool:
    """Whether `ma` is a `--ocp` value the family's chip can represent; "" = either family's."""
    sx1262 = 5 <= ma <= 140 and ma % 5 == 0
    sx127x = ma == 0 or (45 <= ma <= 120 and ma % 5 == 0) or (130 <= ma <= 240 and ma % 10 == 0)
    return {"sx127x": sx127x, "sx1262": sx1262}.get(family, sx127x or sx1262)


# The daemon's own spelling of its chip family in `STATUS CHIPFAMILY=` (daemon 1.2.0,
# `daemon_chip_family_name()`), normalised to the family keys used here.
_STATUS_FAMILY = {"SX127X": "sx127x", "SX1262": "sx1262"}


@dataclass
class DaemonView:
    band: str
    reachable: bool
    status: dict[str, str] = field(default_factory=dict)
    stats: dict[str, str] = field(default_factory=dict)
    channel: dict[str, str] = field(default_factory=dict)
    error: str = ""

    @property
    def radio_state(self) -> str:
        """The daemon-reported RADIO state (READY/FAILED/UNINITIALIZED), upper-cased;
        "" when unreachable or the daemon did not report RADIO."""
        return self.status.get("RADIO", "").upper() if self.reachable else ""

    @property
    def ready(self) -> bool:
        """True ONLY when the band is reachable AND the daemon reports RADIO=READY.
        A reachable daemon reporting RADIO=FAILED or RADIO=UNINITIALIZED is NOT ready:
        it never serves a usable radio band and never permits a dependent launch.
        (A valid CONF response alone is `reachable`, not `ready`.)"""
        return self.reachable and self.radio_state == "READY"


# The daemon serves exactly the known bands (known_bands.ALL); only they have a CONF socket. Validated at
# every public boundary so a caller can never make us build an arbitrary socket path.


class InvalidBand(ValueError):
    """Raised when a band is not one the daemon serves (never build a path from it)."""


def _prefer_run_socket(run: str, tmp: str) -> str:
    """The daemon serves its sockets under /run/loraham (systemd) or /tmp (direct/user start via
    LORAHAM_SOCKET_DIR). Prefer /run/loraham when the socket EXISTS there, else the /tmp fallback —
    mirrors the daemon's clients (lorachat) so lhpc connects to whichever the running daemon
    actually created. A local stat only; no network/subprocess."""
    import os
    import stat as _stat
    try:
        return run if _stat.S_ISSOCK(os.stat(run).st_mode) else tmp
    except OSError:
        return tmp


_RID = re.compile(r"r[1-9][0-9]?")


# radio_start.socket_key's "" (ledger L27): a hardware list exists and does not name one radio for the band.
NO_SOCKET = "no daemon socket: the hardware list names no one radio for this band"


def _valid_key(key) -> bool:
    """A daemon key: a band 433/868 (a 0.13.x daemon) or a radio id r1..r99 (stage L5), as conf_socket takes."""
    return known_bands.is_known(key) or (isinstance(key, str) and _RID.fullmatch(key) is not None)


def conf_socket(band: str) -> str:
    """The daemon CONF socket path for a VALIDATED key: a radio id r1..r99 (stage L5: that radio's own
    `loraconf-<rid>.sock`, W3-1) or a band 433/868 (a 0.13.x daemon's `loraconf<band>.sock`, which is never
    read as any radio's socket, W3-6). Any other key is refused, so a direct caller can never construct an
    arbitrary path. Each path prefers /run/loraham, else /tmp (W3-3)."""
    if isinstance(band, str) and _RID.fullmatch(band):
        return _prefer_run_socket(f"/run/loraham/loraconf-{band}.sock", f"/tmp/loraconf-{band}.sock")
    if not known_bands.is_known(band):
        raise InvalidBand(f"invalid band {band!r} (allowed: {', '.join(known_bands.ALL)}, or a radio id r1..r99)")
    return _prefer_run_socket(f"/run/loraham/loraconf{band}.sock", f"/tmp/loraconf{band}.sock")


# The daemon's frequency validation is `parse_float_exact() && f > 0` and it delegates
# the MHz range to `radio.setFrequency()`, i.e. the SX126x hardware domain that RadioLib
# enforces (150–960 MHz). We mirror BOTH: a strict finite positive decimal (no exponent,
# NaN, inf, or embedded whitespace) inside that hardware domain.
_FREQ_MIN_MHZ = 150.0
_FREQ_MAX_MHZ = 960.0
_FREQ_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")  # ASCII decimal MHz only — \d would match Unicode digits
_INT_RE = re.compile(r"[+-]?[0-9]+")  # ASCII decimal only — int() also takes "1_0", " 5", Unicode digits


def _query(system: System, band: str, command: bytes, prefix: str) -> dict[str, str]:
    """Read one bounded status line from the daemon CONF socket and parse it with
    `parse_conf_reply` — a hostile/garbled daemon socket can never make us parse an
    unbounded reply or hang."""
    return parse_conf_reply(
        system.unix.request(conf_socket(band), command, _READ_TIMEOUT, _MAX), prefix)


def parse_conf_reply(raw: bytes, prefix: str) -> dict[str, str]:
    """THE bounded CONF parser (every read of a daemon CONF reply goes through it): the
    `KEY=VALUE` tokens of the first line after the exact `prefix` token. Fail-closed (return
    {}) on a reply that reached the `_MAX` read cap, or an over-long, over-tokenized or
    malformed one."""
    if len(raw) >= _MAX:                    # hit the read cap -> oversized, untrusted
        return {}
    first = raw.split(b"\n", 1)[0]
    if len(first) > _MAX_LINE:              # first line implausibly long -> reject
        return {}
    line = re.sub(r"\x1b\[[0-9;]*m", "", first.decode("ascii", "replace")).strip()
    parts = line.split()
    # STRICT: the FIRST token must EQUAL the expected prefix exactly (a "STATUSX"
    # prefix or any other framing is rejected — never a startswith() match).
    if not parts or parts[0] != prefix:
        return {}
    toks = parts[1:]
    if len(toks) > _MAX_TOKENS:             # too many tokens -> reject
        return {}
    out: dict[str, str] = {}
    for tok in toks:
        if len(tok) > _MAX_TOKEN_LEN:       # a single token implausibly long -> reject all
            return {}
        k, sep, v = tok.partition("=")
        # STRICT: every remaining token must be a well-formed, non-empty KEY=VALUE —
        # a bare/malformed token, an empty key/value, an illegal key, or a control
        # character in the value makes the WHOLE response invalid (fail closed). A
        # duplicate key is rejected (a well-formed daemon never repeats a key).
        if (not sep or not _KEY_RE.fullmatch(k) or not v
                or any(ord(c) < 32 for c in v) or k in out):
            return {}
        out[k] = v
    return out


def read_socket_line(system: System, band: str, command: bytes = b"GET STATUS\n") -> str:
    """One RAW, bounded, sanitised line from the daemon CONF socket — for the live 'View Socket'
    monitor. READ-ONLY (a `GET ` command only) and FAIL-CLOSED: returns '' on an invalid band, a
    transport error, an empty/oversized reply, or an over-long first line, so a hostile or garbled
    socket can never make us return unbounded data, hang, or emit control characters. The band is
    validated (never an arbitrary socket path) and the line is stripped to printable ASCII. Same
    bounds as `_query`."""
    if not _valid_key(band):
        return ""
    if not command.startswith(b"GET "):          # defence in depth: this monitor never writes
        return ""
    try:
        raw = system.unix.request(conf_socket(band), command, _READ_TIMEOUT, _MAX)
    except OSError:
        return ""
    if not raw or len(raw) >= _MAX:               # empty, or hit the read cap -> untrusted
        return ""
    first = raw.split(b"\n", 1)[0]
    if len(first) > _MAX_LINE:                    # first line implausibly long -> reject
        return ""
    line = re.sub(r"\x1b\[[0-9;]*m", "", first.decode("ascii", "replace"))
    return "".join(c for c in line if 32 <= ord(c) < 127).strip()   # printable ASCII only


def read_view(system: System, band: str, *, stats: bool = True) -> DaemonView:
    """Read STATUS + STATS for a band — PASSIVE BY CONSTRUCTION, never touches the radio.
    `stats=False` reads STATUS only (a poll that needs `.ready` alone).

    `view.channel` is left empty here on purpose. It used to be filled from `GET CHANNEL`, which
    runs a CAD scan; because this is the generic status read (15 of its callers want only
    `.ready`/`.reachable`/`.status`), every admission check, blocker test and SET read-back was
    scanning the channel and destroying frames in flight. Channel data is now an EXPLICIT call:

      * `read_channel_passive()` — for anything periodic (RSSI meters, noise floor, read-backs);
      * `read_channel_scan()`    — a real CAD verdict, only when an operator asks for one.

    Deliberately not a `channel=True` flag on this function: a flag makes it easy to reintroduce a
    destructive scan into a generic status read, which is exactly how the defect arose."""
    view = DaemonView(band=band, reachable=False)
    if not _valid_key(band):
        view.error = NO_SOCKET if band == "" else f"invalid band {band!r}"
        return view
    try:
        view.status = _query(system, band, b"GET STATUS\n", "STATUS")
        if not view.status:
            view.error = "no STATUS response"
            return view
        view.reachable = True
        if stats:
            view.stats = _query(system, band, b"GET STATS\n", "STATS")
    except OSError as exc:
        view.error = f"CONF socket unreachable: {exc}"
    return view


# The eleven fields of daemon 1.5.0's `GET RADIO` reply, in its order (docs/conf-protocol.md of the daemon).
_RADIO_FIELDS = ("RADIO", "MODE", "FREQ", "SF", "BW", "CR", "PREAMBLE", "SYNC", "CRC", "LDRO", "POWER")


def read_radio(system: System, band: str, status: dict) -> dict[str, str]:
    """The radio params in effect, from daemon 1.5.0's `GET RADIO` — the ONE way LHPC reads that query (the live
    poll and a SET's read-back both use it). `{}` = "not available", never a guess:
      * Guard A: only a daemon whose STATUS carries `RADIOERR=` (new in 1.5.0) is asked; an older one would take
        the unknown line under its radio lock and stall for a whole TX airtime.
      * Strict: the reply must hold a newline-terminated first line (the transport stops at EOF too, so a cut
        reply has none), parse with `parse_conf_reply`, and carry all eleven `_RADIO_FIELDS`. A cut, partial or
        `ERR` reply, a timeout and a transport error are all `{}`.
    The values describe the chip only with `RADIO=READY` in this same reply (it keeps them while UNPLUGGED/FAILED)."""
    if "RADIOERR" not in status or not _valid_key(band):
        return {}
    try:
        raw = system.unix.request(conf_socket(band), b"GET RADIO\n", _READ_TIMEOUT, _MAX)
    except OSError:                                # TimeoutError included
        return {}
    if b"\n" not in raw:                           # no complete first line: a cut reply (e.g. FREQ=433.1 of 433.175)
        return {}
    radio = parse_conf_reply(raw, "RADIO")
    return radio if all(k in radio for k in _RADIO_FIELDS) else {}


def read_channel_passive(system: System, band: str) -> dict[str, str]:
    """One CHANNEL field map WITHOUT a CAD scan — `GET CHANNEL NOSCAN` (daemon >= 1.1.0).

    Use this for every periodic or automatic read. RSSI/PACKETRSSI/LIVERSSI/MODE/TXMODE are all
    reported; `CADSCAN=0` means there is NO CAD verdict, so `CADSTATE` reads `NOTSCANNED` (or
    `PENDING` when a received packet is waiting — the stronger state wins) and `BUSY` is only the
    TX-busy / RSSI-threshold estimate. Never read `CAD=0` here as "CAD says the channel is free".

    A daemon older than 1.1.0 answers `ERR UNKNOWN`, which `_query` rejects, so this returns `{}`
    and the display degrades to "?" — deliberately NOT falling back to the scanning form, which
    would silently restore the very defect this exists to remove."""
    if not _valid_key(band):
        return {}
    try:
        return _query(system, band, b"GET CHANNEL NOSCAN\n", "CHANNEL")
    except OSError:
        return {}


def read_channel_scan(system: System, band: str) -> dict[str, str]:
    """One CHANNEL field map WITH a real CAD scan — the original `GET CHANNEL`.

    DESTRUCTIVE: puts the chip into CAD and can discard a frame that is arriving. Only ever call
    this for a deliberate, operator-invoked measurement (`lhpc daemon <band>`, the console's
    "Scan now" button). Never on a timer."""
    if not _valid_key(band):
        return {}
    try:
        return _query(system, band, b"GET CHANNEL\n", "CHANNEL")
    except OSError:
        return {}


def int_range(key: str, family: str = "") -> tuple[int, int] | None:
    """Inclusive (lo, hi) for a numeric SET key, narrowed to `family` where the chip matters.

    `family` is "sx127x" / "sx1262" (see `config.hw_preset_family`); "" or an unknown value
    means "family not known here" and yields the union range, leaving the narrower refusal to
    the daemon. Returns None for keys that are not numeric.
    """
    if key == "POWER":
        return _POWER_RANGE.get(family, _ALLOWED_SET_INT["POWER"])
    return _ALLOWED_SET_INT.get(key)


def validate_set(key: str, value: str, family: str = "", high_power: bool = False,
                 power_top: int | None = None) -> str | None:
    """Return an error string if (key, value) is not an allowed SET, else None.

    `family` narrows the POWER range to the chip actually fitted; omitted, POWER is validated
    against the union of both families and the daemon refuses what its own chip cannot do.

    `high_power` is the radio's +20 dBm grant (`radio_start.effective_high_power`): with it,
    exactly 20 is admitted on an SX127x family. It matters ONLY when the family is known to be
    SX127x — with no family this stays the non-authoritative union utility (`apply_set` calls it
    that way), and its default of False must never turn that second check into a refusal of an
    already-authorised 20: the union admits 20 regardless. The authorisation boundary for a LIVE
    20 is `live_power_error`, not this function. `power_top` (the radio's model `power_max_dbm`, the Meshstick's 22)
    RAISES the continuous window's top above the chip table, only with `high_power` (daemon 1.5.0: 21-22 need
    `--high-power`); nothing narrows it (the chip range is the only limit).
    """
    key = key.upper()
    value = value.upper()
    if key in _ALLOWED_SET:
        if value not in _ALLOWED_SET[key]:
            return f"{key} must be one of {sorted(_ALLOWED_SET[key])}"
        return None
    if key in _ALLOWED_SET_INT:
        lo, hi = int_range(key, family)
        raised = power_top if key == "POWER" and power_top is not None and power_top > hi else None
        hi = raised if raised is not None and high_power else hi
        if not _INT_RE.fullmatch(value):
            return f"{key} must be an integer in [{lo}, {hi}]"
        try:
            n = int(value)                  # past the int-conversion digit limit -> ValueError
        except ValueError:
            return f"{key} must be an integer in [{lo}, {hi}]"
        if lo <= n <= hi:
            return None
        if raised is not None and hi < n <= raised:
            return f"{key} must be in [{lo}, {hi}] (or up to {raised} with the radio's high-power switch on)"
        extra = _POWER_EXTRA.get(family, frozenset()) if key == "POWER" else frozenset()
        if n in extra and high_power:
            return None
        if extra:
            return (f"{key} must be in [{lo}, {hi}] (or exactly "
                    f"{', '.join(str(x) for x in sorted(extra))} with the band's high-power "
                    "switch on)")
        return f"{key} must be in [{lo}, {hi}]"
    if key == "FREQ":
        # Mirror the daemon's config_value_parse_float_exact + f>0 + setFrequency domain,
        # but STRICTLY: only a plain finite positive decimal (no exponent, NaN, inf, sign,
        # or surrounding/embedded whitespace) inside the SX126x MHz domain is accepted.
        if not _FREQ_RE.fullmatch(value):
            return "FREQ must be a plain decimal MHz value (no exponent, NaN, inf, sign, or whitespace)"
        f = float(value)                         # regex guarantees a finite decimal
        if not math.isfinite(f) or f <= 0.0:
            return "FREQ must be a finite positive MHz value"
        if not (_FREQ_MIN_MHZ <= f <= _FREQ_MAX_MHZ):
            return (f"FREQ {f:g} MHz is outside the SX126x radio domain "
                    f"[{_FREQ_MIN_MHZ:g}, {_FREQ_MAX_MHZ:g}] MHz")
        return None
    if key == "SYNC":
        try:
            n = int(value, 16) if value.startswith("0X") else int(value)
        except ValueError:
            return "SYNC must be a hex (0x12) or decimal byte"
        if not (0 <= n <= 0xFF):
            return "SYNC must be in [0, 0xFF]"
        return None
    return f"setting '{key}' is not permitted"


# Which GET command + field reports each SET key back, for read-back confirmation
# (config_status.h: STATUS reports the TX/CAD flags, CHANNEL reports MODE). The radio
# params are `_RADIO_VERIFY`: confirmed through `read_radio` on a daemon >= 1.5.0 only.
_VERIFY: dict[str, tuple[bytes, str]] = {
    "TXMODE": (b"GET STATUS\n", "TXMODE"),
    "TXRESULT": (b"GET STATUS\n", "TXRESULT"),
    "TXQUEUE": (b"GET STATUS\n", "TXQUEUE"),
    "CADMONITOR": (b"GET STATUS\n", "CADMONITOR"),
    "CADTXAFTERTIMEOUT": (b"GET STATUS\n", "CADTXAFTERTIMEOUT"),
    "CADWAIT": (b"GET STATUS\n", "CADWAIT"),
    "CADIDLE": (b"GET STATUS\n", "CADIDLE"),
    "CADPOLL": (b"GET STATUS\n", "CADPOLL"),
    "CADRSSI": (b"GET STATUS\n", "CADRSSI"),
    "GETRSSI": (b"GET STATUS\n", "GETRSSI"),
    # NOSCAN, never the scanning form: confirming a MODE set is automatic, not an operator
    # asking to measure the channel. NOSCAN reports MODE, so the read-back is unaffected.
    "MODE": (b"GET CHANNEL NOSCAN\n", "MODE"),
}
# The radio params `GET RADIO` (daemon 1.5.0) reports back, each under its own name.
_RADIO_VERIFY = frozenset({"FREQ", "SF", "BW", "CR", "PREAMBLE", "SYNC", "CRC", "LDRO", "POWER"})


def _norm(val: str) -> str:
    """Canonicalise for comparison: a number EXACTLY (433.175 != 433.9, 7.8 != 7, but 433.0 == 433 and 125.0 == 125),
    a `0x` value as its number (SYNC 0x12 == 18), anything else upper-cased."""
    v = val.strip().upper()
    if v.startswith("0X"):
        try:
            return str(int(v, 16))
        except ValueError:
            return v
    try:
        d = Decimal(v)
    except InvalidOperation:
        return v
    # A hostile/garbled daemon reply (`inf`, `nan`, `1E999999999`) is left as its text: never expanded or crashed on.
    if not d.is_finite() or not -40 <= d.adjusted() <= 40:
        return v
    s = format(d, "f")                           # exact, no rounding
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def chip_family_from_status(status: dict) -> str:
    """The RUNNING chip family, "sx127x" / "sx1262", read off the daemon's own `STATUS
    CHIPFAMILY=` field (daemon 1.2.0). "" when the field is absent or unrecognised — an older
    daemon, an unreachable one, or garbage — which every caller must treat as UNKNOWN, never as
    a family. It is deliberately not the saved hardware setup: `set_hardware_setup` writes config
    without replacing the process, so the saved family can differ from the running one."""
    return _STATUS_FAMILY.get(str(status.get("CHIPFAMILY", "")).strip().upper(), "")


def high_power_from_status(status: dict) -> bool | None:
    """The RUNNING `--high-power` permission from `STATUS HIGHPOWER=` (daemon 1.2.0): True /
    False, or None when the field is absent or malformed — unknown, never "off"."""
    v = str(status.get("HIGHPOWER", "")).strip()
    if v == "1":
        return True
    if v == "0":
        return False
    return None


def live_power_error(value: str, running_family: str, live_high_power: bool | None,
                     saved_on: bool, power_top: int | None = None) -> str | None:
    """The LIVE POWER predicate — authoritative for EVERY live POWER value, not only 20.

    Rule: the RUNNING `CHIPFAMILY` decides the live numeric set; the saved hardware family decides
    only what may be persisted for the next launch (`validate_set`). Otherwise a Hardware setup
    saved after the daemon started lets a live `POWER=0` reach a running SX127x (which refuses it
    with `ERR`), or refuses a legitimate `POWER=0` on a
    running SX1262.

      * running SX1262           -> 0..20; 21..`power_top` on a model that raises it (the Meshstick's
                                    22) under the same grant rule as the SX127x 20 (daemon 1.5.0)
      * running SX127x           -> 2..17, or exactly 20 only when the running daemon reports
                                    HIGHPOWER=1 AND the band's switch is saved on; 0/1 and
                                    18/19 refused
      * family unknown (older    -> 2..17 only, the intersection of both families; 0/1 and 20
        daemon / no field)          are refused as family-dependent rather than guessed from the
                                    saved board

    Returns the reason string, or None when the value may be sent. `saved_on` is
    the radio's grant (`radio_start.effective_high_power`); `live_high_power` is `high_power_from_status`."""
    try:
        n = int(str(value).strip())
    except ValueError:
        return "POWER must be an integer"
    if running_family == "sx1262":
        top = max(20, power_top or 0)
        if 0 <= n <= 20:
            return None
        if 20 < n <= top:
            return _grant_refusal(n, live_high_power, saved_on)
        return f"POWER must be in [0, {top}] on the running SX1262"
    if running_family == "sx127x":
        if 2 <= n <= 17:
            return None
        if n == 20:
            return _grant_refusal(n, live_high_power, saved_on)
        return "POWER must be in [2, 17] on the running SX127x (or exactly 20 with high-power)"
    if 2 <= n <= 17:
        return None
    return (f"POWER={n} refused: the running daemon does not report its chip family (older "
            "daemon or not reachable), so only 2..17 can be sent live — update or restart "
            "the daemon")


def _grant_refusal(n: int, live_high_power: bool | None, saved_on: bool) -> str | None:
    """A POWER only the high-power grant admits (SX127x 20, the Meshstick's 21-22): None when the running daemon
    holds the permission AND the radio's grant is saved on, else the reason."""
    if live_high_power is True and saved_on:
        return None
    if live_high_power is True:
        return (f"POWER={n} refused: the radio's +20 dBm permission is saved off; the "
                "running daemon still holds it until it is restarted")
    if live_high_power is False:
        return (f"POWER={n} refused: high-power permission is not enabled on the running "
                "daemon (grant it to the radio in the daemon Hardware settings, then restart "
                "its daemon)")
    return (f"POWER={n} refused: the running daemon does not report HIGHPOWER= (older "
            "daemon) — update it")


def canonical_value(key: str, value: str) -> str:
    """Canonical STORED form of a VALIDATED (key, value): enum values upper-cased (so `fsk` →
    `FSK`, `managed` → `MANAGED`), integer-range values normalised to a bare decimal (so `028` →
    `28`, `+5` → `5`). FREQ / SYNC keep their validated textual form. Assumes
    `validate_set(key, value)` is None. Lets equivalent values compare equal (no redundant
    override) and display correctly."""
    k, v = key.upper(), str(value).strip()
    if k in _ALLOWED_SET:
        return v.upper()
    if k in _ALLOWED_SET_INT:
        return str(int(v))
    return v


def is_confirmable(key: str) -> bool:
    """True if every daemon reports this key back over a GET, so an OK'd SET is always CONFIRMED or refused.
    Radio params (FREQ/SF/BW/…) are not: only daemon 1.5.0's `GET RADIO` echoes them (`_confirm_radio`), so a
    caller takes their outcome from `apply_set`'s `confirmed`, never from this."""
    return key.upper() in _VERIFY


def _ack(raw: bytes) -> tuple[str, str]:
    """Classify the daemon's one reply line to a SET on its RAW first line (a trailing CR
    allowed): exactly `OK` -> ("OK", ""); `ERR` alone or `ERR <WHY>` -> ("ERR", why); no line
    -> ("", ""); any other line -> ("INVALID", ""), an invalid reply. The token is never
    sanitised before it is classified (`O\\x00K` is not OK, `ERROR …` / `ERRINVALID` are not
    ERR); only the ERR reason shown to the operator is (capped at `_MAX_LINE`, printable ASCII)."""
    line = raw.split(b"\n", 1)[0]
    if line.endswith(b"\r"):
        line = line[:-1]
    if line == b"OK":
        return "OK", ""
    if line == b"ERR" or line.startswith(b"ERR "):
        why = line[4:_MAX_LINE].decode("ascii", "replace")
        return "ERR", "".join(c for c in why if 32 <= ord(c) < 127).strip()
    return ("INVALID" if line else ""), ""


def apply_set(system: System, band: str, key: str, value: str) -> tuple[bool, bool, str]:
    """Apply one validated SET to the CONF socket, read its ack, and CONFIRM via read-back.

    The daemon answers every command line with exactly one "OK" or "ERR <WHY>", but does not
    ECHO every radio param back in GET STATUS/CHANNEL. So: send the SET and read that one reply
    line (bounded, 1 s); only an "OK" goes on — to the read-back for a key the daemon reports
    back, which then decides. Returns (ok, confirmed, detail):
      * OK, read-back matches                 -> (True,  True,  "… confirmed")
      * OK, key the daemon never reports back -> (True,  False, "… SENT but UNCONFIRMED …")
      * OK, read-back mismatch / not reported -> (False, False, "NOT applied — daemon reports …")
      * ERR <WHY>                             -> (False, False, "… refused by the daemon (ERR …)")
      * timeout / empty                       -> (False, False, "… SET unconfirmed — no valid OK …")
      * any other line (not exactly OK/ERR)   -> (False, False, "… SET unconfirmed — invalid reply …")
      * transport error                       -> (False, False, "… SET not confirmed — <error>")
      * invalid band / rejected value         -> (False, False, …)
    No read-back follows anything but an OK: a GET could show a value that was already there.
    A timeout or transport error does not prove the SET went out, so it is never called "sent".
    A caller must NEVER present a (True, False, …) result as 'applied' — only 'sent'."""
    err = validate_set(key, value)
    if err:
        return False, False, err
    if not _valid_key(band):
        return False, False, NO_SOCKET if band == "" else f"invalid band {band!r}"
    key, value = key.upper(), canonical_value(key, value).upper()   # the validated token, canonical
    sock = conf_socket(band)                     # band already validated above
    try:
        ack, why = _ack(system.unix.request(sock, f"SET {key}={value}\n".encode(), _READ_TIMEOUT,
                                            _MAX))
    except TimeoutError:                          # before OSError: a timeout is "no ack", not an error
        ack, why = "", ""
    except OSError as exc:
        return False, False, f"{key}={value}: SET not confirmed — {type(exc).__name__}: {exc}"
    if ack == "ERR":
        return False, False, f"{key}={value} refused by the daemon ({f'ERR {why}'.strip()})"
    if ack == "INVALID":                          # a line that is neither OK nor ERR
        return False, False, f"{key}={value}: SET unconfirmed — invalid reply (no valid OK)"
    if ack != "OK":                               # timeout or empty
        return False, False, (f"{key}={value}: SET unconfirmed — no valid OK within "
                              f"{_READ_TIMEOUT:g} s")
    if key in _RADIO_VERIFY:
        return _confirm_radio(system, band, key, value)
    if key not in _VERIFY:
        return True, False, (f"{key}={value} SENT but UNCONFIRMED — accepted (OK), but a radio "
                             "param the daemon does not report back, so it cannot be verified "
                             "over the socket (check the daemon log)")
    cmd, field = _VERIFY[key]
    prefix = cmd.split()[1].decode("ascii")     # b"GET STATUS\n" -> "STATUS"
    try:
        parsed = _query(system, band, cmd, prefix)   # bounded, fail-closed parser
    except OSError as exc:
        return False, False, f"sent, but read-back failed: {exc}"
    got = parsed.get(field)
    if got is None:
        return False, False, (f"sent, but the daemon did not report {field} back "
                              "(or the read-back was oversized/malformed)")
    if _norm(got) == _norm(value):
        return True, True, f"{key}={value} confirmed by the daemon ({field}={got})"
    return False, False, f"NOT applied — daemon reports {field}={got} (expected {value})"


def _confirm_radio(system: System, band: str, key: str, value: str) -> tuple[bool, bool, str]:
    """The read-back of an OK'd radio-param SET (`apply_set`). A daemon before 1.5.0 (no `RADIOERR=` in STATUS)
    is never asked: SENT but UNCONFIRMED, as before. On 1.5.0 `read_radio` decides, and only a complete reply
    with `RADIO=READY` in it can confirm (it keeps the values while UNPLUGGED/FAILED)."""
    try:
        status = _query(system, band, b"GET STATUS\n", "STATUS")
    except OSError:
        status = {}
    if "RADIOERR" not in status:
        return True, False, (f"{key}={value} SENT but UNCONFIRMED — accepted (OK), but a radio "
                             "param this daemon does not report back (before 1.5.0), so it cannot be "
                             "verified over the socket (check the daemon log)")
    radio = read_radio(system, band, status)
    if not radio:
        return True, False, (f"{key}={value} sent (OK), but the read-back is unavailable "
                             "(no complete GET RADIO reply)")
    if radio["RADIO"].upper() != "READY":
        return True, False, (f"{key}={value} sent (OK), current application not confirmed "
                             f"(RADIO={radio['RADIO']})")
    got = radio[key]
    if _norm(got) == _norm(value):
        return True, True, f"{key}={value} confirmed by the daemon (RADIO {key}={got})"
    return False, False, f"NOT applied — daemon reports {key}={got} (expected {value})"


def allowed_settings() -> dict:
    """Describe the settable keys (for the web control panel / CLI help)."""
    out = {k: {"type": "enum", "choices": sorted(v)} for k, v in _ALLOWED_SET.items()}
    out.update({k: {"type": "int", "min": lo, "max": hi}
                for k, (lo, hi) in _ALLOWED_SET_INT.items()})
    out["FREQ"] = {"type": "str", "hint": "MHz, e.g. 433.900"}
    out["SYNC"] = {"type": "str", "hint": "hex, e.g. 0x12"}
    return out
