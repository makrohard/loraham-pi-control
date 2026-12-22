"""What the Home card may say about a client address and the managed firewall, and the firewall's term of the dash
signature."""
from __future__ import annotations

import os

from . import firewall as _fw


def _port(value):
    """A port number from `value`, or None: ASCII digits only (str.isdigit also takes "²", which int() refuses)."""
    s = str(value if value is not None else "")
    return int(s) if s.isascii() and s.isdigit() else None


def port_blocked(svc, port) -> bool:
    """The APPLIED firewall drops TCP `port` for every source: its applied rows for that port (proto tcp) are non-empty
    and EVERY one is deny-default, not selected for direct access and has no source allow list. No applied firewall,
    a missing or non-numeric port, or no such row = False (the card never guesses). Read once per request."""
    want = _port(port)
    if want is None:
        return False
    cand = svc._request_memo(("fw-applied-candidate",), svc._fw_applied_candidate)
    if (cand or {}).get("off"):
        return False
    rows = [e for e in ((cand or {}).get("endpoints") or ()) if e.get("proto") == "tcp" and _port(e.get("port")) == want]
    return bool(rows) and all(e.get("deny_default") is True and not e.get("selected") and not e.get("allow_cidrs")
                              for e in rows)


def signature(svc) -> str:
    """The dash signature's firewall term: Home reloads when its firewall line changes. The rules of the saved settings
    take too long to build for a poll; in their place counts the apply script, which a pass rewrites when they change,
    and the helper's refusal that a pass keeps or drops."""
    receipt, said = svc._fw_read_receipt(), ()
    if receipt is not None:
        said = (receipt["intent_hash"], receipt["verdict"], receipt["transitional"], bool(receipt["foreign_tables"]),
                svc._fw_receipt_fresh(receipt), _fw.rev_ok(receipt["integration_rev"]))
    files = (_changed(svc, "config", "files", "firewall", "firewall-apply.sh"), _changed(svc, "state", "firewall-auto.json"))
    return "/".join(map(str, (svc._fw_integration_state(), svc._fw_units_enabled(), svc.firewall_auto_ready(), *said,
                              *files)))


def _changed(svc, *parts) -> int:
    """When the runtime file was last written, 0 without one."""
    try:
        return os.lstat(svc._paths.runtime_root.joinpath(*parts)).st_mtime_ns
    except OSError:
        return 0
