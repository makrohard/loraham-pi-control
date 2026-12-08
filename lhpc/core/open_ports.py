"""Firewall open ports: the operator's one list of ports the managed firewall lets in.

A row is a plain dict saved in `[firewall] open_ports`: `name`, `port` ("8010" or a range "8000-8010"), `proto`
(tcp | udp), `from` ("home" | "anywhere" | comma-separated CIDRs) and `on`. SSH is an ordinary row (named "SSH"),
on by default. Switched-on rows become the candidate's `extra_allow` entries, one per source CIDR
(lhpc.core.firewall); a switched-off row is simply not in the candidate."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

# "home network": the RFC 1918 private IPv4 ranges + IPv6 unique-local + link-local
HOME = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "fe80::/10")
ANYWHERE = ("0.0.0.0/0", "::/0")
SSH_CLOSE_CONFIRM = "close-ssh"
MAX_SOURCES = 32
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}$")
_PROTOS = ("tcp", "udp")


class OpenPortError(ValueError):
    """A row breaks a rule; the message names the row and the rule."""


def parse_port(text) -> tuple[int, int]:
    """(first, last) of "8010" or "8000-8010"."""
    lo, sep, hi = str(text).strip().partition("-")
    try:
        lo_n, hi_n = int(lo), int(hi if sep else lo)
    except ValueError:
        raise OpenPortError(f"port {text!r}: a number or a range like 8000-8010") from None
    if not (1 <= lo_n <= hi_n <= 65535):
        raise OpenPortError(f"port {text!r}: 1..65535, the first port not above the last")
    return lo_n, hi_n


def sources(frm) -> tuple[str, ...]:
    """The source CIDRs of a `from` value: home, anywhere or a comma list of CIDRs."""
    text = str(frm or "").strip().lower()
    if text in ("home", "anywhere"):
        return HOME if text == "home" else ANYWHERE
    try:
        nets = tuple(dict.fromkeys(str(ipaddress.ip_network(c.strip(), strict=False))
                                   for c in text.split(",") if c.strip()))
    except ValueError:
        raise OpenPortError(f"from {frm!r}: home, anywhere or CIDRs like 192.168.1.0/24") from None
    if not nets or len(nets) > MAX_SOURCES:
        raise OpenPortError(f"from {frm!r}: home, anywhere or 1..{MAX_SOURCES} CIDRs")
    return nets


def from_label(cidrs) -> str:
    """The `from` value for a set of CIDRs: the word when it is one of the two presets."""
    s = set(cidrs)
    return "home" if s == set(HOME) else "anywhere" if s == set(ANYWHERE) else ",".join(cidrs)


def normalize(row) -> dict:
    """One row checked and in its saved form; raises OpenPortError."""
    if not isinstance(row, dict):
        raise OpenPortError("a row must be a table")
    name = str(row.get("name", "")).strip()
    if not _NAME_RE.match(name):
        raise OpenPortError(f"name {name!r}: 1-32 letters, digits, space . _ -, the first a letter or digit")
    lo, hi = parse_port(row.get("port", ""))
    proto = str(row.get("proto", "tcp")).strip().lower()
    if proto not in _PROTOS:
        raise OpenPortError(f"{name}: proto must be tcp or udp")
    if not isinstance(row.get("on", True), bool):
        raise OpenPortError(f"{name}: on must be true or false")
    return {"name": name, "port": str(lo) if lo == hi else f"{lo}-{hi}", "proto": proto,
            "from": from_label(sources(row.get("from", "home"))), "on": row.get("on", True)}


def check(rows) -> list[dict]:
    """Every row normalized; names unique (case ignored)."""
    out = [normalize(r) for r in rows]
    names = [r["name"].lower() for r in out]
    if dup := sorted({n for n in names if names.count(n) > 1}):
        raise OpenPortError(f"name used twice: {', '.join(dup)}")
    return out


def to_extra_allow(rows) -> list[dict]:
    """The candidate entries of the switched-on rows: one per source CIDR, in that CIDR's family."""
    out = []
    for r in rows:
        if not r["on"]:
            continue
        lo, hi = parse_port(r["port"])
        for c in sources(r["from"]):
            fam = "ipv4" if ipaddress.ip_network(c).version == 4 else "ipv6"
            out.append({"proto": r["proto"], "family": fam, "addr": "*", "port": lo, "port_end": hi,
                        "cidr": c})
    return out


def is_ssh(row) -> bool:
    return row["name"].lower().startswith("ssh")


def sshd_config_ports(etc_root) -> set[int]:
    """Every `Port N` of sshd_config and sshd_config.d/*.conf under `etc_root` (unreadable files skipped)."""
    if etc_root is None:
        return set()
    base = Path(etc_root) / "etc/ssh"
    ports = set()
    for f in [base / "sshd_config", *sorted((base / "sshd_config.d").glob("*.conf"))]:
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            words = line.split()
            if (len(words) >= 2 and words[0].lower() == "port" and words[1].isdigit()
                    and 1 <= int(words[1]) <= 65535):
                ports.add(int(words[1]))
    return ports


def initial_rows(old_ssh_ports, old_extra, sshd_ports) -> list[dict]:
    """The rows of a box whose config has none yet: SSH rows for the old `ssh_ports` plus sshd's own ports (22
    when sshd_config names none), and one row per (port, proto) of the old hand-edited `extra_allow`."""
    ssh = sorted(set(old_ssh_ports) | (set(sshd_ports) or {22}))
    rows = [{"name": "SSH" if i == 0 else f"SSH {p}", "port": str(p), "proto": "tcp", "from": "anywhere",
             "on": True} for i, p in enumerate(ssh)]
    groups: dict = {}
    for e in old_extra:
        try:
            key = (int(e["port"]), str(e["proto"]))
            groups.setdefault(key, []).append(str(ipaddress.ip_network(e["cidr"], strict=False)))
        except (KeyError, TypeError, ValueError):
            continue                                   # a broken hand-edit was never applied either
    for (port, proto), cidrs in sorted(groups.items()):
        if proto in _PROTOS:
            rows.append({"name": f"port {port} {proto}", "port": str(port), "proto": proto,
                         "from": from_label(list(dict.fromkeys(cidrs))), "on": True})
    return rows


def closes_ssh(before, after) -> bool:
    """The change switches off (or removes) the last switched-on SSH row."""
    return any(r["on"] and is_ssh(r) for r in before) and not any(r["on"] and is_ssh(r) for r in after)


def ssh_warning(after, remote_console: bool) -> str:
    """The warning a change that closes SSH shows before its confirm."""
    text = ("This closes SSH: after the firewall apply nobody can log in over SSH (a login already open stays "
            "up).")
    if not remote_console and not any(r["on"] for r in after):
        text += (" Nothing else is open: after the apply you reach this box only at its screen and keyboard.")
    return text + f" Confirm to save it anyway ({SSH_CLOSE_CONFIRM})."


def recommended_rows(rows) -> list[dict]:
    """The recommended preset keeps the switched-on SSH rows and drops every other row."""
    return [r for r in rows if r["on"] and is_ssh(r)]


def status_text(rows) -> tuple[str, bool]:
    """(the status line's open-ports part, whether a non-SSH row is open from anywhere)."""
    shown = [r for r in rows if r["on"] and not is_ssh(r)]
    labels = {"home": "home network", "anywhere": "anywhere"}
    text = (" · open: " + ", ".join(f"{r['name']} {r['port']} ({labels.get(r['from'], r['from'])})"
                                    for r in shown)) if shown else ""
    if not any(r["on"] and is_ssh(r) for r in rows):
        text += " · SSH off"
    return text, any(r["from"] == "anywhere" for r in shown)


def rows_of(fwcfg, etc_root) -> list[dict]:
    """The box's rows: the saved ones, else (not written yet) the rows seeded from the old keys and sshd."""
    saved = getattr(fwcfg, "open_ports", None)
    if saved is not None:
        return list(saved)
    return initial_rows(getattr(fwcfg, "ssh_ports", ()) or (), getattr(fwcfg, "extra_allow", ()) or (),
                        sshd_config_ports(etc_root))


def guard(mode, confirmed, before, after, remote_console: bool) -> str:
    """The not-saved message of a change that closes SSH unconfirmed in secure-default, else "" (warn + confirm:
    a confirmed change is never refused)."""
    if mode != "secure-default" or confirmed or not closes_ssh(before, after):
        return ""
    return "not saved — " + ssh_warning(after, remote_console)


def status_part(cfg, mode, etc_root) -> tuple[str, bool]:
    """`status_text` of the box's rows; nothing in compatibility mode (its policy lets every port in)."""
    if mode != "secure-default":
        return "", False
    return status_text(rows_of(getattr(cfg, "firewall", None), etc_root))


def write_once(paths, cfg, etc_root) -> bool:
    """The rows' first write (after an update): True when written; best effort, the next start retries."""
    fwcfg = getattr(cfg, "firewall", None)
    if fwcfg is None or fwcfg.open_ports is not None:
        return False
    from .config import save_firewall_config
    try:
        save_firewall_config(paths, open_ports=rows_of(fwcfg, etc_root))
    except Exception:
        return False
    return True
