"""Cross-field rules for the Reticulum stack's optional Internet interface (pure, no I/O).

Every other Reticulum setting stands alone: a frequency is valid or it is not. The Internet
interface's fields only make sense together, and upstream RNS does not
check the combinations for us:

  * `TCPClientInterface` reads `target_host` and does `int(target_port)` while it is being
    constructed, so an enabled interface with a missing endpoint is a CONSTRUCTION failure —
    a different path from the merely-unreachable target the node is designed to tolerate
    (`panic_on_interface_error = No`);
  * it builds an IFAC from either `networkname` or `passphrase` ALONE, so a half-configured
    IFAC is not refused, it just silently passes nothing.

So the rules live here and are checked twice: when the operator SAVES (the endpoint half, which
is all the saved config can express) and when the config is GENERATED on the start path (both
halves — that is the only place the passphrase from `config/secrets.toml` is resolved). The LoRa
interface needs none of this: our own driver already refuses a half-configured IFAC there, and
duplicating that policy is what this module exists to avoid. Its airtime limits are the exception
(`airtime_problem`): the interface names an unusable one in its log alone.
"""
import re

from . import validators

STACK_ID = "reticulum"
NODE_ID = "rns"

ENABLED = "internet_enabled"
HOST = "internet_host"
PORT = "internet_port"
NETNAME = "internet_ifac_netname"
NETKEY = "internet_ifac_netkey"

ANNOUNCES = "internet_announces"                      # whether announces of unknown internet stations are held back
CONTACTED = "contacted"
ANNOUNCE_LIMITS = (ANNOUNCES, "internet_announces_new", "internet_announces_held")   # the rows it decides
_INTERNET = re.compile(r"^\s*\[\[Internet\]\]\s*$", re.MULTILINE)
_AT_ZERO = re.compile(r"^\s*(ic_burst_freq|ic_burst_freq_new|ic_max_held_announces)\s*=\s*0\s*$", re.MULTILINE)

AIRTIME = ("airtime_limit_short", "airtime_limit_long")      # the LoRa interface's own limits, in percent

_CONFIG_HINT = f"lhpc config {STACK_ID}"


def enabled(value) -> bool:
    """Whether the saved `internet_enabled` value turns the interface on. The param is an enum
    over `no`/`yes`, so nothing else can be stored through a supported route; a hand-edited
    value that is neither reads as OFF, because the interface is opt-in."""
    return str(value or "").strip().lower() == "yes"


def announce_limits(values) -> dict:
    """{row: value} of Reticulum's announce limit on the Internet interface: 0 holds back every station that is neither
    known nor asked for, "" leaves the key out, so Reticulum's own limits count."""
    return dict.fromkeys(ANNOUNCE_LIMITS, "0" if values.get(ANNOUNCES) == CONTACTED else "")


def limits_announces(text: str) -> bool:
    """Whether the node's config `text` has the whole limit of `announce_limits` in its Internet section."""
    return len(set(_AT_ZERO.findall(_INTERNET.split(text, 1)[-1]))) == len(ANNOUNCE_LIMITS)


def _get(values, name: str) -> str:
    return str(values.get(name, "") or "").strip()


def endpoint_problem(values) -> str:
    """Why the saved Internet endpoint cannot start ("" = fine). Presence only: the field
    formats are the `host`/`port` validators' job, and a stored value they reject is replaced
    by the empty default at generation time, which lands here as "missing"."""
    if not enabled(values.get(ENABLED)):
        return ""                                   # off: an incomplete endpoint is staging
    missing = [n for n in (HOST, PORT) if not _get(values, n)]
    if not missing:
        return ""
    return (f"the Internet interface is enabled but its endpoint is incomplete "
            f"({', '.join(missing)} not set). From the CLI set "
            f"{HOST} and {PORT} first, then {ENABLED} — or set {ENABLED} back to 'no' "
            f"({_CONFIG_HINT})")


def ifac_problem(values) -> str:
    """Why the saved Internet IFAC cannot start ("" = fine) — BOTH or NEITHER. Needs the
    resolved passphrase, so only the generation path can ask this."""
    if not enabled(values.get(ENABLED)):
        return ""
    name, key = _get(values, NETNAME), _get(values, NETKEY)
    if bool(name) == bool(key):
        return ""
    if name:
        return (f"the Internet interface has an IFAC network name but no passphrase — "
                f"the link would pass nothing. "
                f"Set [reticulum] {NETKEY} in config/secrets.toml, or clear the network name "
                f"({_CONFIG_HINT})")
    return (f"the Internet interface has an IFAC passphrase in config/secrets.toml but no "
            f"network name — set {NETNAME} ({_CONFIG_HINT}), or remove the passphrase")


def airtime_problem(values, empty_ok: bool) -> str:
    """Why a stored airtime limit cannot start ("" = fine). It is never replaced by the default, which can be the looser
    limit. `empty_ok`: the daemon backend's interface takes an empty one as its own default, the direct one refuses it."""
    for name in AIRTIME:
        text = str(values.get(name, ""))
        if empty_ok and not text.strip():
            continue
        try:
            validators.percent(text, field=name)
        except validators.ValidationError as exc:
            return f"{exc}. Save a number, or save it empty for its default ({_CONFIG_HINT})"
    return ""


def problem(values) -> str:
    """Every rule, for the generation path: the endpoint first (it is what the operator most
    likely just changed), then the IFAC."""
    return endpoint_problem(values) or ifac_problem(values)


# The refusal REASONS, as stable tokens for `ActionResult.data["reason"]` (tests and adapters
# branch on these; the sentences above are for people and may change).
REASON_ENDPOINT_INCOMPLETE = "internet-endpoint-incomplete"
REASON_IFAC_KEY_MISSING = "internet-ifac-no-passphrase"
REASON_IFAC_NETNAME_MISSING = "internet-ifac-no-netname"
REASON_AIRTIME = "airtime-limit-unusable"
RNODE_FRAMING = "rnode_framing"                      # the LoRa interface's switch (interfaces/LoRa)
REASON_FRAMING_DRIVER_OLD = "rnode-framing-driver-too-old"   # the built driver predates the switch


def reason(values) -> str:
    """The token for `problem(values)` ("" when there is nothing to refuse)."""
    if endpoint_problem(values):
        return REASON_ENDPOINT_INCOMPLETE
    if ifac_problem(values):
        return REASON_IFAC_KEY_MISSING if _get(values, NETNAME) else REASON_IFAC_NETNAME_MISSING
    return ""
