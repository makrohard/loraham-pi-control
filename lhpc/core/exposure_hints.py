"""Why a web page or an app's port is not green, in words: the lines under the word in Home's Webserver box, and the
same words in the Webserver panel, a page's own panel and `lhpc webserver status`.

It names what the rows and `webserver.posture` already decided and never reads the firewall or a listener itself."""

from __future__ import annotations

# kind: (words after the name, what the link says, what it opens). The order of the lines of one level.
KINDS = {
    "page-noauth": ("no login, and the firewall doesn't limit who gets in", "login setting", "page"),
    "page-http": ("not encrypted and reachable from the network", "https setting", "page"),
    "page-unapplied": ("reachable, but its settings aren't applied yet", "Apply", "page"),
    "page-off": ("still reachable, but its radio isn't in use any more", "Apply", "console"),
    "port-open": ("no login and open to everyone", "allowed addresses", "allowed"),
    "port-unverified": ("no login, and the firewall isn't verified", "Firewall", "firewall"),
    "page-noauth-lan": ("no login; only your allowed addresses get in", "login setting", "page"),
    "page-public": ("login needed, but open to every address", "allowed addresses", "page"),
    "page-unset": ("login needed, but no allowed addresses set", "allowed addresses", "page"),
    "port-lan": ("no login; only your allowed addresses get in", "allowed addresses", "allowed"),
    "port-unpinned": ("runs, but LHPC can't tell which port it uses", "restart the app", "app"),
    "port-foreign": ("used by another program", "Ports", "ports"),
    "unread": ("Can't be read right now", "reload the page", "reload"),
}
RANK = {"ok": 0, "warn": 1, "bad": 2}
_ORDER = list(KINDS)
MANY = 3                       # from this many of one kind on: one line for all


def page_reasons(posture: dict) -> list:
    """[(level, kind)] of one page from its `webserver.posture`, the worst first; [] for one that is fine. Together they
    carry the posture's own level: what no kind explains is `unread` at that level."""
    level = posture.get("sec_level", posture.get("auth_level", "ok"))
    out = []
    if level != "ok" and posture.get("iface") != "Local":
        if posture.get("auth") not in ("no-auth", "remote-auth", "auth-everywhere"):
            out.append((level, "page-unapplied"))         # no applied record: login, range and scheme are unknown
        else:
            if posture["auth_level"] != "ok":
                out.append((posture["auth_level"], "page-noauth" if posture["auth_level"] == "bad" else "page-noauth-lan"))
            elif posture["iface_level"] != "ok":
                out.append((posture["iface_level"], "page-unset" if posture["iface"] == "unset" else "page-public"))
            if posture["scheme_level"] != "ok":
                out.append((posture["scheme_level"], "page-http"))
    if level != "ok" and level not in {lvl for lvl, _k in out}:
        out.append((level, "unread"))
    return sorted(out, key=_worst_first)


def _worst_first(reason):
    return -RANK[reason[0]], _ORDER.index(reason[1])


def row_reason(row: dict) -> tuple:
    """(level, warn reason, kind) one row of the box adds to it, ("ok", "", "") for none. A row without `in_summary` adds
    nothing: nobody listens there (or another program does, and not reachably), its colour is about saved settings."""
    if not row.get("in_summary", True):
        return "ok", "", ""
    if row.get("kind") == "port":
        level = row.get("exposure", {}).get("level", "bad")
        return ("ok", "", "") if level == "ok" else (level, row.get("warn_reason") or "review", row.get("hint") or "unread")
    if not row.get("posture"):
        return "ok", "", ""
    found = page_reasons(row["posture"])
    if not found:
        return "ok", "", ""
    level, kind = found[0]
    if row.get("radio_off") and row["live"]:            # it has no panel of its own any more; every Apply closes it
        return level, row["posture"].get("warn_reason") or "review", "page-off"
    if kind == "unread":                    # nothing unsafe is saved, it is only not known what runs
        return level, "unread", kind
    # Counted although no listener was found: that is not proven, so only the saved settings speak.
    return level, row["posture"].get("warn_reason") or "review", "unread" if row.get("listen_scope") == "absent" else kind


def page_name(row: dict) -> str:
    return "LHPC console" if row.get("kind") == "console" else row.get("name", "")


def _named(row: dict, kind: str) -> str:
    if kind == "unread":
        return ""
    if kind == "port-foreign":
        return f"Port {row.get('port', '')} of {row.get('name', '')}"
    if kind.startswith("port-") and kind != "port-unpinned":
        return f"{row.get('name', '')} port {row.get('port', '')}"
    return page_name(row)


def lines(found: list) -> list:
    """The lines of the box from [(level, kind, row)], the worst first: one for each page or port, or one for all of a
    kind when there are `MANY`. What can't be read names nothing: one line, in its worst colour. `items`: the names and
    what their link needs; `joint`: the words after the names."""
    groups: dict = {}
    for level, kind, row in sorted(found, key=_worst_first):
        if kind == "unread" and any(k == "unread" for _lvl, k in groups):
            continue
        of = {} if kind == "unread" else row
        item = {"name": _named(of, kind), "kind": of.get("kind", ""), "sid": of.get("sid", ""), "rid": of.get("rid", ""),
                "pid": of.get("pid", ""), "allow_list": bool(of.get("has_bind"))}
        items = groups.setdefault((level, kind), [])
        if item not in items:
            items.append(item)
    out = []
    for (level, kind), items in groups.items():
        text, words, target = KINDS[kind]
        for part in ([items] if len(items) >= MANY else [[i] for i in items]):
            # A port without its own address list has only its direct access tick on the Firewall panel.
            link = words if target != "allowed" else " / ".join(
                dict.fromkeys(words if i["allow_list"] else "Firewall" for i in part))
            joint = "" if kind == "unread" else ": " if kind != "port-foreign" else " are " if len(part) > 1 else " is "
            out.append({"level": level, "kind": kind, "items": part, "joint": joint, "text": text, "link": link,
                        "target": target})
    return out


def warnings(posture: dict, name: str) -> list:
    """The panels' form of one page's reasons, in the box's words."""
    return [{"level": "danger" if level == "bad" else "warn",
             "text": KINDS[kind][0] if kind == "unread" else f"{name}: {KINDS[kind][0]}"}
            for level, kind in page_reasons(posture)]
