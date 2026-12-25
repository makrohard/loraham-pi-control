"""The access point as the box's fallback: while its switch is on, NetworkManager may start it by itself (autoconnect).

Its rank says when. On the only card of a network that joins by itself it comes last, so it runs while no such network can be
joined; with a card for each both run, and the higher rank keeps the network off the access point's card after a restart."""
from __future__ import annotations

from pathlib import Path

from . import net_devices, runtime_fs
from .paths import PathContainmentError

LAST, BESIDE = "-999", "999"                             # the access point's connection.autoconnect-priority


def needs_ap_card(svc, conns: list) -> list[dict] | None:
    """The networks among the box's profiles `conns` that join by themselves and need the access point's Wi-Fi card: bound
    to it, or to none while it is the only one that can be used. None when NetworkManager does not say."""
    ap = net_devices.ap_profile(svc, conns)
    joins = [c for c in conns if c["autoconnect"] and c["type"].startswith("802-11-wireless")
             and c["name"] not in (svc.AP_PROFILE, svc.HOTSPOT_PROFILE)]
    if not ap:
        return None
    if not joins:
        return []
    rc, out, _err = svc._nmcli(["-t", "-f", "connection.uuid,connection.interface-name", "connection", "show",
                                ap["uuid"], *(c["uuid"] for c in joins)])
    if rc != 0:
        return None
    bound = dict((svc._nm_split(line)[-1] for line in block.splitlines()[:2]) for block in out.strip().split("\n\n"))
    if not (card := bound.get(ap["uuid"]) or net_devices.wifi_card(svc)):
        return None
    alone = not net_devices.other_cards(svc, card)
    return [c for c in joins if (on := bound.get(c["uuid"])) == card or (not on and alone)]


def arm(svc, uuid: str) -> str:
    """Let NetworkManager start the access point by itself, in its rank; "" or why not."""
    conns = svc._nm_connections()
    rank = _rank(needs_ap_card(svc, conns))
    if any(c["uuid"] == uuid and c["autoconnect"] and c["priority"] == rank for c in conns):
        return ""
    return _modify(svc, uuid, "connection.autoconnect", "yes", "connection.autoconnect-priority", rank)


def disarm(svc, uuid: str, home: bool) -> str:
    """NetworkManager no longer starts the access point by itself; "" or why not. The box's own `lhpc-ap` (`home`) is back
    after a restart: it can be the only way into a box without a screen."""
    if home:
        from .lifecycle import current_boot_id
        try:
            runtime_fs.atomic_write(svc._paths, _off_mark(svc), current_boot_id(), 0o600)
        except (OSError, PathContainmentError) as exc:
            return f"that could not be recorded ({exc})"
    return _modify(svc, *(["--temporary"] if home else []), uuid, "connection.autoconnect", "no")


def follow(svc, conns: list) -> str:
    """The minute watch's part: the rank follows the box's cards and networks, and `lhpc-ap` is switched on again, except
    in the boot it was switched off in. "" or what could not be stored."""
    if not (ap := net_devices.ap_profile(svc, conns)):
        return ""
    if not ap["autoconnect"]:
        off = ap["name"] != svc.AP_PROFILE or _off_in_this_boot(svc)
        return "" if off else arm(svc, ap["uuid"])
    needs = needs_ap_card(svc, conns)
    return "" if needs is None or ap["priority"] == _rank(needs) else _modify(
        svc, ap["uuid"], "connection.autoconnect-priority", _rank(needs))


def _rank(needs: list | None) -> str:
    return BESIDE if needs == [] else LAST               # not known: never in the way of a network


def _modify(svc, *change: str) -> str:
    rc, _out, err = svc._nmcli(["connection", "modify", *change])
    svc._net_view_invalidate()
    return "" if rc == 0 else f"NetworkManager did not store it: {err.strip()[:200]}"


def _off_mark(svc) -> Path:
    """The boot in which `lhpc-ap` was switched off."""
    return svc._paths.under("state", "network-ap-off")


def _off_in_this_boot(svc) -> bool:
    from .lifecycle import current_boot_id
    try:
        off = runtime_fs.read_text_regular(svc._paths, _off_mark(svc), max_bytes=128)
    except (OSError, PathContainmentError):
        return False
    return bool(off) and off == current_boot_id()
