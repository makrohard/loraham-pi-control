"""Switching the box's access point on, and the access point the Network panel makes on a box without its own.

`lhpc-ap` is a box's own access point, with the home rules of service_network.py. `lhpc-hotspot` is made here from a name
and a password: it is on only after somebody switched it on and off again after a restart, and no other network profile of
the box is changed for it. Both start through the same gate (ap_network.py) and the same detached helper."""
from __future__ import annotations

import re
import socket

from . import ap_network, net_devices
from .service_base import ActionResult

_NO = {"none": "no Wi-Fi card was found", "unmanaged": "NetworkManager does not manage the Wi-Fi card on this box",
       "blocked": "Wi-Fi is switched off on this box", "no-ap": "the Wi-Fi card cannot be an access point"}
_DNSMASQ = ("/usr/sbin/dnsmasq", "/usr/local/sbin/dnsmasq", "/sbin/dnsmasq")       # where NetworkManager looks for it


def question(svc) -> ActionResult:
    """What switching on would do, asked before it. For the panel's access point `data` carries what its page shows:
    `make` (it asks for name and password), the name, its address and the only connection it cuts."""
    name = svc._ap_profile()
    if name == svc.AP_PROFILE or (name and svc._nm_active().get("name") == name):
        return ap_network.question(svc)
    view = svc.network_view()
    return ActionResult(True, "Switch the access point on?", data={
        "restart": False, "own": True, "make": not name, "ssid": view["ap_ssid"] or socket.gethostname(),
        "cuts": view["cuts"], "url": svc._console_url(ap_network.first_host(svc))})


def switch_on(svc, ssid: str, psk: str, allow_console: bool) -> ActionResult:
    """Start the access point through the detached helper; `ssid` and `psk` make the panel's own when the box has none.
    A refusal removes the profile this call made."""
    if not svc._network_authorized():
        return ActionResult(False, "network controls are not available on this box")
    stack, err = svc._net_op_lock("network-ap", "access point")
    if err:
        return ActionResult(False, f"Cannot switch to AP: {err}")
    with stack:
        svc._net_cap_cache = None                           # a failed list may have hidden `lhpc-ap` from the panel
        name = svc._ap_profile() or svc.HOTSPOT_PROFILE
        home = name == svc.AP_PROFILE
        if not home and (refused := _refusal(svc, allow_console)) is not None:
            return refused
        ap = next((c for c in svc._nm_connections() if c["name"] == name and c["type"].startswith("802-11-wireless")), None)
        if ap is not None:
            return _start(svc, name, ap["uuid"], allow_console=allow_console and not home)
        if home:
            return ActionResult(False, "no AP profile found on this box")
        if why := form_problem(ssid, psk):
            return ActionResult(False, why, data={"reason": "invalid-value"})
        uuid, why = _create(svc, ssid)
        if not uuid:
            return ActionResult(False, f"Cannot create the access point: {why}")
        res = _start(svc, name, uuid, psk=psk, allow_console=allow_console, made=True)
        if not res.ok:
            res.summary += ap_network.drop_profile(svc, uuid)
        return res


def form_problem(ssid: str, psk: str) -> str:
    """Why this name or password cannot be an access point's, "" when both can."""
    if not 1 <= len(ssid.encode("utf-8", "replace")) <= 32 or not ssid.isprintable() or ssid != ssid.strip():
        return "The access point's name needs 1 to 32 characters, without a space at either end"
    if not re.fullmatch(r"[!-~]([ -~]{6,61}[!-~])", psk):
        return ("The access point's password needs 8 to 63 characters: letters without accents, digits and signs, "
                "without a space at either end")
    return ""


def _refusal(svc, allow_console: bool) -> ActionResult | None:
    """What stands in the way of the panel's access point before anything is changed, else None."""
    if (refused := ap_network.config_refusal(svc)) is not None:
        return refused
    if why := _NO.get(net_devices.read(svc)["can"]):
        return ActionResult(False, f"Cannot switch the access point on: {why}")
    if not any(svc._system.fs.exists(p) for p in _DNSMASQ):
        return ActionResult(False, "Cannot switch the access point on: NetworkManager needs the package dnsmasq-base for it, "
                                   "which gives the access point's devices their addresses",
                            next_commands=["sudo apt install -y dnsmasq-base"], data={"reason": "dnsmasq-missing"})
    if allow_console and (missing := svc._net_exposure(svc.config().webserver, ap_network.effective(svc))[1]):
        return ActionResult(False, "Cannot open the console to the access point: " + "; ".join(missing)
                                   + ". Change that on the Webserver page, or clear the checkbox",
                            data={"reason": ap_network.REASON_CONSOLE})
    return None


def _create(svc, ssid: str) -> tuple[str, str]:
    """(uuid, "") of the new profile, else ("", why). The settings of the headless image's access point (WPA2 only: with
    WPA1 or WPA3 offered too, a Pi Zero 2 W refuses every device), without its password, which the first start stores."""
    rc, out, err = svc._nmcli([
        "connection", "add", "type", "wifi", "ifname", net_devices.wifi_card(svc), "con-name", svc.HOTSPOT_PROFILE,
        "ssid", ssid, "connection.autoconnect", "no", "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
        "ipv4.method", "shared", "ipv4.addresses", ap_network.set_address(svc),
        "802-11-wireless-security.key-mgmt", "wpa-psk", "802-11-wireless-security.proto", "rsn",
        "802-11-wireless-security.pairwise", "ccmp", "802-11-wireless-security.group", "ccmp",
        "802-11-wireless-security.pmf", "disable"])
    svc._net_cap_cache = None
    m = re.search(r"\(([0-9a-f-]{36})\)", out or "")
    return (m.group(1), "") if rc == 0 and m else ("", (err or out).strip()[:200])


def _start(svc, name: str, uuid: str, *, psk: str = "", allow_console: bool = False, made: bool = False) -> ActionResult:
    """The gates, then the hand-over to the detached helper, which also writes the subnet's address into the profile."""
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
    home, restart = name == svc.AP_PROFILE, svc._nm_active().get("name") == name
    if home and not restart:
        # Clear the preference FIRST (intent file + NM flags) so the watchdog never yanks the box back onto the WLAN
        # after this deliberate switch.
        svc._safe_unlink(svc._net_preferred_path())
        svc._net_apply_preference(svc._nm_connections(), "")
    why = svc._net_hand_over({"op": "ap", "uuid": uuid, "ssid": name, "allow_console": allow_console, "made": made}, psk)
    if why:
        return ActionResult(False, f"Cannot switch: {why} — the box stays on its current network"
                                   + ("; the preferred-network flag was already cleared" if home and not restart else ""))
    url = svc._console_url(ap_network.first_host(svc))
    if home or restart:
        return ActionResult(True, ("Restarting the access point" if restart else "Switching the access point on")
                                  + f" NOW — reconnect your device to '{ap_network.ssid(svc)}' and open {url}")
    return ActionResult(True, "Switching the access point on NOW — join its Wi-Fi"
                              + (f" and open {url}" if allow_console else ""))
