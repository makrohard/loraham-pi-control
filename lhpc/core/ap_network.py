"""The access point's IPv4 subnet as one setting (`[network] ap_cidr`), its apply, and the AP start's firewall gate.

The setting drives the AP profile's `ipv4.addresses` (<first host>/<prefix>), the firewall's AP subnet and the
"open https://<first host>:8443" hint. The apply moves `[firewall] ap_cidr` with the setting when it equals the
previous effective setting and keeps one that differs; one that happens to equal it moves too, because nothing
records who saved it. The AP start saves the candidate to the firewall only when nothing is saved; its gate then
requires the saved firewall AP subnet to equal the candidate, with the rules live, and the console to let the new
subnet in when it lets the old one in. The gate only decides: the detached helper repeats its checks, writes the AP
profile (`start`) and tries to go back to the old address when the new one does not come up.
"""
from __future__ import annotations

import ipaddress
import socket
import time
from pathlib import Path

from . import ap_fallback, ap_subnet, net_devices, open_ports, webserver
from . import config as cfgmod
from .service_base import ActionResult

AP_CIDR_CONFIRM = "change-ap-subnet"
REASON_DIFFERS = "ap-firewall-subnet-differs"
REASON_CONSOLE = "console-not-reachable"
REASON_UNREAD = "wifi-state-unread"
# NetworkManager's own for a shared profile that names none, unless that network is taken: then it is 10.42.1.1/24 or on.
NM_ADDRESS = "10.42.0.1/24"
# The limits of the start's nmcli calls and of its wait for the address, on the way back too. When every one of them runs out,
# the pending record's NET_PENDING_TTL_S can pass before the end; the network lock, held throughout, keeps others out then.
READ_S, MODIFY_S, UP_S, ADDRESS_WAIT_S = 5.0, 15.0, 45.0, 10.0
LATE = f"NetworkManager did not finish within {UP_S:.0f} seconds"


def effective(svc) -> str:
    """The effective subnet text: the setting, else the default."""
    return svc.config().network.ap_cidr


def _name(svc) -> str:
    """The box's access point profile (`_ap_profile`); `lhpc-ap` on a box without one, where every read of it fails."""
    return svc._ap_profile() or svc.AP_PROFILE


def _key(svc) -> str:
    """What names that profile for nmcli: its uuid, as another connection of the box can have its name."""
    return net_devices.ap_known(svc)[2] or svc.AP_PROFILE


def fw_ap_live(svc, iface: str, cidr: str) -> bool:
    """The AP rules for (iface, cidr) are in force: the root helper's fresh, verified receipt
    is for the candidate it accepted, and that candidate enables exactly this AP. Unrelated
    firewall changes (a saved intent not yet applied, a stale helper revision) do not count
    against the AP, and every unreadable or mismatched piece reads as not live."""
    from . import firewall as _fw
    from .service_firewall import _read_root_json
    receipt = svc._fw_read_receipt()
    if not receipt or receipt.get("verdict") != "verified" or not svc._fw_receipt_fresh(receipt):
        return False
    try:
        accepted = _read_root_json(_fw.SNAPSHOT_DEST, _fw.MAX_SNAPSHOT_BYTES)["candidate"]
        if _fw.intent_hash(accepted) != receipt.get("intent_hash"):
            return False
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
    return accepted.get("ap") == {"enabled": True, "interface": iface, "cidr": cidr}


def first_host(svc) -> str:
    return str(ap_subnet.first_host(ap_subnet.validate(effective(svc))))


def set_ap_cidr(svc, value: str, confirm: str) -> ActionResult:
    """`_set_ap_cidr`; the Network panel then reads the subnet anew, whatever came of it."""
    try:
        return _set_ap_cidr(svc, value, confirm)
    finally:
        svc._net_view_invalidate()


def _set_ap_cidr(svc, value: str, confirm: str) -> ActionResult:
    """The one apply both surfaces call (console and `lhpc network --ap-cidr`): the confirm phrase first, then
    the value; stores the setting and moves the firewall's AP subnet when it was following the setting."""
    if confirm != AP_CIDR_CONFIRM:
        return ActionResult(False, f"Not changed: type the confirm phrase '{AP_CIDR_CONFIRM}' to change the AP "
                                   "subnet", data={"reason": "confirm-phrase"})
    try:
        cfg = svc.config()
    except cfgmod.ConfigError as exc:
        return _recover(svc, value, exc)        # only the default, from a broken state: the recovery needs no gate
    if not svc._network_authorized():        # the gate of every network write
        if svc.network_view()["silent"]:
            return unlisted_refusal("change the AP subnet")
        return ActionResult(False, "Not changed: network controls are not available on this box",
                            data={"reason": "not-authorized"})
    if (conns := net_devices.connections(svc)) is None:
        return unlisted_refusal("change the AP subnet")
    if cfg.unreadable or not cfg.network.valid:
        return ActionResult(False, "Not changed: config/local.toml cannot be read, so network.ap_cidr is unknown; "
                                   + cfgmod.compare_with(svc._paths), data={"reason": "config-unreadable"})
    previous = cfg.network.ap_cidr
    try:
        wanted = ap_subnet.DEFAULT if value == "default" else str(ap_subnet.validate(value))
    except ap_subnet.ApSubnetError as exc:
        return ActionResult(False, f"Not changed: {exc}", data={"reason": "invalid-value"})
    if wanted == previous:
        return ActionResult(True, f"The AP subnet is already {wanted}: nothing changed")
    # An access point that is there would start with nobody let in; before the first one there is no way in to keep.
    if net_devices.ap_profile(svc, conns) and (refused := console_refusal(svc, wanted)) is not None:
        return refused
    try:
        stored = cfgmod.set_network(svc._paths, ap_cidr=value)
    except (ap_subnet.ApSubnetError, cfgmod.ConfigError, OSError) as exc:
        return ActionResult(False, f"Not changed: {exc}", data={"reason": "invalid-value"})
    svc._invalidate_config()
    fw = cfg.firewall                           # as read above: another read could fail and give the defaults
    details, live = [f"  [setting] network.ap_cidr = {stored}"], False
    if fw.ap_cidr and fw.ap_cidr == previous:
        try:
            res = svc.firewall_configure(ap_enabled=fw.ap_enabled, ap_interface=fw.ap_interface, ap_cidr=stored)
        except cfgmod.ConfigError as exc:       # a stack's settings file that does not read
            res = ActionResult(False, str(exc))
        svc._invalidate_config()
        if not res.ok:                          # the setting goes back, so the two never disagree
            try:
                cfgmod.set_network(svc._paths, ap_cidr="default" if previous == ap_subnet.DEFAULT else previous)
            except (ap_subnet.ApSubnetError, cfgmod.ConfigError, OSError) as exc:
                svc._invalidate_config()
                return ActionResult(False, f"The firewall's AP subnet could not follow ({res.summary}) and the setting "
                                           f"could not be set back ({exc}): network.ap_cidr is {stored}, the firewall's "
                                           "AP subnet may differ", details=res.details,
                                    next_commands=[f"lhpc network --ap-cidr {previous} --confirm-phrase "
                                                   f"{AP_CIDR_CONFIRM}"], data={"reason": "rollback-failed"})
            svc._invalidate_config()
            return ActionResult(False, f"Not changed: the firewall's AP subnet could not follow ({res.summary}); the "
                                       f"AP subnet stays {previous}", details=res.details,
                                data={"reason": "firewall-not-followed"})
        live = svc.firewall_status().get("live_ok")
        details.append(f"  [firewall] the AP subnet follows: {previous} -> {stored}"
                       + ("" if live else " (apply the firewall to make it live)"))
    elif fw.ap_cidr:
        details.append(f"  [firewall] the AP subnet {fw.ap_cidr} was chosen apart from the setting and is kept; the "
                       "AP start refuses until they agree")
    return ActionResult(True, f"AP subnet set to {stored}; {_bring_to_the_ap(svc)}",
                        details=details, next_commands=[] if live else svc._fw_apply_lines())


def follow_subnet(svc) -> str:
    """Put the set subnet into the profile of an access point that NetworkManager starts by itself, from that profile, once
    the console and the firewall let its devices in there: at the change, else in the minute watch. "" or why not."""
    if not (svc.network_supported() or net_devices.ap_profile(svc, svc._nm_connections()).get("autoconnect")):
        return "switch the access point on to apply it"
    if (profile(svc) or ("", ""))[1] == set_address(svc):
        return ""
    if (console_refusal(svc, effective(svc)) or firewall_refusal(svc)) is not None:
        return "the access point takes it once the firewall's rules for it are live"
    return _set_address(svc, set_address(svc))


def watch(svc, conns: list) -> str:
    """The minute watch's part for the access point, in words: its rank, the look, and a new subnet that waited for the
    firewall's rules. The subnet comes last: a bad one in the settings raises, and the look goes on without it."""
    if why := ap_fallback.follow(svc, conns):               # no look while the way back is not sure
        return f"the access point is not on standby: {why}"
    looked = ap_fallback.look_when_due(svc, conns)
    if svc._fw_integration_state() != "absent":             # without a firewall a change reached the profile at once
        follow_subnet(svc)
    return looked


def _bring_to_the_ap(svc) -> str:
    """The stored subnet on its way to the box's Wi-Fi, in words."""
    waits, act = follow_subnet(svc), svc._nm_active()
    if due := restart_due(svc, act):                        # one that runs keeps its own until it is started again
        return f"the box's Wi-Fi stays on {due['old']} until you restart the AP: `lhpc network --ap start`, or the Network panel"
    if act.get("name") == _name(svc):
        return ("the box's Wi-Fi already runs on it" if act.get("address") else
                "the address that the box's Wi-Fi has now is not known: look at the Network panel in a minute")
    return waits or "the access point takes it at its next start"


def _recover(svc, value: str, exc: Exception) -> ActionResult:
    """The configuration does not load (for one, a bad stored network.ap_cidr): only `default` is applied, by
    clearing the key through the local-table writer, which never loads the effective configuration. The previous
    subnet is unknown, so the firewall's AP subnet is left as it is."""
    if value != "default":
        return ActionResult(False, f"Not changed: the configuration does not load: {exc}",
                            next_commands=[f"lhpc network --ap-cidr default --confirm-phrase {AP_CIDR_CONFIRM}"],
                            data={"reason": "config-unreadable"})
    try:
        cfgmod.set_network(svc._paths, ap_cidr="default")
    except (cfgmod.ConfigError, OSError) as exc2:
        return ActionResult(False, f"Not changed: {exc2}", data={"reason": "config-unreadable"})
    svc._invalidate_config()
    try:
        svc.config()
    except cfgmod.ConfigError as exc2:
        return ActionResult(False, f"network.ap_cidr cleared, but the configuration still does not load: {exc2}",
                            data={"reason": "config-unreadable"})
    return ActionResult(True, f"AP subnet set to {ap_subnet.DEFAULT} (the stored value was cleared)",
                        details=["  [setting] network.ap_cidr = default",
                                 "  [firewall] its AP subnet is left as it is: check it with `lhpc firewall`"])


def profile(svc) -> tuple[str, str] | None:
    """The AP profile's (interface, address as stored), "" for what it does not name; None when it cannot be read.
    The same query as ap_firewall_gap uses (one nmcli shape)."""
    rc, out, _err = svc._nmcli(["-g", "connection.interface-name,ipv4.method,ipv4.addresses",
                                "connection", "show", _key(svc)], timeout=READ_S)
    if rc != 0:
        return None
    iface, _method, address = [*out.replace("\\", "").splitlines(), "", "", ""][:3]
    return iface.strip(), address.strip()


def _ap_interface(svc) -> str:
    return (profile(svc) or ("", ""))[0]


def active(svc, only: str = "") -> dict | None:
    """`_nm_active`; None when NetworkManager does not say which Wi-Fi is on, or `ip` not its address."""
    listed = svc._nmcli(svc._NM_ACTIVE, timeout=READ_S)[:2]
    act = svc._nm_active(listed, timeout=READ_S, only=only)
    return act if listed[0] == 0 and act.get("address_read", True) else None


def unread_refusal(what: str = "start the AP") -> ActionResult:
    return ActionResult(False, f"Cannot {what}: NetworkManager did not say which Wi-Fi is on now. Try again in a minute",
                        data={"reason": REASON_UNREAD})


def unlisted_refusal(what: str) -> ActionResult:
    return ActionResult(False, f"Cannot {what}: NetworkManager did not list this box's networks. Try again in a minute",
                        data={"reason": REASON_UNREAD})


def old_address(svc, stored: str, act: dict) -> str:
    """The address to come back to: the one the AP runs on (`act`, from `active`), else its profile's `stored` one."""
    running = act.get("address") if act.get("name") == _name(svc) else ""
    return running or stored.split(",")[0].strip() or NM_ADDRESS


def switched_on(svc) -> tuple[str, str] | None:
    """The (interface, subnet) of the box's access point while its switch is On: it runs, or NetworkManager may start it
    by itself (autoconnect), also while the box is on another Wi-Fi. `lhpc-ap` counts as On also while it is switched
    off: it comes back at the next restart, the way in without a screen. None when it is Off or there is none. While
    NetworkManager gives no answer: what the firewall's rules were saved for."""
    fw, on = svc.config().firewall, _switch(svc)
    return on if on != "" else (fw.ap_interface, fw.ap_cidr) if fw.ap_enabled else None


def rules_off(svc, fw) -> tuple[str, str] | None:
    """What the firewall settings `fw`, once applied, mean for the box's access point, and the command that gives it its
    rules. None when it has them (also for the set subnet or another card of the box, which its next start may take), the
    firewall or the access point's switch is off, or there is none. While NetworkManager gives no answer: what rules that are
    off mean if it is on."""
    on = _switch(svc) if fw.enabled else None
    if on == "" and not fw.ap_enabled and net_devices.cards(svc):
        return ("The firewall's AP rules are off, and NetworkManager does not say whether the access point is on. If it is: with "
                "that applied, a device that joins it gets no address.", "lhpc firewall --ap on --ap-interface "
                f"{fw.ap_interface or net_devices.first_card(svc)} --ap-cidr {effective(svc)}")
    if not on or (fw.ap_enabled and fw.ap_interface in (on[0], *net_devices.cards(svc)) and fw.ap_cidr in (on[1], effective(svc))):
        return None
    what = f"for {fw.ap_interface}, {fw.ap_cidr}, not for {on[0]}, {on[1]}" if fw.ap_enabled else "off"
    return (f"The access point is on, but the firewall's AP rules are {what}: with that applied, a device that joins it gets "
            "no address.", f"lhpc firewall --ap on --ap-interface {on[0]} --ap-cidr {on[1]}")


def _switch(svc) -> tuple[str, str] | str | None:
    """`switched_on`, but "" while NetworkManager gives no answer."""
    if not svc._nm_installed():
        return None
    listed, profiles = svc._nmcli(svc._NM_ACTIVE, timeout=READ_S)[:2], net_devices.connections(svc)
    if listed[0] != 0 or profiles is None:
        return ""
    name = (ap := net_devices.ap_profile(svc, profiles)).get("name", "")
    act = svc._nm_active(listed, timeout=READ_S) if name else {}
    runs = act.get("name") == name
    if not name or not (runs or ap["autoconnect"] or name == svc.AP_PROFILE):
        return None
    if (stored := profile(svc)) is None:
        return ""
    iface = stored[0] or (act["device"] if runs else net_devices.first_card(svc))
    return iface, str(ipaddress.ip_interface(old_address(svc, stored[1], act)).network)


def recommended_rules(svc) -> tuple[bool, str | None, str | None]:
    """`firewall_configure`'s AP values for the recommended settings: on while the access point's switch is, else off with
    the saved interface and subnet kept. Rules saved for its interface and the set subnet stay: the next start needs them."""
    ap, fw = switched_on(svc), svc.config().firewall
    if ap and fw.ap_enabled and (fw.ap_interface, fw.ap_cidr) == (ap[0], effective(svc)):
        ap = fw.ap_interface, fw.ap_cidr
    return (True, *ap) if ap else (False, None, None)


def restart_due(svc, act: dict) -> dict:
    """The subnet the box's Wi-Fi still runs on and the set one, {} unless the AP is on (`act`) and they differ."""
    if act.get("name") != _name(svc) or not act.get("address") or not svc.config().network.valid:
        return {}
    on, net = ipaddress.ip_interface(act["address"]).network, ap_subnet.validate(effective(svc))
    return {} if on == net else {"old": str(on), "new": str(net)}


def _console_gap(bind, cidrs, old: ipaddress.IPv4Interface, net: ipaddress.IPv4Network) -> str:
    """Why a console on `bind` for `cidrs` that the old AP subnet reaches is out of reach from `net`, else ""."""
    if webserver._is_loopback_bind(bind):
        return ""
    try:
        fixed = ipaddress.ip_address(bind) in old.network
    except ValueError:                     # a name: the address behind it is not known here
        fixed = True
    if fixed:
        return f"it listens only on {bind}: set its Bind to 0.0.0.0"
    allowed = [n for n in map(ipaddress.ip_network, cidrs) if n.version == 4]
    if any(n.overlaps(old.network) for n in allowed) and not open_ports.covered(net, allowed):
        return f"add {net} to its Allowed CIDRs and keep {old.network}"
    return ""


def ssid(svc) -> str:
    """The access point's name as devices see it; the box's name when the profile cannot be read."""
    rc, out, _err = svc._nmcli(["-g", "802-11-wireless.ssid", "connection", "show", _key(svc)])
    return (svc._nm_split(out.strip())[0] if rc == 0 else "") or socket.gethostname()      # nmcli escapes ":"


def _lets_a_device_in(n: ipaddress.IPv4Network, own: ipaddress.IPv4Interface) -> bool:
    """Whether the range `n` holds an address of a device in the network of `own`, the box's address there: the box is none,
    and a network's first and last address belong to nobody."""
    net = own.network
    none = {own.ip, *((net.network_address, net.broadcast_address) if net.prefixlen < 31 else ())}
    both = n if n.subnet_of(net) else net
    return net.overlaps(n) and both.num_addresses > sum(a in both for a in none)


def console_open_to(svc, address: str, *, any_device: bool = False, applied: dict | None = None) -> bool:
    """Whether the console, as nginx was last proven to run it, answers the whole network of this address of the box, or
    with `any_device` at least one device there. `applied`: the record of it, when the caller has read it."""
    own = ipaddress.ip_interface(address)
    try:
        ran = (webserver.read_applied(svc._paths) if applied is None else applied)["console"]
        bind, allowed = ipaddress.ip_address(ran["bind"]), [ipaddress.ip_network(c) for c in ran["allowed_cidrs"]]
    except (KeyError, TypeError, ValueError):       # not known, or bound to a name
        return False
    return (bind.is_unspecified or bind == own.ip) and any(
        n.version == 4 and (_lets_a_device_in(n, own) if any_device else own.network.subnet_of(n))
        for n in allowed)


def console_refusal(svc, change: str = "") -> ActionResult | None:
    """None when a start of the AP on the set subnet leaves the console as reachable from the AP as it is, else the
    refusal, also when what runs now cannot be read. Both the saved settings and what nginx was last proven to run count;
    nothing is opened by itself. The panel's own access point is no way to the box before it is on: its question asks
    whether to open the console to it. `change`: the subnet that is about to be set, for one that is off or waits too."""
    what = "change the AP subnet" if change else "start the AP"
    if (act := active(svc)) is None:
        return unread_refusal(what)
    if not change and _name(svc) != svc.AP_PROFILE and act.get("name") != _name(svc):
        return None
    if (stored := profile(svc)) is None:          # its old address is not known, so what is lost is not
        return ActionResult(False, f"Cannot {what}: the access point's profile could not be read; try again",
                            data={"reason": REASON_UNREAD})
    ws, net = svc.config().webserver, ap_subnet.validate(change or effective(svc))
    old = ipaddress.ip_interface(old_address(svc, stored[1], act))
    if old.network == net:
        return None
    bind = ws.bind if ws.remote_exposed else "127.0.0.1"
    why = _console_gap(bind, ws.allowed_cidrs, old, net)
    if not why:
        ran = webserver.read_applied(svc._paths).get("console")
        try:
            why = (_console_gap(ran["bind"], ran["allowed_cidrs"], old, net) if ran
                   else "" if webserver._is_loopback_bind(bind) else "what it runs with now is not known")
        except (KeyError, TypeError, ValueError):
            why = "what it runs with now is not known"
    if not why:
        return None
    return ActionResult(False, f"Cannot {what} {'to' if change else 'on'} {net}: the console would not be reachable from it: "
                               f"{why}, press Apply on the Webserver page, then {what} again",
                        data={"reason": REASON_CONSOLE})


def partial_gap(svc) -> dict:
    """The `ap_firewall_gap` of a firewall that is only partly installed or has an unfinished change."""
    return {"interface": "", "cidr": "", "saved": False, "live": False, "commands": svc._fw_apply_lines(),
            "line": f"AP profile {_name(svc)} present but the firewall is only partly installed or a change to it "
                    "is not finished: AP clients may get no DHCP/DNS"}


def restart_gap(svc, iface: str, cidr: str) -> dict | None:
    """The `ap_firewall_gap` of AP rules that are saved and live for the set subnet `cidr` while the AP still runs on
    another one, or when NetworkManager does not say on which: the restart moves it there. The Network panel shows it as
    its `restart_due`, with the button."""
    act = active(svc)
    due = restart_due(svc, act or {})
    if act is not None and due.get("new") != cidr:
        return None
    return {"interface": iface, "cidr": cidr, "saved": True, "live": True, "commands": [],
            "line": "NetworkManager did not say which subnet the box's Wi-Fi runs on, so it cannot be checked whether the "
                    f"firewall's AP rules for {cidr} fit the access point" if act is None else
                    f"the box's Wi-Fi still runs on {due['old']}, but the firewall's AP rules are for {cidr}: AP clients get "
                    "no DHCP/DNS until you restart the AP: `lhpc network --ap start`, or the Network panel"}


def firewall_subnet(svc, on_profile: str) -> str:
    """The subnet that `ap_firewall_gap` checks the AP rules for: the profile's, or the set one once the firewall has it
    saved. The next AP start moves the profile there, and rules for the old subnet would block that start."""
    if not svc.config().network.valid:
        return on_profile
    cand = str(ap_subnet.validate(effective(svc)))
    return cand if svc.config().firewall.ap_cidr == cand else on_profile


def ap_rules_follow(svc, on: bool, iface: str, cidr: str) -> ActionResult | None:
    """Save the firewall's rules for the access point (iface, cidr) with its switch, on or off, and ask for their apply.
    None when they are saved so, else the refusal. Off leaves the rules of another access point alone, and takes those of a
    new subnet that waits for a restart. On goes before
    the access point starts, off after it stopped: live rules that are not saved are dropped by the next apply, which
    cuts its clients off."""
    cfg = svc.config()
    if not on and cfg.unreadable:          # its defaults would say that they are off
        return ActionResult(False, "the firewall's AP rules may still be on, because config/local.toml cannot be read: "
                                   "repair that file, then switch them off on the Firewall page; "
                                   + cfgmod.compare_with(svc._paths))
    fw = cfg.firewall
    if not on and fw.ap_cidr == effective(svc):
        cidr = fw.ap_cidr
    if (fw.ap_enabled and (fw.ap_interface, fw.ap_cidr) == (iface, cidr)) == on:
        return None                        # nothing to save: other saved settings the firewall refuses do not matter
    try:
        res = svc.firewall_configure(ap_enabled=on, ap_interface=iface, ap_cidr=cidr)
    except cfgmod.ConfigError as exc:      # a stack's settings file that does not read
        res = ActionResult(False, str(exc))
    svc._invalidate_config()
    if res.ok:
        return None
    if not on:
        return ActionResult(False, f"the firewall's AP rules are still on ({res.summary}): switch them off on the "
                                   "Firewall page", details=res.details, data={"reason": "ap-rules-not-saved"},
                            next_commands=["lhpc firewall --ap off"])
    return ActionResult(False, f"Cannot switch the access point on: the firewall's AP rules could not be saved: {res.summary}",
                        details=res.details, data={"reason": "ap-rules-not-saved"},
                        next_commands=[f"lhpc firewall --ap on --ap-interface {iface} --ap-cidr {cidr}"])


def rules_off_again(svc, iface: str, off: bool = False) -> str:
    """After a start that failed: the firewall's AP rules, saved before it, go off again unless the access point's switch is
    on. `off`: the caller knows that it is not. "" or what is left."""
    if (on := None if off else _switch(svc)) == "" and svc.config().firewall.ap_enabled:
        return ("; the firewall's AP rules are still on, because NetworkManager does not say whether the access point is. "
                "When it is off, switch them off on the Firewall page")
    if not iface and svc._fw_integration_present():      # its profile did not answer; the gate saw the rules saved for its card
        iface = svc.config().firewall.ap_interface
    left = ap_rules_follow(svc, False, iface, effective(svc)) if on is None else None
    return f"; {left.summary}" if left else ""


def _saves_rules_first(svc, iface: str, cand: str) -> bool:
    """The gate saves the AP rules before it decides, unless they are saved, or are on for another access point. They follow
    the access point's switch, which took them off with itself; and while the firewall is off its clients get in without
    them, until it is switched on again."""
    fw = svc.config().firewall
    if not (svc._fw_integration_present() and iface) or (fw.ap_enabled, fw.ap_interface, fw.ap_cidr) == (True, iface, cand):
        return False
    return not fw.ap_cidr or (fw.ap_cidr == cand and (not fw.ap_enabled or bool(
        (svc._fw_applied_candidate() or {}).get("off") or svc._fw_ap_live(iface, cand))))


def config_refusal(svc) -> ActionResult | None:
    """The refusal while the local configuration cannot be read, else None."""
    if svc.config().network.valid:
        return None
    return ActionResult(False, "Cannot switch the access point on: config/local.toml cannot be read, so the AP subnet is "
                               f"unknown; {cfgmod.compare_with(svc._paths)}", data={"reason": "config-unreadable"})


def question_warning(svc) -> str:
    """What the question before the switch to AP warns of: the refusal the gate would give, "" when it lets the switch go
    on. Where the gate saves the AP rules first, only their apply decides, so the question says what it depends on."""
    if (refused := config_refusal(svc) or console_refusal(svc)) is not None:
        return refused.summary
    refusal = firewall_refusal(svc)
    if refusal is None:
        return ""
    iface, cand = _ap_interface(svc), str(ap_subnet.validate(effective(svc)))
    if not _saves_rules_first(svc, iface, cand):
        return refusal.summary
    return "" if svc._fw_ap_live(iface, cand) else ("the firewall's AP rules are not live: the switch saves them and "
                                                    "goes on only if they are live then")


def same_range(svc, view: dict, card: str) -> str:
    """Another network of the box that has addresses of the access point's range, "" without one. One on the access point's
    own `card` ends when it starts, so it does not count; with `card` "" (not picked yet) each one does."""
    try:
        own = ap_subnet.validate(effective(svc))
    except ap_subnet.ApSubnetError:
        return ""
    return next((d["network"] or d["device"] for d in view["devices"] if d["address"] and d["device"] != card
                 and ap_subnet.overlap(own, [ipaddress.ip_interface(d["address"]).network]) == "overlap"), "")


def device_notes(view: dict) -> list[str]:
    """What the question before a start says about the access point's devices."""
    return [SHARES, *([f"  [warn] {view['same_range']} has the access point's address range {view['ap_cidr']} too: while both "
                       "run, this box may not be reachable from either. Change the range first, with lhpc network --ap-cidr"]
                      if view.get("same_range") else [])]


def _new_subnet_notes(svc) -> list[str]:
    """What the question adds when the AP start moves the box's Wi-Fi to another subnet."""
    if not svc.config().network.valid:
        return []
    net = ap_subnet.validate(effective(svc))
    if (act := active(svc)) is None:
        return []
    address = ipaddress.ip_interface(old_address(svc, (profile(svc) or ("", ""))[1], act))
    if (old := address.network) == net:
        return []
    before = svc._console_url(str(address.ip))
    notes = [f"  [note] if the start on {net} fails, LHPC tries to go back to {old}, with the console at {before}",
             "  [note] web pages of stacks have their own Allowed CIDRs, and the console's certificate may not name the "
             "new address"]
    ports = open_ports.ssh_left_out(svc.config().firewall, svc._system.etc_root, old, net)
    if ports:
        notes.append(f"  [warn] SSH on port {', '.join(map(str, ports))} is open to {old} but not to all of {net}: "
                     "change its open port in the firewall first if you need it")
    return notes


def way_in(svc) -> str:
    """`open <the console's address>` for a device on the access point: the one nginx was last proven to run when it lets a
    device there in, else the saved one, with the condition."""
    there, applied = ap_subnet.ap_address(ap_subnet.validate(effective(svc))), webserver.read_applied(svc._paths)
    ran = applied.get("console", {})
    scheme, port = ran.get("scheme"), ran.get("port")
    known = scheme in cfgmod.WEBSERVER_SCHEMES and type(port) is int and 1 <= port <= 65535
    if known and console_open_to(svc, there, any_device=True, applied=applied):
        return f"open {scheme}://{first_host(svc)}:{port}"
    return f"open {svc._console_url(first_host(svc))} (only once the console is open to it: see the Webserver page)"


SHARES = "  [note] devices on the access point also reach the networks this box is in, for example over its cable"


def question(svc) -> ActionResult:
    """What an AP start would do, asked before it: a switch from a joined network, or a restart of the running AP.
    `cuts`: the only connection a switch ends."""
    restart = svc._nm_active().get("name") == _name(svc)
    act = svc._nm_active(only=net_devices.wifi_card(svc))       # a second card keeps its network
    details = [*(["  [warn] the box's own Wi-Fi goes off while it restarts, longer if it has to go back — your "
                  "session on it ends"] if restart else
                 ["  [warn] this box leaves the Wi-Fi NOW — your session on this network ends"] if act else []),
               f"  [your device] reconnect your phone/PC to the box's own Wi-Fi ('{ssid(svc)}') and {way_in(svc)}",
               *device_notes(svc.network_view())[int(restart):]]     # a restart shares nothing new
    details += _new_subnet_notes(svc)
    if warning := question_warning(svc):
        details.append(f"  [warn] {warning}")
    cuts = {} if restart else svc.network_view()["cuts"]
    return ActionResult(True, f"Restart the AP on {effective(svc)}?" if restart else "Start the access point now?",
                        details=details, data={"restart": restart, "cuts": cuts})


def firewall_refusal(svc) -> ActionResult | None:
    """None when the firewall lets a switch to AP on the set subnet go on, else the refusal. The one decision for both
    checks, the start gate and the last look before the switch; the AP profile's method does not matter."""
    state = svc._fw_integration_state()
    if state == "absent":
        return None
    if state == "partial":                 # not repaired by a pass here: it would apply before the AP rules are saved
        cmds = svc._fw_apply_lines()
        return ActionResult(False, "Cannot switch the access point on: the firewall is only partly installed or a change to it is not "
                                   "finished, so LHPC cannot tell whether it lets the AP's clients in. Try again in a "
                                   "minute",
                            details=["If it stays so, apply the firewall, then try again:"] + [f"  {c}" for c in cmds],
                            next_commands=cmds, data={"reason": "firewall-partial"})
    cand, iface, fw = str(ap_subnet.validate(effective(svc))), _ap_interface(svc), svc.config().firewall
    saved, cmd = fw.ap_cidr, f"lhpc firewall --ap on --ap-interface {iface} --ap-cidr {cand}"
    if iface and saved and saved != cand:
        return ActionResult(False, f"Cannot switch the access point on: the firewall's AP subnet is {saved}, the AP subnet "
                                   f"setting is {cand}: align them first",
                            details=[f"  {cmd}", "  then make the firewall's AP rules live"],
                            next_commands=[cmd, *svc._fw_apply_lines()], data={"reason": REASON_DIFFERS})
    if iface and saved == cand and svc._fw_ap_live(iface, cand):
        return None
    gap = svc.ap_firewall_gap()            # use the gap message if the profile already has the candidate
    line = (f"{gap['line']} — the box stays on its current network" if gap and gap["cidr"] == cand
            else f"the firewall's AP rules are not saved and live for {cand}")
    cmds = svc._fw_apply_lines()
    if iface and not (fw.ap_enabled and fw.ap_interface == iface):      # an apply alone brings no AP rules
        cmds.insert(0, cmd)
    return ActionResult(False, f"Cannot switch the access point on: {line}",
                        details=["Make the firewall's AP rules live, then try again:"] + [f"  {c}" for c in cmds],
                        next_commands=cmds, data={"reason": "ap-rules-not-live"})


def ap_start_gate(svc) -> ActionResult | None:
    """The AP start's gate: the console's reach, the firewall step for the candidate, then the firewall's gate. None
    when the switch may go on, else the refusal. The AP profile is not touched either way."""
    if (refused := config_refusal(svc) or console_refusal(svc)) is not None:
        return refused
    cand = str(ap_subnet.validate(effective(svc)))
    iface = _ap_interface(svc)
    if _saves_rules_first(svc, iface, cand) and (refused := ap_rules_follow(svc, True, iface, cand)) is not None:
        return refused
    return firewall_refusal(svc)


def _set_address(svc, address: str, start: bool = False) -> str:
    """Write `address` into the AP profile; "" or why not. A running AP keeps its own until it is started again. For a
    `start` only temporary, like `bind`: the disk gets it when the AP runs (`ap_fallback.arm`)."""
    rc, _out, err = svc._nmcli(["connection", "modify", *(["--temporary"] if start else []), _key(svc), "ipv4.addresses", address],
                               timeout=MODIFY_S)
    return "" if rc == 0 else f"the AP profile's address could not be set: {err.strip()[:300]}"


def up(svc, uuid: str, card: str, pwfile: str) -> tuple[int, str]:
    """Start a profile on the card: nmcli's code and its words, `LATE` when it was cut off (the runner's 124). The password file
    goes with it."""
    try:
        rc, _out, err = svc._nmcli(["connection", "up", uuid, "ifname", card, *(["passwd-file", pwfile] if pwfile else [])],
                                   timeout=UP_S)
    finally:
        if pwfile:                                 # nmcli reads it during `up`
            svc._safe_unlink(Path(pwfile))
    return rc, LATE if rc == 124 else err.strip()[:300] or "NetworkManager gave no reason"


def _bring_up(svc, uuid: str, address: str, card: str, pwfile: str = "") -> str:
    """Start the AP; "" once it runs on exactly `address`, or why not. NetworkManager's own "up" does not prove that: the
    AP can come up without an address or on the one from before."""
    rc, err = up(svc, uuid, card, pwfile)
    if rc != 0:
        return f"activation failed: {err}"
    deadline, wanted = time.monotonic() + ADDRESS_WAIT_S, ipaddress.ip_interface(address)
    while True:
        act = svc._nm_active(timeout=READ_S)
        if act.get("uuid") == uuid and act.get("address") and ipaddress.ip_interface(act["address"]) == wanted:
            return ""
        if time.monotonic() >= deadline:
            return f"the AP did not get the address {address} in time"
        time.sleep(2.0)


def set_address(svc) -> str:
    """The access point's address on the set subnet, as its profile stores it."""
    return ap_subnet.ap_address(ap_subnet.validate(effective(svc)))


def unfinished(svc) -> Path:
    """The mark of a panel-made profile whose first start has not worked yet, so it may have no password. It stays when
    the box or LHPC stops in between."""
    return svc._paths.under("state", "network-ap-unfinished")


def drop_profile(svc, key: str) -> str:
    """Remove the access point's profile (its uuid or name) that was made for a start which did not come; "" or what to add
    to its message."""
    if gone := svc._nmcli(["connection", "delete", key])[0] in (0, 10):       # 10: there is none
        svc._safe_unlink(unfinished(svc))
    svc._net_cap_cache = None
    svc._net_view_invalidate()
    return "" if gone else " — but the access point's profile it made could not be removed"


def _refusal_now(svc, approved) -> ActionResult | None:
    """The gate's decisions once more, right before the start: the setting is still the subnet the gate approved, and the
    console and the firewall still let it go on. Both read the setting themselves, so it is compared after them too.
    Nothing is saved here."""
    def changed():
        if (refused := config_refusal(svc)) is not None:
            return refused
        if effective(svc) != approved:
            return ActionResult(False, f"the AP subnet was changed to {effective(svc)} meanwhile: start the AP again")
        return None
    return changed() or console_refusal(svc) or firewall_refusal(svc) or changed()


def store_password(svc, uuid: str, psk: str) -> bool:
    """Store a Wi-Fi password in a profile for the whole box, also when a keyring had the old one. It reaches nmcli's editor
    on stdin, so no process list has it, and the editor's output, which can repeat it, goes nowhere. One save for both: `remove`
    puts the flags back to 0 ("system"); a `set ...psk-flags 0` does not last, and the password is lost without an error (seen
    with NetworkManager 1.42 to 1.54)."""
    _rc, out, _err = svc._nmcli(["connection", "edit", uuid], stdin_text=(
        f"remove 802-11-wireless-security.psk-flags\nset 802-11-wireless-security.psk {psk}\nsave persistent\nquit\n"))
    return f"({uuid}) successfully updated" in out              # the editor ends with 0 either way


def bind(svc, uuid: str, card: str) -> str:
    """Put the panel's profile on this Wi-Fi card, switched off: else NetworkManager starts it there before the gates let it.
    The disk keeps what was, for a power cut, until the start has ended. "" or why not."""
    rc, _out, err = svc._nmcli(["connection", "modify", "--temporary", uuid,
                                "connection.interface-name", card, "connection.autoconnect", "no"])
    return "" if rc == 0 else f"its profile could not be moved to {card}: {err.strip()[:200]}"


def put_back(svc, uuid: str, was: dict, own: bool = True) -> str:
    """After a start that did not come: the profile has its old card, address and switch again (`was`), stored in one
    command, which leaves no half on the disk. "" or what is left. An `lhpc-ap` (not `own`) that is off keeps the disk as
    it is: Off lasts there only until the restart."""
    why = ap_fallback._modify(svc, *([] if own or was["armed"] else ["--temporary"]), uuid,
                              "connection.interface-name", was["card"], "ipv4.addresses", was["address"],
                              "connection.autoconnect", "yes" if was["armed"] else "no")
    return f"; until the box restarts, its profile stays changed: {why}" if why else ""


def join_again(svc, uuid: str, was: dict) -> str:
    """After a start of the access point, or a join, of `uuid` that failed: `was`, what it ended, is joined again, unless
    NetworkManager did that already. By itself it does so only with Auto-join, and starts an access point that is switched on
    before; it lists `uuid` for some 50 ms after its end. "" (it was on nothing) or what came of it, by `is_in`."""
    if not was or was["uuid"] == uuid:
        return ""
    on = svc._nm_active(timeout=READ_S, only=was["device"], but=uuid).get("uuid") == was["uuid"]
    act = ap_fallback.with_address(svc, was["device"], time.monotonic() + ap_fallback.SETTLE_S, was["uuid"]) if on or svc._nmcli(
        ["connection", "up", was["uuid"], "ifname", was["device"]], timeout=UP_S)[0] == 0 else {}
    if act.get("uuid") == was["uuid"] and is_in(svc, act, was):
        return back_on(svc, was, act)
    name, again = ("its access point", "started") if was["uuid"] == _key(svc) else (was["name"], "joined")
    return f"; {name} could not be {again} again"


def back_on(svc, was: dict, act: dict) -> str:
    """The words for a box that is on `was` again, as `act` shows it; also when it came back only after `join_again`."""
    name = "its access point" if was["uuid"] == _key(svc) else was["name"]
    return f"; the box is back on {name}" + ("" if act.get("address") else ", without an IPv4 address")


def is_in(svc, act: dict, was: dict, last: bool = False) -> bool:
    """Whether the box is in the network of `act`: connected (100, or no answer) with an IPv4 address, as NetworkManager can end it
    before; the `last` time one that is still connecting counts, too. The old one, `was`, also with IPv6 alone, once connected."""
    state = net_devices.state(svc, act["device"])
    if not act.get("address"):
        return act["uuid"] == was.get("uuid") and state == "100"
    return state in ("100", "", *(("70", "80", "90") if last else ()))


def on_card(svc, card: str, uuid: str, was: dict) -> dict | None:
    """`active` of the card after a failed way back. A network other than `uuid`, the old one or NetworkManager's own choice, can
    still be joining: it counts by `is_in`, {} when it does not in time."""
    deadline = time.monotonic() + ap_fallback.SETTLE_S
    while (act := active(svc, only=card)) and act["uuid"] != uuid and not is_in(svc, act, was, last := time.monotonic() >= deadline):
        if last:
            return {}
        time.sleep(2.0)
    return act


def says_was(rec: dict, own: bool) -> bool:
    """A start's pending record says what the profile was (`put_back`), unless the start made it (only an `own` one)."""
    was = rec.get("was")
    return (own and rec.get("made") is True) or (
        isinstance(was, dict) and {k: type(v) for k, v in was.items()} == {"card": str, "address": str, "armed": bool})


def start(svc, uuid: str, approved, outcome: dict, pwfile: str = "", made: bool = False, was: dict | None = None,
          own: bool = True, opened=lambda: True) -> int:
    """The detached helper's AP start (`_start`). Nothing of it is stored before the AP runs (`ap_fallback.arm`). One that fails
    removes the profile it was `made` for, or puts back what the profile `was` before `bind`, and the box is on its usual Wi-Fi again
    (`join_again`); while NetworkManager does not say which one that is, nothing is started. The firewall's AP rules, saved before
    the start, go off with it unless its switch is on; those of `lhpc-ap` (not `own`) stay, it is back after a restart.
    `approved`: the subnet the gate let go on, from the pending record. `opened` opens LHPC to the AP when that was ticked: a start
    after which it is not open there has failed, too, when it ended a Wi-Fi; when that one is gone, the access point stays."""
    read, was, act, before = profile(svc), was or {}, None, None
    iface, refused = (read or ("", ""))[0], "" if read else "the AP profile could not be read"
    if not refused and (now := _refusal_now(svc, approved)) is not None:
        refused = now.summary
    if not refused and None in (act := active(svc), before := active(svc, only=iface)):
        refused = unread_refusal().summary
    if refused:
        up, outcome["error"] = None, f"{refused} — the AP was not started"
    else:
        try:
            up = _start(svc, uuid, approved, outcome, pwfile, *read, act, was)
            if up and not opened() and before.get("uuid", uuid) != uuid:
                up = outcome["ok"] = False
                again, card = join_again(svc, uuid, before), before["device"]
                there = on_card(svc, card, uuid, before) or {}
                again = back_on(svc, before, there) if there.get("uuid") == before["uuid"] else again
                outcome["error"] = f"Not all could be opened to the access point: {outcome['console_detail']}{again}"
                before = {}                                    # joined again once: NetworkManager can have chosen another by now
                if there.get("uuid", uuid) == uuid and (
                        there.get("address") == outcome["address"] or not _bring_up(svc, uuid, outcome["address"], card)):
                    up, outcome["error"] = True, f"{outcome['error']} — the access point stays on"
        except Exception as exc:
            up, outcome["ok"], outcome["error"] = False, False, f"the start broke off: {exc}"
    if up:
        svc._safe_unlink(unfinished(svc))
        ap_fallback.in_use(svc)
        if why := ap_fallback.arm(svc, uuid, outcome["address"]):
            outcome["note"] = f"the access point runs, but it does not start by itself: {why}"
        return 0
    if made:
        outcome["error"] += drop_profile(svc, uuid)
    elif not (refused and read and iface == was["card"]):                  # else nothing was changed, also not by `bind`
        outcome["error"] += put_back(svc, uuid, was, own)
    if own:
        outcome["error"] += rules_off_again(svc, iface, off=made or (
            up is False and not was["armed"] and act.get("uuid") != uuid))      # it can run until `join_again`
    if up is not None:
        outcome["error"] += join_again(svc, uuid, before or {})
    return 1


def _start(svc, uuid: str, approved, outcome: dict, pwfile: str, iface: str, stored: str, act: dict, was: dict) -> bool | None:
    """Under the helper's network lock: the set subnet's address into the profile (`iface`, `stored`), the AP up, its
    address there. When that fails and the AP ran on another subnet, the old address goes back and the AP starts on it;
    one that was off stays off. True when it runs, None when it runs on the old one again, else False."""
    net, name = ap_subnet.validate(approved), _name(svc)
    wanted = ap_subnet.ap_address(net)
    was_on = act.get("name") == name
    card, old = iface or (act["device"] if was_on else net_devices.first_card(svc)), old_address(svc, stored, act)
    came_from = ipaddress.ip_interface(old).network          # before anything is changed: an odd address raises here
    was["address"] = old                                     # `stored` can be the new one, which may not work
    if stored != wanted and (why := _set_address(svc, wanted, start=True)):
        outcome["error"] = f"{why} — the AP was not started"
        return False
    if not (why := _bring_up(svc, uuid, wanted, card, pwfile)):
        outcome.update(ok=True, address=wanted, ssid=name, cidr=str(net))
        return True
    if not was_on:
        outcome["error"] = f"the access point did not start: {why}"
    elif came_from == net:
        outcome["error"] = why
    elif back := _set_address(svc, old, start=True) or _bring_up(svc, uuid, old, card):
        outcome["error"] = f"{why}; going back to {old} failed too: {back}"
    else:
        outcome["error"] = f"{why}; the box's Wi-Fi is back on {old}" + (
            ": with the managed firewall its devices get no address there until the box restarts" if svc._fw_integration_state() != "absent" else "")
        return None
    return False
