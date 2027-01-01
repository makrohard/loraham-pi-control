"""Switching the box's access point on and off, and the access point the Network panel makes on a box without its own.

`lhpc-ap` is a box's own access point, with the home rules of service_network.py. `lhpc-hotspot` is made here from a name
and a password, and no other network profile of the box is changed for it. On lets NetworkManager start it by itself when no
network can be joined (ap_fallback.py); "start now" starts it at once. Both pass the same gate (ap_network.py)."""
from __future__ import annotations

import contextlib
import ipaddress
import json
import re
import socket
import time

from . import ap_fallback, ap_network, net_devices, open_network, runtime_fs, webserver
from .paths import PathContainmentError
from .service_base import ActionResult

NOT_POSSIBLE = {"none": "no Wi-Fi card was found", "unmanaged": "NetworkManager does not manage the Wi-Fi card on this box",
                "blocked": "Wi-Fi is switched off on this box", "no-ap": "the Wi-Fi card cannot be an access point"}
_DNSMASQ = ("/usr/sbin/dnsmasq", "/usr/local/sbin/dnsmasq", "/sbin/dnsmasq")       # where NetworkManager looks for it


def question(svc, card: str = "") -> ActionResult:
    """What switching on would do, asked before it, on `card` or on each one its page offers (""). `data`: `cuts`, the only
    connection it cuts; `warns`: it ends the only network the console lets in, or the box may be reachable from neither
    side after it (`same_range`). For the panel's access point also what its page
    shows: `make` (it asks for name and password), the name and its address."""
    name, view = svc._ap_profile(), svc.network_view()
    if name == svc.AP_PROFILE or (name and svc._nm_active().get("name") == name):
        asked = ap_network.question(svc)
        last = "" if asked.data["restart"] else _last_let_in(svc, view, view["card"])
        return ActionResult(True, asked.summary, data={**asked.data, "warns": bool(last or view["same_range"])},
                            details=[*asked.details, *([f"  [warn] {last}"] if last else [])])
    cards = [c for c in net_devices.choice(view, for_ap=True) if card in ("", c["device"])]
    # At most one card carries the box's only connection.
    cuts = next(({"card": c["device"], **cut} for c in cards if (cut := cut_by(view, c["device"]))), {})
    view = {**view, "same_range": ap_network.same_range(svc, view, cards[0]["device"] if len(cards) == 1 else "")}
    details, warns = ap_network.device_notes(view), bool(view["same_range"])
    for d in view["devices"]:
        if d["device"] in [c["device"] for c in cards] and net_devices.connects(d) and d["device"] != cuts.get("card"):
            on = f"on the Wi-Fi card {d['device']} " if len(cards) > 1 else ""
            details.append(f"  [warn] {on}this box leaves the Wi-Fi '{d['network']}' NOW — your session on this network ends")
            if last := _last_let_in(svc, view, d["device"]):
                details, warns = [*details, f"  [warn] {on}{last}"], True
    return ActionResult(True, "Start the access point now?", details=details, data={
        "restart": False, "own": True, "make": not name or bool(_half_made(svc, name)), "ssid": view["ap_ssid"] or socket.gethostname(),
        **open_network.tick(svc, first=True),
        "cards": cards, "cuts": cuts, "warns": warns, "same_range": view["same_range"],
        "url": svc._console_url(ap_network.first_host(svc))})


def on_question(svc, card: str = "") -> ActionResult:
    """What switching on without a start would do: `question` without what a start cuts. With a free Wi-Fi card it starts
    at once, also on the address range of another network."""
    asked, view = question(svc, card), svc.network_view()
    view = {**view, "same_range": asked.data.get("same_range", view["same_range"])}
    data = {"make": False, **asked.data, "cuts": {}, "warns": bool(view["same_range"])}
    return ActionResult(True, "Switch the access point on?", data=data, details=[
        "  [note] what is connected stays connected; it starts by itself when no network with Auto-join can be joined",
        *ap_network.device_notes(view)])


def switch_on(svc, ssid: str, psk: str, allow_console: bool, card: str, without_login,
              now: bool = True, pages=None) -> ActionResult:
    """Switch the access point on; `now`: start it at once through the detached helper. `ssid` and `psk` make the panel's
    own when the box has none, `card` is its Wi-Fi card ("" = the best one), `without_login` and `pages` as in `network_connect`. A
    refusal removes the profile this call made."""
    if not svc._network_authorized():
        return ActionResult(False, "network controls are not available on this box")
    stack, err = svc._net_op_lock("network-ap", "access point")
    if err:
        return ActionResult(False, f"Cannot switch the access point on: {err}")
    with stack:
        if (conns := net_devices.connections(svc)) is None:             # a new one could stand beside a hidden `lhpc-ap`
            return ActionResult(False, "Cannot switch the access point on: NetworkManager does not list this box's "
                                       "networks; try again")
        ap = net_devices.ap_profile(svc, conns)
        svc._net_cap_cache = (ap.get("name", ""), time.monotonic(), ap.get("uuid", ""))     # one answer for everything below
        off = ap_network.switched_on(svc) is None                       # before a start or `bind` changes it
        name = ap.get("name") or svc.HOTSPOT_PROFILE
        home = name == svc.AP_PROFILE
        if (half_made := _half_made(svc, name)) is None:
            return ap_network.unread_refusal("switch the access point on")
        if ap and not half_made and (ssid or psk):                            # two pages asked for a new one, and the other was first
            return ActionResult(False, f"This box has an access point by now ('{ap_network.ssid(svc)}'), so no new one was made")
        if not home:
            here = net_devices.read(svc, card)
            if not here["read"]:                                        # every card looks unmanaged then
                return ap_network.unread_refusal("switch the access point on")
            card = here["card"]
            if (refused := _refusal(svc, allow_console, here["can"], without_login)) is not None:
                return refused
        if ap and not half_made:
            if (stored := ap_network.profile(svc)) is None:
                return ActionResult(False, "Cannot switch the access point on: its profile could not be read; try again")
            was = {"card": stored[0], "address": stored[1], "armed": ap["autoconnect"]}      # no card: "", any
            if home:
                return _start(svc, name, ap["uuid"], was=was, now=now)
            # The gates read the card from the profile, so it moves first and goes back when the start is refused.
            if stored[0] != card and (why := ap_network.bind(svc, ap["uuid"], card)):
                return ActionResult(False, f"Cannot switch the access point on: {why}")
            res = _start(svc, name, ap["uuid"], allow_console=allow_console, without_login=without_login, was=was,
                         now=now, pages=pages)
            if stored[0] != card and not res.ok:
                res.summary += ap_network.put_back(svc, ap["uuid"], was)
            return res if res.ok else _without_rules(svc, res, card, off)
        if why := form_problem(ssid, psk):
            return ActionResult(False, why, data={"reason": "invalid-value"})
        if any(c["name"] == name and c["uuid"] != ap.get("uuid") for c in conns):      # `nmcli` finds it by that name, too
            return ActionResult(False, f"Cannot switch the access point on: this box has another connection named '{name}'. "
                                       "Give that one a different name first")
        if ap and ap_network.drop_profile(svc, ap["uuid"]):
            return ActionResult(False, "Cannot switch the access point on: the profile of an earlier try could not be removed")
        uuid, why = _create(svc, ssid, card)
        if not uuid:
            return ActionResult(False, f"Cannot create the access point: {why}")
        res = _start(svc, name, uuid, psk=psk, allow_console=allow_console, without_login=without_login, made=True, now=now,
                     pages=pages)
        if not res.ok:
            res.summary += ap_network.drop_profile(svc, uuid)
        return res if res.ok else _without_rules(svc, res, card, True)


def _without_rules(svc, res: ActionResult, card: str, off: bool) -> ActionResult:
    """A refused start whose gate may have switched the firewall's AP rules on: off again, unless the refusal asks for
    their apply or says that they could not be saved. `off`: the access point's switch was off before it."""
    if res.data.get("reason") not in ("ap-rules-not-live", "ap-rules-not-saved"):
        res.summary += ap_network.rules_off_again(svc, card, off)
    return res


def _half_made(svc, name: str) -> bool | None:
    """Whether the panel's profile was left behind before it was switched on for the first time: it is made
    anew then, unless it runs. None when NetworkManager does not say whether it does."""
    if name != svc.HOTSPOT_PROFILE or not ap_network.unfinished(svc).exists():
        return False
    return None if (act := ap_network.active(svc)) is None else act.get("name") != name


def form_problem(ssid: str, psk: str) -> str:
    """Why this name or password cannot be an access point's, "" when both can."""
    if not 1 <= len(ssid.encode("utf-8", "replace")) <= 32 or not ssid.isprintable() or ssid != ssid.strip():
        return "The access point's name needs 1 to 32 bytes (a letter with an accent takes two), without a space at either end"
    if not re.fullmatch(r"[!-~]([ -~]{6,61}[!-~])", psk):
        return ("The access point's password needs 8 to 63 printable ASCII characters: letters without accents, digits and "
                "signs, without a space at either end")
    return ""


def _refusal(svc, allow_console: bool, can: str, without_login) -> ActionResult | None:
    """What stands in the way of the panel's access point before anything is changed, else None; `can`: its card's state
    as net_devices.read says it."""
    if (refused := ap_network.config_refusal(svc)) is not None:
        return refused
    if why := NOT_POSSIBLE.get(can):
        return ActionResult(False, f"Cannot switch the access point on: {why}")
    if not any(svc._system.fs.exists(p) for p in _DNSMASQ):
        return ActionResult(False, "Cannot switch the access point on: NetworkManager needs the package dnsmasq-base for it, "
                                   "which gives the access point's devices their addresses",
                            next_commands=["sudo apt install -y dnsmasq-base"], data={"reason": "dnsmasq-missing"})
    if allow_console and (why := open_network.refusal(svc, ap_network.effective(svc), without_login, first=True)):
        return ActionResult(False, f"Cannot open the console to the access point: {why}"
                                   + (" Or clear the tick" if why.startswith((open_network.UNAPPLIED, open_network.UNREAD)) else
                                      ". Change that on the Webserver page, or clear the checkbox"),
                            data={"reason": ap_network.REASON_CONSOLE})
    if allow_console and (why := open_network.busy(svc)):
        return ActionResult(False, f"Cannot open the console to the access point: {why} Or clear the tick",
                            data={"reason": ap_network.REASON_CONSOLE})
    return None


def _create(svc, ssid: str, card: str) -> tuple[str, str]:
    """(uuid, "") of the new profile, else ("", why). The settings of the headless image's access point (WPA2 only: with
    WPA1 or WPA3 offered too, a Pi Zero 2 W refuses every device), without its password, which the first start stores."""
    try:
        runtime_fs.atomic_write(svc._paths, ap_network.unfinished(svc), "", 0o600)
    except (OSError, PathContainmentError) as exc:
        return "", f"its start could not be recorded ({exc})"
    rc, out, err = svc._nmcli([
        "connection", "add", "type", "wifi", "ifname", card, "con-name", svc.HOTSPOT_PROFILE,
        "ssid", ssid, "connection.autoconnect", "no", "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
        "ipv4.method", "shared", "ipv4.addresses", ap_network.set_address(svc),
        "802-11-wireless-security.key-mgmt", "wpa-psk", "802-11-wireless-security.proto", "rsn",
        "802-11-wireless-security.pairwise", "ccmp", "802-11-wireless-security.group", "ccmp",
        "802-11-wireless-security.pmf", "disable"])
    svc._net_cap_cache = None
    m = re.search(r"\(([0-9a-f-]{36})\)", out or "")
    if rc == 0 and m:
        return m.group(1), ""
    return "", (err or out).strip()[:200] + ap_network.drop_profile(svc, svc.HOTSPOT_PROFILE)


def _start(svc, name: str, uuid: str, *, psk: str = "", allow_console: bool = False, without_login=(),
           made: bool = False, was: dict | None = None, now: bool = True, pages=None) -> ActionResult:
    """The gates, then `_stand_by`, or for `now` the hand-over to the detached helper, which also writes the subnet's address
    into the profile. It starts 1.5 s later and gives up while this call still holds the network lock: nothing is asked
    after the hand-over."""
    cidr = ap_network.effective(svc)                        # the subnet that the checks approve, for the helper
    refused = ap_network.ap_start_gate(svc)                 # the candidate subnet first
    if refused is None:                                     # a firewall change may have begun since: an AP its clients
        refused = ap_network.firewall_refusal(svc)          # cannot join strands the operator
    if refused is None and allow_console:
        allowed, why, cmds = svc._net_console_gate()
        if not allowed:
            refused = ActionResult(False, "Cannot switch the access point on yet: the firewall is not verified for the "
                                          f"console, which would not open from it: {why}", next_commands=cmds)
    if refused is not None:
        return refused
    if (act := ap_network.active(svc)) is None:             # no answer is not "the AP is off"
        return ap_network.unread_refusal()
    if not now:
        return _stand_by(svc, uuid, psk, allow_console, without_login, pages, act.get("name") == name)
    home, restart = name == svc.AP_PROFILE, act.get("name") == name
    joins = ap_network.ssid(svc) if home or restart else ""
    why = svc._net_hand_over({"op": "ap", "uuid": uuid, "ssid": name, "allow_console": allow_console,
                              "without_login": list(without_login) if allow_console else [], "made": made, "cidr": cidr, "was": was,
                              "pages": pages}, psk)
    if why:
        return ActionResult(False, f"Cannot switch the access point on: {why} — the box stays on its current network")
    if joins:
        return ActionResult(True, ("Restarting the access point" if restart else "Switching the access point on")
                                  + f" NOW — reconnect your device to '{joins}' and {ap_network.way_in(svc)}")
    return ActionResult(True, "Switching the access point on NOW — join its Wi-Fi"
                              + (f" and open {svc._console_url(ap_network.first_host(svc))}" if allow_console else ""))


def _stand_by(svc, uuid: str, psk: str, allow_console: bool, without_login, pages, runs: bool) -> ActionResult:
    """On without a start: the address and the password into the profile, then NetworkManager may start it by itself, at
    once when its card is free; one that Off has ended waits for the minute watch (`take_card_back`). The console is opened by the detached helper: nginx may restart for it."""
    why = "NetworkManager did not store its password" if psk and not ap_network.store_password(svc, uuid, psk) else \
        ap_fallback.arm(svc, uuid, "" if runs else ap_network.set_address(svc))
    if why:
        return ActionResult(False, f"Cannot switch the access point on: {why}")
    svc._safe_unlink(ap_network.unfinished(svc))
    left = svc._net_hand_over({"op": "console", "uuid": uuid, "ssid": svc._ap_profile(), "allow_console": True,
                               "without_login": list(without_login), "pages": pages}, "") if allow_console else ""
    return ActionResult(True, "The access point is on" + (
        "" if runs else ". It starts by itself when no network with Auto-join can be joined") + (
        f". The console was not opened to it: {left}" if left else ""))


def name_for(svc, ssid: str) -> str:
    """The name of a new profile for the Wi-Fi `ssid`: its own, unless that names the box's access point."""
    return f"{ssid} (Wi-Fi)" if ssid in (svc.AP_PROFILE, svc.HOTSPOT_PROFILE) else ssid


KNOWN = "the box goes back to a Wi-Fi it knows and joins by itself, if one is in range; else it is on no Wi-Fi"
BACK = "the box is back within one to two minutes: on a network it joins by itself, or as its own AP when none is in range"


def way_back(svc, card: str) -> str:
    """What the box's own access point, `lhpc-ap` or the panel's, is for a network on `card` ("": the only one) that ends or
    cannot be joined: `BACK`, "the box's own access point is not touched" when it is on another card, or "" when it does not
    start by itself."""
    if not net_devices.ap_starts(svc, svc._nm_connections()):
        return ""
    own = net_devices.wifi_card(svc) if svc.network_supported() else ap_network._ap_interface(svc)
    return BACK if not (card and own) or card == own else "the box's own access point is not touched"


def _goes_back(svc, uuid: str, card: str, was: dict) -> bool:
    """Whether the box has something to go back to after a join of `uuid` on `card`: `was`, what the join ended (`uuid` itself
    when it was joined once more: then it stays), else its access point."""
    return was["uuid"] != uuid if was else way_back(svc, card) == BACK


UNFINISHED = "the network let the box in, but the connection was not finished in time (often: no IP address)"


def why_not_in(svc, uuid: str, card: str, err: str) -> str:
    """Why a join did not come, asked right after it, before NetworkManager goes on to another network: nmcli's words `err`, except for
    a wrong password. A typed one is tried again until the time is up; with a stored one it only says that secrets are missing.
    NetworkManager itself gives up an address after those 45 seconds, too: once the card has left `uuid`, nobody knows what it was.
    "" when nmcli was cut off just as the box got in: only 100 is connected, before it the network can still fail."""
    state = net_devices.state(svc, card) if err == ap_network.LATE else ""
    if state and svc._nm_active(only=card).get("uuid") != uuid:
        return err
    if state == "100":
        return ""
    if state in ("70", "80", "90"):
        return UNFINISHED
    if state in ("50", "60") or "Secrets were required" in err:
        return "the network did not let the box in: wrong or missing password, or too far away"
    return err


def undo_join(svc, uuid: str, made: bool, card: str, was: dict) -> str:
    """The one way back after a join of `uuid` on `card` that failed or does not count, whatever the reason. The box goes back to
    `was`, what it was on, Wi-Fi or access point: `ap_network.join_again` takes the card for it, also from a network that does not
    end. When that fails, or it was on nothing, an access point that is switched on is next: `uuid` is ended for it, as
    NetworkManager starts that one only on a free card. Without one the box stays in `uuid`, or goes back into it when the try for
    `was` took it off the card, or when it was in it before and the join ended it. Else the profile that the join `made` is removed.
    What to add to the join's message."""
    tried = ap_network.join_again(svc, uuid, was)
    act = ap_network.on_card(svc, card, uuid, was)
    back = way_back(svc, card)
    waits = back == BACK and was.get("uuid") != uuid
    if act and act["uuid"] == was.get("uuid"):
        return (tried and ap_network.back_on(svc, was, act)) + (svc._net_drop_made(uuid) if made else "")
    if not waits:
        if act == {} and was:
            svc._nmcli(["connection", "up", uuid, "ifname", card], timeout=ap_network.UP_S)
            act = ap_network.active(svc, only=card)
        if (tried or not made) and (act is None or act.get("uuid") == uuid):      # None: it may be on
            return tried and f"{tried} — the box stays on that network"
    left = svc._net_drop_made(uuid) if made else ""                     # it ends with its profile
    if waits and not made:
        if not act:                                                     # NetworkManager can choose `uuid` again, by its Auto-join
            ap_fallback.settled_on(svc, card)
            act = ap_network.active(svc, only=card)
        if (act is None or act.get("uuid") == uuid) and svc._nmcli(["connection", "down", uuid], timeout=30.0)[0] != 0 \
                and svc._nm_active(only=card).get("uuid") == uuid:
            return f"{tried} — the box could not leave that network"
    return f"{tried} — {back or KNOWN}{left}"


def end_join(svc, uuid: str, made: bool, card: str, was: dict, opened: bool, outcome: dict) -> int:
    """The end of a join that has its address, and the helper's exit code. With the tick it counts only when LHPC is
    `opened` there: else `undo_join`, when the box has something to go back to."""
    if not opened and _goes_back(svc, uuid, card, was):
        outcome.update(ok=False, error=f"Not all could be opened to that network: {outcome['console_detail']}"
                                       + undo_join(svc, uuid, made, card, was))
        return 1
    # Only now: a new profile with Auto-join starts at once, without its password; and after a power cut before LHPC is open
    # there, the access point starts.
    if svc._nmcli(["connection", "modify", uuid, "connection.autoconnect", "yes"])[0] != 0:
        outcome["note"] = "join this network again, else the box does not join it by itself: that could not be stored"
    return 0


def join_details(svc, label: str, new: bool, find: str, act: dict, card: str) -> list:
    """What the question before a join says while the box's own access point does not run on that card, or the box has none.
    `act`: what is on there now."""
    view, back = svc.network_view(), way_back(svc, card)
    alone = act and not view["ap_auto"] and not any(c["name"] != label for c in joins(view)) \
        and net_devices.only_connection(view["devices"], act["device"], set())
    ap = act.get("name") == svc.HOTSPOT_PROFILE
    here = "its access point" if ap else f"'{act['name']}'" if act else ""
    leaves = "the access point goes off, and devices on it are cut off" if ap else f"this box leaves the Wi-Fi {here}" if act else ""
    first = f"the box goes back to {here}; if that fails, " if act and back == BACK else ""
    return [*([f"  [warn] {leaves}"] if leaves else []), find,
            *([f"  [later] from then on the box joins '{label}' by itself"] if new and not view["home"] else []),
            f"  [fails] {first}{back}" if back else
            f"  [warn] if the join fails and LHPC cannot go back to '{act['name']}', this box has no connection" + (
                f": it joins {person} only while somebody is logged in at it" if (person := _with_login(view, label)) else
                " unless it joins another network by itself, which NetworkManager does not tell" if _undescribed(view, label) else
                ": it joins no other network by itself") if alone else
            f"  [fails] {KNOWN}"]


def actions(svc) -> set:
    """The panel's actions on this box, by their route names; the buttons and the routes follow it."""
    if svc.network_supported():
        return {"scan", "connect", "autojoin", "password", "forget", "look", "ap", "ap-on", "ap-cidr", "ap-off"}
    view = svc.network_view()
    return ({"scan", "connect", "autojoin", "password", "forget"} if view["can"] in ("ok", "no-ap") else set()) | (
        {"ap", "ap-on", "ap-cidr", "ap-off", "ap-remove", "look"} if view["ap"] else {"ap", "ap-on"} if view["can"] == "ok" else set())


def joins(view: dict, logged_in: bool = False) -> list[dict]:
    """The stored Wi-Fi networks the box joins by itself: with Auto-join, and bound to no card or to one that is there. A
    network joined on a USB stick is bound to it, and never comes back without it. One that asks for its password at every
    join needs a person; one of a desktop user, or with its password in that user's keyring, counts only when somebody is
    `logged_in` at the box. One whose password's place NetworkManager does not tell ("") does not count."""
    cards = {d["device"] for d in view["devices"] if d["kind"] == "wifi"}
    return [c for c in view["stored"] if c["autoconnect"] and (not c["card"] or c["card"] in cards)
            and c["password"] not in ("asked", "") and (logged_in or not (c["user"] or c["password"] == "keyring"))]  # noqa: S105  # where it is kept


def _undescribed(view: dict, goes: str = "") -> list[str]:
    """The networks with Auto-join, besides `goes`, that NetworkManager did not describe: nobody knows whether the box joins them."""
    return [c["name"] for c in view["stored"] if c["autoconnect"] and c["password"] == "" and c["name"] != goes]


def cut_by(view: dict, card: str) -> dict:
    """`net_devices.only_connection` that an access point on `card` cuts; with `login` when it comes back by itself only
    while somebody is logged in at the box."""
    cut = net_devices.only_connection(view["devices"], card, {c["name"] for c in joins(view, logged_in=True)})
    if cut and not cut["joins"] and cut["network"] in _undescribed(view):
        cut["joins"] = None                                 # it was not described, so nobody knows
    login = cut.get("joins") and cut["network"] not in [c["name"] for c in joins(view)]
    return {**cut, "login": True} if login else cut


def _with_login(view: dict, goes: str = "") -> str:
    """The names of the networks that the box joins only while somebody is logged in at it, besides `goes`; ""
    while NetworkManager did not describe another one, which the box may join without anybody."""
    if _undescribed(view, goes):
        return ""
    alone = joins(view)
    return " or ".join(c["name"] for c in joins(view, logged_in=True) if c not in alone and c["name"] != goes)


NOT_TOLD = "NetworkManager does not answer, so LHPC cannot say whether the box connects by itself after a restart"
SILENT = "Nothing was changed: NetworkManager does not answer; try again in a minute"


def _back_after_restart(view: dict) -> bool:
    """Whether the box's own `lhpc-ap` starts after a restart, also after Off: its card is there and can be an access point."""
    return view["home"] and view["can"] == "ok"


def only_until_lost(view: dict) -> str:
    """The warning that the box is connected only by Wi-Fi networks it does not join by itself: gone after a restart, unless
    another one is in range then. "" otherwise, and with `lhpc-ap`, which is back then. A cable that NetworkManager does not
    manage has the network ""."""
    here = {d["network"] for d in view["devices"] if net_devices.connects(d) and not net_devices.has_ap(view, d)}
    known = {c["name"] for c in joins(view)}
    if _back_after_restart(view) or not here or here & known or here - {c["name"] for c in view["stored"]}:
        return ""
    if _undescribed(view):
        return NOT_TOLD
    names, unless = " or ".join(sorted(here)), f", unless {' or '.join(sorted(known))} is in range" if known else ""
    if here <= {c["name"] for c in joins(view, logged_in=True)}:
        return (f"the box joins {names} only while somebody is logged in at it: after a restart it cannot be reached without a "
                f"cable until then{unless}")
    return (f"the box does not join {names} by itself: once that connection is lost, or after a restart, it cannot be reached "
            f"without a cable{unless}")


def store_completed(svc, outcome: dict | None) -> None:
    """The result of a join whose Apply the minute watch has completed, stored under the caller's lock of the network
    operations: no join ends meanwhile, and one that has ended since keeps its own."""
    if outcome and svc._net_outcome().get("finished_uptime") == outcome.get("finished_uptime"):
        with contextlib.suppress(OSError, PathContainmentError):
            runtime_fs.atomic_write(svc._paths, svc._net_outcome_path(), json.dumps(outcome), 0o600)
        svc._net_view_invalidate()


def after_restart(svc) -> str:
    """The warning before Reboot. While the access point runs: the networks that can come before it after the restart, and
    that its switch is off. Else `only_until_lost`, unless it starts then; for a box on Wi-Fi also that NetworkManager does not tell."""
    svc._net_view_invalidate()                              # a cable may have been pulled since the question
    view = svc.network_view()
    alone = {c["uuid"] for c in joins(view, logged_in=True)} - {c["uuid"] for c in joins(view)}      # not before somebody logs in
    off = ("the access point does not start after the restart: its switch is off"
           if view["read"] and view["mode"] == "ap" and not view["ap_auto"] and not _back_after_restart(view) else "")
    if first := " or ".join(c["name"] for c in view["looks"] if c["uuid"] not in alone):
        return (f"after the restart the box may join {first} instead of starting the access point: the console answers there "
                f"only if its settings let that network in{'. If none is in range, ' if off else ''}{off}")
    if view["ap_auto"]:
        return ""
    if not view["read"] and svc._nm_installed() and any(d["kind"] == "wifi" and d["address"] for d in view["devices"]):
        return NOT_TOLD
    return only_until_lost(view) or off


def no_way_in(view: dict, goes: str) -> str:
    """The red warning before Auto-join off, Forget and a new password of the network `goes`: "" while the box still
    gets into a network without it: a Wi-Fi it joins by itself, its access point, or another connection that does not end for good."""
    if any(c["name"] != goes for c in joins(view)) or (view["ap"] and (view["ap_auto"] or view["mode"] == "ap")):
        return ""
    if any(net_devices.connects(d) and d["network"] != goes for d in view["devices"]):
        left = only_until_lost({**view, **{key: [r for r in view[key] if r[name] != goes] for key, name in (
            ("stored", "name"), ("devices", "network"))}})
        return left[:1].upper() + left[1:]
    person, off = _with_login(view, goes), ", and the access point is off" if view["ap"] else ""
    first, then = (f"The box joins {person} only while somebody is logged in at it", "While nobody is, it") if person else (
        "NetworkManager does not tell whether the box joins another network by itself",
        "If it does not, without a cable the box then") if _undescribed(view, goes) else (
        "No other network that this box can join has Auto-join on", "Without a cable the box then")
    return f"{first}{off}. {then} has no connection" + (" without a cable" if person else "")


def _comes_back(view: dict, card: str) -> list:
    """The stored Wi-Fi networks the box joins by itself once `card` is free; one that is joined already, or bound to the
    other card while that has a network, is no new way to the box."""
    busy = {d["device"] for d in view["devices"] if d["network"] and d["device"] != card}
    return [c["name"] for c in joins(view) if not c["active"] and c["card"] not in busy]


def forget_question(svc, name: str, uuid: str) -> ActionResult | None:
    """Asked before the network `name` is forgotten while the box uses it: what the box does then. Of another one only
    `no_way_in`, and None without that; a refusal when NetworkManager does not say."""
    listed = svc._nmcli(svc._NM_ACTIVE)[:2]
    if listed[0] != 0:
        return ap_network.unread_refusal(f"forget '{name}'")
    svc._net_view_invalidate()
    act, view = svc._nm_active(listed, only=uuid), svc.network_view()
    if not act:
        if not view["read"]:
            return ap_network.unread_refusal(f"forget '{name}'")
        why = no_way_in(view, name) if name in _undescribed(view) or any(c["uuid"] == uuid for c in joins(view, logged_in=True)) else ""
        return ActionResult(True, f"Forget '{name}'?", data={"ask": True}, details=[f"  [warn] {why}"]) if why else None
    card = act["device"]
    then = ("the box is back as its own AP then" if way_back(svc, card) == BACK else
            "it is the box's only connection" if net_devices.only_connection(view["devices"], card, set()) else
            no_way_in(view, name))                          # what is left may end for good
    here = [d for d in view["devices"] if net_devices.connects(d)]
    closed = _console_closed(svc, next((d["address"] for d in here if d["device"] == card), ""),
                             [d for d in here if d["device"] != card])
    known = " or ".join(_comes_back(view, card))
    return ActionResult(True, f"Forget '{name}'?", data={"ask": True}, details=[
        "  [warn] the box uses this network now: the connection ends, and its password is deleted",
        *(f"  [warn] {what}" for what in (then, closed, open_network.kept(svc)) if what),
        *([f"  [then] if {known} is in range, the box joins it by itself instead; the console answers there only if its settings "
           "let that network in"] if known else [])])


def warnings(details: list) -> str:
    """The red warnings of a question and what brings the box back, for its yes to carry back."""
    return " ".join(line.strip() for line in details if "[warn]" in line or "[then]" in line)


def warns_anew(details: list, warned: str) -> bool:
    """Whether a question warns now of something else than `warned`, which was answered with yes."""
    return "[warn]" in (now := warnings(details)) and now != warned


def on_warning(view: dict) -> str:
    """The command's line for `cuts`, which the page words itself; "" while another connection of the box stays."""
    if not (cut := view["cuts"]):
        return ""
    return f"this cuts {cut['network']}, the only connection of this box" + (
        ", which does not connect again by itself" if cut["joins"] is False else
        ", which connects again by itself only while somebody is logged in at it" if cut.get("login") else "")


def _last_let_in(svc, view: dict, card: str) -> str:
    """The start's own words for `_console_closed`, when the network on `card` ends."""
    here = [d for d in view["devices"] if net_devices.connects(d)]
    ends = next((d for d in here if d["device"] == card), None)
    if not ends or not (closed := _console_closed(svc, ends["address"], [d for d in here if d is not ends])):
        return ""
    if not webserver.read_applied(svc._paths):
        return closed
    return f"this cuts {ends['network'] or ends['device']}, the only network the console lets in"


def _console_closed(svc, own: str, others: list) -> str:
    """What to know before the connection with the address `own` ends while `others` stay: the console lets no device
    in there, or it is not known which it lets in. "" when it lets one in, when there is none, or when it does not answer on
    `own` either."""
    known = webserver.read_applied(svc._paths) or not svc.config().webserver.remote_exposed
    if not others or any(ap_network.console_open_to(svc, d["address"], any_device=True) for d in others) or (
            known and own and not ap_network.console_open_to(svc, own, any_device=True)):
        return ""
    nets = " or ".join(str(ipaddress.ip_interface(d["address"]).network) for d in others)
    if not known:
        return (f"it is not known whether the console lets {nets} in: what the web server runs with was not recorded. Press "
                "Apply on the Webserver page first")
    return (f"the console does not let {nets} in, so you cannot open it from there. To change that first, add that network "
            "to its Allowed CIDRs on the Webserver page and press Apply")


def _off_warning(svc, view: dict, others: list, remove: bool) -> str:
    """The red warning before the running access point ends, "" while one of the box's other connections (`others`) is on a
    network the console lets in, or when it does not let the access point in either. A stored Wi-Fi does not count: it can
    be out of range."""
    if others:
        if not (why := _console_closed(svc, view["active"].get("address"), others)):
            return ""
    else:
        back = " or ".join(_comes_back(view, view["active"].get("device")))
        person = "" if back else _with_login(view)
        why = ("it is the only way to this box right now: " + (
            f"unless {back} is in range," if back else
            f"unless {person} is in range and somebody is logged in at the box," if person else
            "NetworkManager does not tell whether the box joins a Wi-Fi by itself then; if not," if _undescribed(view) else "from then on")
               + " this box cannot be reached over a network" + (" until you restart it" if view["home"] else ""))
    # After Remove, `--ap start` makes a new access point, and the console stays closed to that one.
    return (f"{why}. To get back in, {'use the box itself' if remove else 'run lhpc network --ap start on the box'}: over SSH "
            "on a network cable, or with a screen and keyboard")


def switch_off(svc, *, remove: bool, apply: bool, warned: str | None = None) -> ActionResult:
    """Switch the access point off through the detached helper; `remove` also deletes the panel's own. Never refused for
    being the only way to the box: the question warns. `warned`: the warning that was answered with yes; with another one
    now, as a cable was pulled since, the question comes again. None: a yes to any."""
    name = svc._ap_profile()
    if not (name and svc._network_authorized()):
        return ActionResult(False, "network controls are not available on this box")
    if remove and name == svc.AP_PROFILE:
        return ActionResult(False, "the box's own access point cannot be removed")
    stack, err = svc._net_op_lock("network-ap-off", name)
    if err:
        return ActionResult(False, f"Cannot switch the access point off: {err}")
    with stack:                                             # also the question, see wifi_profiles.set_autojoin
        svc._net_view_invalidate()
        view = svc.network_view()
        if not (view["read"] and (view["ap"] or apply)) and not (apply and warned is None):      # it would warn of nothing
            return ap_network.unread_refusal("remove the access point" if remove else "switch the access point off")
        on = view["mode"] == "ap"
        if view["read"] and not (on or view["ap_auto"] or view["ap_gone"] or remove):
            return ActionResult(True, "The access point is off already", data={"done": True})
        if not apply or warned is not None:
            asked = _off_question(svc, view, remove, on)
            if not apply or asked.data["warns"] not in ("", warned):
                return asked
        uuid = net_devices.ap_profile(svc, svc._nm_connections()).get("uuid", "")
        why = "its profile is gone" if not uuid else svc._net_hand_over(
            {"op": "remove" if remove else "off", "uuid": uuid, "ssid": name, "allow_console": False}, "")
    if why:
        return ActionResult(False, f"Cannot switch the access point off: {why}")
    return ActionResult(True, "Removing the access point NOW" if remove else "Switching the access point off NOW")


def _off_question(svc, view: dict, remove: bool, on: bool) -> ActionResult:
    others = [d for d in view["devices"] if net_devices.connects(d) and d["device"] != view["active"].get("device")]
    details, back, warn = [], _comes_back(view, view["active"].get("device")), _off_warning(svc, view, others, remove) if on else ""
    if on:
        details.append(f"  [warn] devices on the Wi-Fi '{view['ap_ssid']}' are cut off")
        details += [f"  [then] the box stays connected: {d['label']} {d['address']}" for d in others]
        if back:
            details.append(f"  [then] the box joins its usual Wi-Fi by itself if it is in range: {', '.join(back)}; the "
                           "console answers there only if its settings let that network in")
        if others and not back and all(d["kind"] == "cable" for d in others):
            details.append("  [warn] leave the cable plugged in: without it this box cannot be reached over a network"
                           + (" until you restart it" if view["home"] else ""))
        if warn:
            details.append(f"  [warn] {warn}")
    if gone := only_until_lost(view):
        details.append(f"  [warn] {gone}")
    if remove:
        details.append("  [remove] its name and password are deleted, its network is taken out of the Allowed CIDRs of the "
                       "console and of the stack pages (a wider entry stays, and so does its own while another connection of "
                       "the box is in that network; an address range it had before stays too: take that out by hand), and the firewall's AP rules for it are switched off")
    else:
        details.append("  [note] it is on again after a restart if " + (
                       "no network with Auto-join takes its Wi-Fi card" if _back_after_restart(view) else
                       "its Wi-Fi card can be used then and no network with Auto-join takes it") if view["home"] else
                       "  [note] it stays off until you switch it on again, also after a restart, and so do the firewall's AP rules")
    return ActionResult(True, "Remove the access point?" if remove else "Switch the access point off?", details=details,
                        data={"runs": on, "warns": " ".join(filter(None, (warn, gone)))})


def finish_off(svc, uuid: str, remove: bool, outcome: dict) -> int:
    """The detached helper's part of `switch_off`, under its network lock."""
    done, home = "removed" if remove else "switched off", svc.network_supported()
    read, act = ap_network.profile(svc), ap_network.active(svc)
    try:                                                    # what the clean-up needs is gone with the profile
        iface, own = (read or ("", ""))[0], ipaddress.ip_interface((read or ("", ""))[1].split(",")[0])
        if (act or {}).get("uuid") == uuid and act.get("address"):      # it runs: a new subnet may wait in the profile
            own = ipaddress.ip_interface(act["address"])
    except ValueError:
        if not home:
            outcome["error"] = f"the access point was not {done}: NetworkManager does not say its network; try again"
            return 1
    if not home and not iface:                              # a profile changed by hand: the card it runs on, or that of its rules
        iface = act["device"] if (act or {}).get("uuid") == uuid else svc.config().firewall.ap_interface
    if not remove and (why := ap_fallback.disarm(svc, uuid, home)):
        outcome["error"] = f"the access point was not switched off: {why}"
        return 1
    if not remove:
        act = ap_network.active(svc)                        # it may have started by itself before `disarm`
    rc, err = 0, ""
    if remove or act is None or act.get("uuid") == uuid:
        rc, _out, err = svc._nmcli(["connection", "delete" if remove else "down", uuid], timeout=30.0)
    svc._net_cap_cache = None
    if rc != 0:
        half = "" if remove or home else "does not start by itself from now on, but it "      # `disarm` is stored
        outcome["error"] = f"the access point {half}could not be {done}: {err.strip()[:300]}"
        return 1
    outcome["ok"] = True
    if remove:
        left = _close_to(svc, iface, own)
    else:                                                   # `lhpc-ap` is back after a restart and needs its rules then
        still = None if home else ap_network.ap_rules_follow(svc, False, iface, str(own.network))
        left = still.summary if still else ""
    if left:
        outcome["note"] = left
    return 0


def _close_to(svc, iface: str, own: ipaddress.IPv4Interface) -> str:
    """Close what was open to the network of a removed access point (`own`: its address): the web pages, unless another
    connection of the box is in that network, whose devices they let in too, and its firewall rules. "" or what is left to
    do by hand."""
    net = str(own.network)
    shared = next((d for d in net_devices.read(svc)["devices"] if d["address"] and (d["device"], d["address"]) != (iface, str(own))
                   and ipaddress.ip_interface(d["address"]).ip in own.network), None)
    problems = ([f"check the Allowed CIDRs on the Webserver page: {net} was not taken out of them, because "
                 f"{shared['label']} ({shared['device']}) is in it too"] if shared else _close_pages(svc, net))
    if (left_on := ap_network.ap_rules_follow(svc, False, iface, net)) is not None:
        problems.append(left_on.summary)
    return "; ".join(problems)


def _close_pages(svc, net: str) -> list[str]:
    """Take `net` out of the console's and the stack pages' Allowed CIDRs; what is left to do by hand. A page that let only
    this network in goes back to the box itself."""
    from . import config
    problems, changed, waits = [], False, ""
    try:
        # An Apply would open what is only saved, too; without a record of one, nobody knows whether that is the case.
        waits = open_network.no_record(svc) or open_network.why_not(svc, first=True)
        with config.config_lock(svc._paths):
            cfg = config.load_config(svc._paths)
            if cfg.unreadable:                                          # its defaults do not name `net`
                raise config.ConfigError(f"config/local.toml cannot be read; {config.compare_with(svc._paths)}")
            if net in cfg.webserver.allowed_cidrs:
                left, changed = [c for c in cfg.webserver.allowed_cidrs if c != net], True
                config.save_webserver_config(svc._paths, allowed_cidrs=left, hold_lock=False,
                                             **({} if left else {"bind": "127.0.0.1", "remote_exposed": False}))
            for page, web in (cfg.stackweb or {}).items():
                if net in web.allowed_cidrs:
                    left, changed = [c for c in web.allowed_cidrs if c != net], True
                    config.save_stackweb_config(svc._paths, page, allowed_cidrs=left, hold_lock=False,
                                                **({} if left else {"mode": "local"}))
    except (config.ConfigError, OSError, PathContainmentError) as exc:
        problems.append(f"{net} could not be taken out of every page's Allowed CIDRs ({exc}): check them on the Webserver page")
    svc._invalidate_config()
    if changed and waits:
        problems.append(f"the web pages may still let {net} in: web server settings are saved and not applied. Press Apply on "
                        "the Webserver page")
    elif changed and not (res := svc.webserver_apply()).ok:
        problems.append(f"the web pages still let {net} in ({res.summary}): press Apply on the Webserver page")
    return problems
