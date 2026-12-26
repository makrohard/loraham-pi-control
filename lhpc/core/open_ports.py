"""Firewall open ports: the operator's one list of ports the managed firewall lets in.

A row is a plain dict saved in `[firewall] open_ports`: `name`, `port` ("8010" or a range "8000-8010"), `proto`
(tcp | udp), `from` ("home" | "anywhere" | comma-separated CIDRs) and `on`. SSH is an ordinary row (named "SSH"),
on by default. Switched-on rows become the candidate's `extra_allow` entries, one per source CIDR
(lhpc.core.firewall); a switched-off row is simply not in the candidate."""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

from .webserver import cidr_set_is_public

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


def open_to_anywhere(row) -> bool:
    """A switched-on row, not an SSH row, whose sources cover a whole address family (`anywhere`, `0.0.0.0/0`)."""
    return row["on"] and not is_ssh(row) and cidr_set_is_public(sources(row["from"]))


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
            continue                                   # a broken hand-edit: skipped, no row
    for (port, proto), cidrs in sorted(groups.items()):
        if proto in _PROTOS:
            rows.append({"name": f"port {port} {proto}", "port": str(port), "proto": proto,
                         "from": from_label(list(dict.fromkeys(cidrs))), "on": True})
    return rows


def _ssh_sources(rows, port) -> list:
    """The networks the switched-on rows let in on TCP `port`; for None (no rule limits them) every one."""
    return [ipaddress.ip_network(c) for c in ANYWHERE] if rows is None else [
        ipaddress.ip_network(c) for r in rows if r["on"] and r["proto"] == "tcp"
        and parse_port(r["port"])[0] <= port <= parse_port(r["port"])[1] for c in sources(r["from"])]


def ssh_warning(after, ports) -> str:
    """The warning a change that limits SSH shows before its confirm."""
    runs: list = []                                  # [first, last, who]: neighbouring ports with one answer are one
    for p in ports:
        who = from_label([str(n) for n in _ssh_sources(after, p)]) or "nobody"
        if runs and runs[-1][1:] == [p - 1, who]:
            runs[-1][1] = p
        else:
            runs.append([p, p, who])
    left = "; ".join(f"port {a}: {who}" if a == b else f"ports {a}-{b}: {who}" for a, b, who in runs)
    return (f"WARNING: this limits SSH. New logins on the affected ports are then allowed only from: {left}. You may "
            "lock yourself out. Existing logins can also end if a stack blocks SSH's port. Make sure local access is "
            f"available before confirming. Confirm to save and apply it ({SSH_CLOSE_CONFIRM}).")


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
    return text, any(open_to_anywhere(r) for r in shown)


def rows_of(fwcfg, etc_root) -> list[dict]:
    """The box's rows: the saved ones, else (not written yet) the rows seeded from the old keys and sshd."""
    saved = fwcfg.open_ports
    if saved is not None:
        return list(saved)
    return initial_rows(fwcfg.ssh_ports or (), fwcfg.extra_allow or (),
                        sshd_config_ports(etc_root))


def form_text(fw, etc_root) -> str:
    """The saved settings that a save of the Firewall form replaces, as one text: a page opened before they changed holds
    another one."""
    return json.dumps([fw.mode, sorted(fw.allow_endpoints), rows_of(fw, etc_root), fw.ap_enabled, fw.ap_interface, fw.ap_cidr])


def guard(confirmed, now, new, etc_root) -> str:
    """The not-saved message of an unconfirmed save after which the open-port rows let in less over SSH than before it,
    whatever does it (a row, switching on, the mode), else "". `now`, `new`: the [firewall] settings before and after.
    Only the rows count: an SSH port that is open as a web page's port too gives no warning."""
    before, after = (rows_of(c, etc_root) if c.enabled and c.mode == "secure-default" else None for c in (now, new))
    if confirmed or after is None:
        return ""
    ports = ssh_ports(now, etc_root) | ssh_ports(new, etc_root)
    less = [p for p in sorted(ports) if any(
        not any(o.version == n.version and o.subnet_of(n) for n in _ssh_sources(after, p))
        for o in _ssh_sources(before, p))]
    return "not saved — " + ssh_warning(after, less) if less else ""


def status_part(cfg, mode, etc_root) -> tuple[str, bool]:
    """`status_text` of the box's rows; nothing in compatibility mode (its policy lets every port in)."""
    if mode != "secure-default":
        return "", False
    return status_text(rows_of(cfg.firewall, etc_root))


def ssh_ports(fwcfg, etc_root) -> set[int]:
    """sshd's ports (22 when sshd_config names none) and those of the switched-on SSH rows."""
    ports = set(sshd_config_ports(etc_root) or {22})
    for row in rows_of(fwcfg, etc_root):
        if row["on"] and is_ssh(row):
            lo, hi = parse_port(row["port"])
            ports.update(range(lo, hi + 1))
    return ports


def covered(net, allowed) -> bool:
    """Do the networks `allowed` let all of `net` in, one alone or several together (two /25 for a /24)? Those of the
    other IP version do not count."""
    return any(net.subnet_of(n) for n in ipaddress.collapse_addresses(n for n in allowed if n.version == net.version))


def ssh_left_out(fwcfg, etc_root, old, new) -> list[int]:
    """The SSH ports the open-port rows open to (some of) the network `old` but not to all of `new`."""
    if not (fwcfg.enabled and fwcfg.mode == "secure-default"):
        return []
    rows, out = rows_of(fwcfg, etc_root), []
    for port in sorted(ssh_ports(fwcfg, etc_root)):
        nets = [n for n in _ssh_sources(rows, port) if n.version == old.version]
        if any(n.overlaps(old) for n in nets) and not covered(new, nets):
            out.append(port)
    return out


def write_once(paths, cfg, etc_root) -> bool:
    """The rows' first write (after an update): True when written; best effort, the next start retries."""
    fwcfg = cfg.firewall
    if fwcfg.open_ports is not None:
        return False
    from .config import save_firewall_config
    try:
        save_firewall_config(paths, open_ports=rows_of(fwcfg, etc_root))
    except Exception:
        return False
    return True
