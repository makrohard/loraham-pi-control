"""The access point as the box's fallback: while its switch is on, NetworkManager may start it by itself (autoconnect).

Its rank says when. On the only card of a network that joins by itself it comes last, so it runs while no such network can be
joined; with a card for each both run, and the higher rank keeps the network off the access point's card after a restart.

NetworkManager picks among the networks. The one thing it cannot do is find them while the only card runs the access point:
a card with an access point hears no other channel. So the minute watch looks from time to time (`look_when_due`)."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from . import net_devices, runtime_fs
from .paths import PathContainmentError
from .service_base import ActionResult

LAST, BESIDE = "-999", "999"                             # the access point's connection.autoconnect-priority
LOOK_EVERY_S, UNUSED_S = 600.0, 600.0                    # between two looks, and since a device was last on the access point
CARDS_S = 90.0                                           # after a start: until then a second Wi-Fi card can still be on its way
UP_S, SETTLE_S = 45.0, 30.0                              # one try to join; then NetworkManager's own choice, 4 to 5 s when measured


def needs_ap_card(svc, conns: list) -> list[dict] | None:
    """The networks among the box's profiles `conns` that join by themselves and need the access point's Wi-Fi card: bound
    to it, or to none while it is the only one that can be used; the first to try first. One that asks for its password at
    every join is none of them, nor is another access point. None when NetworkManager does not say."""
    from .wifi_profiles import FLAGS, KEPT
    ap = net_devices.ap_profile(svc, conns)
    joins = [c for c in conns if c["autoconnect"] and c["type"].startswith("802-11-wireless")
             and c["name"] not in (svc.AP_PROFILE, svc.HOTSPOT_PROFILE)]
    if not ap:
        return None
    if not joins:
        return []
    fields = ("connection.uuid,connection.interface-name,connection.timestamp,802-11-wireless.mode,802-11-wireless.mac-address,"
              + FLAGS)
    rc, out, _err = svc._nmcli(["-t", "-f", fields, "connection", "show", ap["uuid"], *(c["uuid"] for c in joins)])
    if rc != 0:
        return None
    said = {got.get("connection.uuid"): got for block in out.strip().split("\n\n")
            for got in [{name: ":".join(value) for name, *value in map(svc._nm_split, block.splitlines())}]}
    if any(c["uuid"] not in said for c in (ap, *joins)) or not (
            card := said[ap["uuid"]].get("connection.interface-name") or net_devices.wifi_card(svc)):
        return None
    alone = not net_devices.other_cards(svc, card)

    def needs(got: dict) -> bool:
        on, mac = got.get("connection.interface-name"), got.get("802-11-wireless.mac-address")
        return (got.get("802-11-wireless.mode", "") in ("", "infrastructure")        # not another access point
                and (on == card or (not on and bool(alone or mac)))                  # `mac`: bound to a card, maybe this one
                and KEPT.get(got.get(FLAGS, "").split(" ")[0]) != "asked")
    return sorted((c for c in joins if needs(said[c["uuid"]])), reverse=True,
                  key=lambda c: (int(c["priority"]), int(said[c["uuid"]].get("connection.timestamp") or 0)))


def looks_for(svc, conns: list, stored: list) -> list[dict]:
    """What a look is for, for the page: `needs_ap_card`, or every network with Auto-join when that is not known."""
    needs = needs_ap_card(svc, conns)
    return [c for c in stored if c["autoconnect"]] if needs is None else needs


def arm(svc, uuid: str, address: str = "") -> str:
    """Let NetworkManager start the access point by itself, in its rank and on `address` ("": the one it has); "" or why not.
    The one place that stores a start: the disk gets the whole profile in one command, with the card from `bind`."""
    conns = svc._nm_connections()
    rank = _rank(needs_ap_card(svc, conns))
    if not address and any(c["uuid"] == uuid and c["autoconnect"] and c["priority"] == rank for c in conns):
        return ""
    return _modify(svc, uuid, *(["ipv4.addresses", address] if address else []),
                   "connection.autoconnect", "yes", "connection.autoconnect-priority", rank)


def disarm(svc, uuid: str, home: bool) -> str:
    """NetworkManager no longer starts the access point by itself; "" or why not. The box's own `lhpc-ap` (`home`) is back
    after a restart: it can be the only way into a box without a screen."""
    if home:
        from .lifecycle import current_boot_id
        try:
            runtime_fs.atomic_write(svc._paths, _off_mark(svc), current_boot_id(), 0o600)
        except (OSError, PathContainmentError) as exc:
            return f"that could not be recorded ({exc})"
    _note(svc, taken=-1.0)                                  # On after it does not wait for `take_card_back`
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
    if needs is None or ap["priority"] == _rank(needs):
        return ""
    if needs and _uptime(svc) < CARDS_S:                    # no look either: it would take the access point's card
        return "a second Wi-Fi card can still be on its way"
    return _modify(svc, ap["uuid"], "connection.autoconnect-priority", _rank(needs))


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


# ---- looking for the networks while the access point has their card ----

def look_when_due(svc, conns: list) -> str:
    """The minute watch: look when the access point runs on the card a network needs, the box has no other connection,
    nobody was on the access point for a while, and the last look is a while ago. What came of it, or why not."""
    ap, act = net_devices.ap_profile(svc, conns), svc._nm_active()
    if not ap or act.get("uuid") != ap["uuid"]:
        return take_card_back(svc, ap) if ap and ap["autoconnect"] else "the access point does not run"
    now, rec = _uptime(svc), _record(svc)
    if not _unused(svc, act["device"]):                  # each minute: a device that comes and goes between two looks counts
        if "busy" not in rec:                            # one write when it comes and one when it is gone, not one a minute
            _note(svc, busy=now)
        return "a device is on the access point, or iw does not say"
    if "busy" in rec:
        _note(svc, seen=now, busy=-1.0)
        return "the last device has just left the access point"
    if (needs := needs_ap_card(svc, conns)) is None:
        return "NetworkManager does not describe the networks"
    if not needs:
        return "no network needs its card"
    if any(net_devices.connects(d) and d["device"] != act["device"] for d in net_devices.read(svc)["devices"]):
        return "the box has another connection"
    if now - rec.get("seen", -UNUSED_S) < UNUSED_S:
        return "the access point was in use a short while ago"
    if now - rec.get("looked", -LOOK_EVERY_S) < LOOK_EVERY_S:
        return "the last look is a short while ago"
    joined = look(svc, needs, ap, act["device"])
    return (f"joined '{joined}'" if joined else "no network could be joined" +
            (", and the access point did not start again" if joined is None else ""))


def take_card_back(svc, ap: dict) -> str:
    """The minute watch, while the access point is on and does not run: it starts on its card when that is free, because
    NetworkManager itself does not start a profile again that was ended by hand (Off), also after On, until a restart. And a
    Wi-Fi without an IPv4 address there gives the card back, when the box has no other connection: NetworkManager calls it
    connected, whoever joined it, and LHPC opens to IPv4 networks only. Once in ten minutes: one that does not start is not
    tried again and again."""
    from . import ap_network
    idle, now, card = "the access point does not run", _uptime(svc), ap_network._ap_interface(svc) or net_devices.wifi_card(svc)
    was, devices = svc._nm_active(only=card), net_devices.read(svc)["devices"]
    state = next((d["state"] for d in devices if d["device"] == card), "")
    if state != ("100" if was else "30") or was.get("address") or (was and any(map(net_devices.connects, devices))):
        return idle                                         # still joining: the next minute looks again
    if now - _record(svc).get("taken", -LOOK_EVERY_S) < LOOK_EVERY_S:
        return idle
    with_address(svc, card, time.monotonic() + UP_S)
    act = ap_network.active(svc, only=card)
    if act is None or act.get("address") or act.get("uuid") != was.get("uuid"):
        return idle
    _note(svc, taken=now, looked=_uptime(svc))
    back = _try(svc, ap["uuid"], card) == ap["name"]
    svc._net_view_invalidate()
    return (f"'{was['name']}' gave no IPv4 address" if was else "nothing was on its card") + (
        ": the access point has its card again" if back else ": the access point did not start")


def look(svc, needs: list, ap: dict, card: str) -> str | None:
    """Try to join; the name of the network the box is on then, "" when it is the access point again, None when that did
    not start either. A failed try leaves the choice to NetworkManager: it knows by then what is in range, and starts the
    access point when there is nothing. Only when that gives the box no IPv4 address, the next one gets its try."""
    _note(svc, looked=_uptime(svc))
    name = next(filter(None, (_try(svc, c["uuid"], card) for c in (*needs, ap))), "")
    svc._net_view_invalidate()
    return "" if name == ap["name"] else name or None


def _try(svc, uuid: str, card: str) -> str:
    """Bring `uuid` up on the card: the name of what the box is on then, "" when that is nothing or has no IPv4 address."""
    if svc._nmcli(["connection", "up", uuid, "ifname", card], timeout=UP_S)[0] != 0 and not settled_on(svc, card):
        return ""
    act = with_address(svc, card, time.monotonic() + SETTLE_S)
    return act["name"] if act.get("address") else ""


def with_address(svc, card: str, deadline: float, uuid: str = "") -> dict:
    """`_nm_active` of the card once it is connected with an IPv4 address (in the network `uuid`), else as it is after the
    deadline, without an address that does not count: until 100 NetworkManager can still end the network, and every join has its
    address a moment before. It calls a network with IPv6 alone connected, too; LHPC opens to IPv4 networks only."""
    while True:
        last = time.monotonic() >= deadline                     # before the question: an answer can take longer than what is left
        act = svc._nm_active(only=card)
        if act.get("address") and net_devices.state(svc, card) not in ("100", ""):
            act["address"] = ""
        if (act.get("address") and uuid in ("", act["uuid"])) or last:
            return act
        time.sleep(2.0)


def look_now(svc, ask: bool) -> ActionResult:
    """Look at once, also while a device is on the access point; the detached helper does it. `ask`: return the question
    instead (`data["ask"]`) when there is something to look for."""
    if not (svc._ap_profile() and svc._network_authorized()):
        return ActionResult(False, "network controls are not available on this box")
    stack, err = svc._net_op_lock("network-look", "Wi-Fi")
    if err:
        return ActionResult(False, f"Cannot look for your networks: {err}")
    with stack:
        from . import ap_network  # it imports this module
        if (conns := net_devices.connections(svc)) is None:
            return ap_network.unlisted_refusal("look for your networks")
        ap, act = net_devices.ap_profile(svc, conns), ap_network.active(svc)
        if act is None:
            return ap_network.unread_refusal("look for your networks")
        if not ap or act.get("uuid") != ap["uuid"]:
            return ActionResult(False, "Nothing to look for: the access point does not run, so NetworkManager looks by itself")
        if (needs := needs_ap_card(svc, conns)) is None:
            return ActionResult(False, "Cannot look for your networks: NetworkManager does not describe them; try again")
        if not needs:
            return ActionResult(False, "Nothing to look for: no network with Auto-join needs the access point's Wi-Fi card")
        names = ", ".join(c["name"] for c in needs)
        if ask:
            return ActionResult(True, "Look for your networks now?", data={"ask": True}, details=[
                "  [warn] a look switches the access point off for about half a minute, a good minute for a network that gives "
                "no address, and devices on it lose the connection",
                f"  [then] when the box can join {names}, the access point ends and the box is there: the console answers only "
                "if its settings let that network in. If not, the access point is back, and you join it again"])
        if why := svc._net_hand_over({"op": "look", "uuid": ap["uuid"], "ssid": ap["name"], "allow_console": False}, ""):
            return ActionResult(False, f"Cannot look for your networks: {why}")
    return ActionResult(True, f"Looking for {names} NOW. The access point goes off for about half "
                              "a minute, and is back when none can be joined")


def finish_look(svc, outcome: dict) -> int:
    """The detached helper's part of `look_now`, under its network lock."""
    conns, act = svc._nm_connections(), svc._nm_active()
    ap, needs = net_devices.ap_profile(svc, conns), needs_ap_card(svc, conns)
    if not (ap and needs and act.get("uuid") == ap["uuid"]):
        outcome["error"] = "the networks changed meanwhile; look again"
        return 1
    name = look(svc, needs, ap, act["device"])
    if name is None:
        outcome["error"] = "none of your networks could be joined, and the access point did not start again: switch it off and on"
        return 1
    outcome.update(ok=True, ssid=name)
    return 0


def in_use(svc) -> None:
    """The access point was started by hand: that counts as somebody on it, so the next look waits."""
    _note(svc, seen=_uptime(svc))


def settled_on(svc, card: str) -> str:
    """The network or access point that NetworkManager put on the card after a failed try, "" when there is none in time."""
    deadline = time.monotonic() + SETTLE_S
    while True:
        row = next((d for d in net_devices.read(svc, card)["devices"] if d["device"] == card), {})
        if row.get("state") == "100" and row["network"]:
            return row["network"]
        if time.monotonic() >= deadline:
            return ""
        time.sleep(2.0)


def _unused(svc, card: str) -> bool:
    """Whether the access point provably has no device on it. No `iw`, or one that fails, is no proof."""
    # PATH first, then the sbin folder: a shell-started `lhpc web` can have a PATH without it.
    exe = shutil.which("iw") or "/usr/sbin/iw"
    try:
        r = svc._system.runner.run([exe, "dev", card, "station", "dump"], 10.0)
    except Exception:
        return False
    return getattr(r, "returncode", 1) == 0 and not (getattr(r, "stdout", "") or "").strip()


def _uptime(svc) -> float:
    try:
        return float((svc._system.fs.read_text("/proc/uptime", 128) or "0").split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def _record_path(svc) -> Path:
    return svc._paths.under("state", "network-look.json")


def _record(svc) -> dict:
    """{busy, seen, looked, taken}: the uptime since when a device is on the access point, when the last one was gone, of the
    last look, and of the last `take_card_back`, in this boot. A negative time is none, and one that is still to come is a damaged one."""
    from .lifecycle import current_boot_id
    try:
        rec = json.loads(runtime_fs.read_text_regular(svc._paths, _record_path(svc), max_bytes=512) or "")
        if not current_boot_id() or rec["boot_id"] != current_boot_id():
            return {}
        return {k: float(rec[k]) for k in ("busy", "seen", "looked", "taken") if k in rec and 0 <= float(rec[k]) <= _uptime(svc)}
    except (OSError, PathContainmentError, ValueError, TypeError, KeyError):
        return {}


def _note(svc, **times: float) -> None:
    from .lifecycle import current_boot_id
    try:
        runtime_fs.atomic_write(svc._paths, _record_path(svc), json.dumps(
            {**_record(svc), **times, "boot_id": current_boot_id()}), 0o600)
    except (OSError, PathContainmentError):
        pass
