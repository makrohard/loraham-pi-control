"""The stored Wi-Fi networks of the box: where each keeps its password, whether it joins by itself, and a new password.

NetworkManager's profiles are the only store. A change touches that one profile, and a desktop's Wi-Fi menu shows it too."""
from __future__ import annotations

import re

from . import ap_network, ap_switch, net_devices
from .service_base import ActionResult

_SECURITY = "802-11-wireless-security"
FLAGS = f"{_SECURITY}.psk-flags"
_PASSWORD = re.compile(r"[!-~][ -~]{6,61}[!-~]|[0-9A-Fa-f]{64}")
KEPT = {"0": "system", "1": "keyring", "2": "asked", "4": "asked"}      # NetworkManager's flags; 4: not required


def wifi_details(svc, uuids: list) -> dict[str, dict]:
    """{uuid: {password, flags, user, card}} of stored Wi-Fi networks, from one nmcli call. nmcli stops at the first one that is
    gone, so a missing entry means "not known". `password`: "system" (stored for the whole box) | "keyring" (a desktop user's) | "asked" (at every join) |
    "none" (an open network) | "other" (a company login, WEP). `user`: it joins only while this desktop user is logged in, ""
    for a network of the whole box. `card`: the device it is bound to, "" for any."""
    if not uuids:
        return {}
    fields = f"connection.uuid,connection.permissions,connection.interface-name,{_SECURITY}.key-mgmt,{FLAGS}"
    _rc, out, _err = svc._nmcli(["-t", "-f", fields, "connection", "show", *uuids])
    found: dict[str, dict] = {}
    for block in out.split("\n\n"):
        got = {name: value for name, *rest in map(svc._nm_split, block.splitlines()) for value in [":".join(rest)]}
        key, flags = got.get(f"{_SECURITY}.key-mgmt", ""), got.get(FLAGS, "").split(" ")[0]
        if uuid := got.get("connection.uuid", ""):
            found[uuid] = {"flags": flags, "card": got.get("connection.interface-name", ""),
                           "user": got.get("connection.permissions", "").removeprefix("user:").split(":")[0],
                           "password": "none" if key in ("", "owe") else
                           KEPT.get(flags, "other") if key in ("wpa-psk", "sae") else "other"}
    return found


def _stored(svc, uuid: str) -> dict | ActionResult:
    """The stored network with this id, or why it cannot be changed."""
    if not ("forget" in ap_switch.actions(svc) and svc._network_authorized()):
        return ActionResult(False, "network controls are not available on this box")
    if (conns := net_devices.connections(svc)) is None:
        return ap_network.unlisted_refusal("change this network")
    return next((c for c in conns if c["uuid"] == uuid and c["type"].startswith("802-11-wireless")
                 and c["name"] not in (svc.AP_PROFILE, svc.HOTSPOT_PROFILE)),
                ActionResult(False, "no stored Wi-Fi network with that id"))


def set_autojoin(svc, uuid: str, on: bool, ask: bool) -> ActionResult:
    """Whether the box joins this network by itself. `ask`: when switching it off leaves the box no way into a network,
    return the question instead (`data["ask"]`)."""
    stack, err = svc._net_op_lock("network-autojoin", "Wi-Fi")
    if err:
        return ActionResult(False, f"Cannot change Auto-join: {err}")
    with stack:                                             # also the question: two at once would each count on the other's network
        if isinstance(target := _stored(svc, uuid), ActionResult):
            return target
        svc._net_view_invalidate()
        if ask and not on and not svc.network_view()["read"]:   # the question would warn of nothing
            return ap_network.unread_refusal(f"switch Auto-join of '{target['name']}' off")
        if ask and not on and (why := ap_switch.no_way_in(svc.network_view(), target["name"])):
            return ActionResult(True, f"Switch Auto-join of '{target['name']}' off?", data={"ask": True}, details=[f"  [warn] {why}"])
        rc, cerr = 0, ""
        if target["autoconnect"] != on:
            rc, _out, cerr = svc._nmcli(["connection", "modify", uuid, "connection.autoconnect", "yes" if on else "no"])
            svc._net_view_invalidate()
    if rc != 0:
        return ActionResult(False, f"Auto-join of '{target['name']}' was not changed: {cerr.strip()[:200]}")
    return ActionResult(True, f"Auto-join of '{target['name']}' is {'on' if on else 'off'}")


def set_password(svc, uuid: str, psk: str) -> ActionResult:
    """Replace the password of a stored network; the box uses it at the next join."""
    if isinstance(target := _stored(svc, uuid), ActionResult):
        return target
    if not _PASSWORD.fullmatch(psk):        # a line break would be one more command to the editor
        return ActionResult(False, "The password needs 8 to 63 printable ASCII characters without a space at either end, "
                                   "or 64 hexadecimal digits")
    name = target["name"]
    stack, err = svc._net_op_lock("network-password", name)
    if err:
        return ActionResult(False, f"Cannot change the password: {err}")
    with stack:
        got = wifi_details(svc, [uuid]).get(uuid)
        if got is None:
            return ActionResult(False, f"Cannot change the password of '{name}': NetworkManager does not describe it; try again")
        if why := {"none": "it is an open network", "other": "set its login up in the system's own settings"}.get(got["password"]):
            return ActionResult(False, f"'{name}' has no Wi-Fi password to change here: {why}")
        # The editor keeps a password that belongs to a keyring out of the system, so the flags change first.
        moved = got["flags"] != "0"
        if moved and svc._nmcli(["connection", "modify", uuid, FLAGS, "0"])[0] != 0:
            return ActionResult(False, f"The password of '{name}' was not changed: NetworkManager refused it")
        stored = ap_network.store_password(svc, uuid, psk)
        svc._net_view_invalidate()
        if stored:
            return ActionResult(True, f"The password of '{name}' is changed. The box uses it at the next join")
        back = not moved or svc._nmcli(["connection", "modify", uuid, FLAGS, got["flags"]])[0] == 0
    return ActionResult(False, f"The password of '{name}' was not changed: NetworkManager did not store it" + (
        "" if back else ". The network has no password now: enter it again"))
