"""The access point's IPv4 subnet as one setting (`[network] ap_cidr`), its apply, and the AP start's firewall gate.

The setting drives the AP profile's `ipv4.addresses` (<first host>/<prefix>), the firewall's AP subnet and the
"open https://<first host>:8443" hint. The apply moves `[firewall] ap_cidr` with the setting when it equals the
previous effective setting and keeps one that differs; one that happens to equal it moves too, because nothing
records who saved it. The AP start saves the candidate to the firewall only when nothing is saved; its gate then
requires the saved firewall AP subnet to equal the candidate, with the rules live, before the profile is modified.
A refusal leaves the AP profile unchanged.
"""
from __future__ import annotations

from . import ap_subnet
from . import config as cfgmod
from . import webserver as _ws
from .service_base import ActionResult

AP_CIDR_CONFIRM = "change-ap-subnet"
REASON_DIFFERS = "ap-firewall-subnet-differs"
CONSOLE = "console"                              # its id beside the page ids


def effective(svc) -> str:
    """The effective subnet text: the setting, else the default."""
    return svc.config().network.ap_cidr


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


def without_login(svc, cidr: str = "") -> dict[str, str]:
    """What a join that opens this box to a network opens there without a client certificate, {id: name}: the console with
    access `no-auth` and the remote stack pages with it. With `cidr`: only those whose saved list lets that network in."""
    console = svc.config().webserver
    pages = [(p.page_id, p.label, s) for p in svc.web_pages() if (s := svc._page_settings(p)) and s.enabled and s.remote]
    return {i: name for i, name, s in ((CONSOLE, "the console", console), *pages)
            if s.access_mode == "no-auth" and (not cidr or cidr in s.allowed_cidrs or _ws.cidr_set_is_public(s.allowed_cidrs))}


def page_lists(svc, saved: dict, cidr: str, named) -> tuple[dict, list[str]]:
    """The stack pages' new allow-lists when this box opens to the network `cidr`, {key in `saved`: list}, and what speaks
    against it. Each proxy has its own list and answers 403 to others. A remote page gets the network when it asks for a
    client certificate or its id is in `named`; one that is open to every address already stays as it is."""
    lists, public = {}, []
    for p in svc.web_pages():
        key = svc._page_keys(p, saved)[0]
        s = saved.get(key)
        if (s and s.enabled and s.remote and (p.page_id in named or s.access_mode != "no-auth")
                and cidr not in s.allowed_cidrs and not _ws.cidr_set_is_public(s.allowed_cidrs)):
            lists[key] = [*s.allowed_cidrs, cidr]
            if _ws.cidr_set_is_public(lists[key]):
                public.append(f"{p.label} would be open to every address with {cidr}")
    return lists, public


def set_ap_cidr(svc, value: str, confirm: str) -> ActionResult:
    """The one apply both surfaces call (console and `lhpc network --ap-cidr`): the confirm phrase first, then
    the value; stores the setting and moves the firewall's AP subnet when it was following the setting."""
    if confirm != AP_CIDR_CONFIRM:
        return ActionResult(False, f"Not changed: type the confirm phrase '{AP_CIDR_CONFIRM}' to change the AP "
                                   "subnet", data={"reason": "confirm-phrase"})
    try:
        cfg = svc.config()
    except cfgmod.ConfigError as exc:
        return _recover(svc, value, exc)        # only the default, from a broken state: the recovery needs no gate
    if not (svc.network_supported() and svc._network_authorized()):        # the gate of every network write
        return ActionResult(False, "Not changed: network controls are not available on this box",
                            data={"reason": "not-authorized"})
    if cfg.unreadable or not cfg.network.valid:
        return ActionResult(False, "Not changed: the local configuration cannot be read, so network.ap_cidr is "
                                   "unknown", data={"reason": "config-unreadable"})
    previous = cfg.network.ap_cidr
    try:
        wanted = ap_subnet.DEFAULT if value == "default" else str(ap_subnet.validate(value))
    except ap_subnet.ApSubnetError as exc:
        return ActionResult(False, f"Not changed: {exc}", data={"reason": "invalid-value"})
    if wanted == previous:
        return ActionResult(True, f"The AP subnet is already {wanted}: nothing changed")
    try:
        stored = cfgmod.set_network(svc._paths, ap_cidr=value)
    except (ap_subnet.ApSubnetError, cfgmod.ConfigError) as exc:
        return ActionResult(False, f"Not changed: {exc}", data={"reason": "invalid-value"})
    svc._invalidate_config()
    fw = cfg.firewall                           # as read above: another read could fail and give the defaults
    details, live = [f"  [setting] network.ap_cidr = {stored}"], False
    if fw.ap_cidr and fw.ap_cidr == previous:
        try:
            res = svc.firewall_configure(ap_enabled=fw.ap_enabled, ap_interface=fw.ap_interface, ap_cidr=stored)
        except cfgmod.ConfigError as exc:
            res = ActionResult(False, str(exc))
        svc._invalidate_config()
        if not res.ok:                          # the setting goes back, so the two never disagree
            try:
                cfgmod.set_network(svc._paths, ap_cidr="default" if previous == ap_subnet.DEFAULT else previous)
            except (ap_subnet.ApSubnetError, cfgmod.ConfigError) as exc:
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
    return ActionResult(True, f"AP subnet set to {stored}; switch to AP mode to apply it to the access point",
                        details=details, next_commands=[] if live else svc._fw_apply_lines())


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
    except cfgmod.ConfigError as exc2:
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


def _ap_interface(svc) -> str:
    """The AP profile's interface, read with the same query ap_firewall_gap uses (one nmcli shape)."""
    rc, out, _err = svc._nmcli(["-g", "connection.interface-name,ipv4.method,ipv4.addresses",
                                "connection", "show", svc.AP_PROFILE])
    return (out.splitlines() or [""])[0].strip() if rc == 0 else ""


def partial_gap(svc) -> dict:
    """The `ap_firewall_gap` of a firewall that is only partly installed or has an unfinished change."""
    return {"interface": "", "cidr": "", "saved": False, "live": False, "commands": svc._fw_apply_lines(),
            "line": f"AP profile {svc.AP_PROFILE} present but the firewall is only partly installed or a change to it "
                    "is not finished: AP clients may get no DHCP/DNS"}


def save_ap_rules(svc, iface: str, cidr: str) -> ActionResult | None:
    """Save the firewall's AP rules for a switch to AP. None when they are saved, else the refusal: live rules that
    are not saved are dropped by the next apply, which cuts the AP's clients off."""
    fw = svc.config().firewall
    if fw.ap_enabled and fw.ap_interface == iface and fw.ap_cidr == cidr:
        return None                        # nothing to save: other saved settings the firewall refuses do not matter
    try:
        res = svc.firewall_configure(ap_enabled=True, ap_interface=iface, ap_cidr=cidr)
    except cfgmod.ConfigError as exc:      # a stack's settings file that does not read
        res = ActionResult(False, str(exc))
    svc._invalidate_config()
    if res.ok:
        return None
    return ActionResult(False, f"Cannot switch to AP: the firewall's AP rules could not be saved: {res.summary}",
                        details=res.details, data={"reason": "ap-rules-not-saved"},
                        next_commands=[f"lhpc firewall --ap on --ap-interface {iface} --ap-cidr {cidr}"])


def _saves_rules_first(svc, iface: str, cand: str) -> bool:
    """The gate saves the AP rules before it decides, unless they are saved. Off lets the AP's clients in without rules;
    switching on again would cut them off, so they are saved then too."""
    fw = svc.config().firewall
    if not (svc._fw_integration_present() and iface) or (fw.ap_enabled, fw.ap_interface, fw.ap_cidr) == (True, iface, cand):
        return False
    return not fw.ap_cidr or (fw.ap_cidr == cand and bool(
        (svc._fw_applied_candidate() or {}).get("off") or svc._fw_ap_live(iface, cand)))


def _config_refusal(svc) -> ActionResult | None:
    """The refusal while the local configuration cannot be read, else None."""
    if svc.config().network.valid:
        return None
    return ActionResult(False, "Cannot switch to AP: the local configuration cannot be read, so the AP subnet is unknown",
                        data={"reason": "config-unreadable"})


def question_warning(svc) -> str:
    """What the question before the switch to AP warns of: the refusal the gate would give, "" when it lets the switch go
    on. Where the gate saves the AP rules first, only their apply decides, so the question says what it depends on."""
    if (refused := _config_refusal(svc)) is not None:
        return refused.summary
    refusal = firewall_refusal(svc)
    if refusal is None:
        return ""
    iface, cand = _ap_interface(svc), str(ap_subnet.validate(effective(svc)))
    if not _saves_rules_first(svc, iface, cand):
        return refusal.summary
    return "" if svc._fw_ap_live(iface, cand) else ("the firewall's AP rules are not live: the switch saves them and "
                                                    "goes on only if they are live then")


def firewall_refusal(svc) -> ActionResult | None:
    """None when the firewall lets a switch to AP on the set subnet go on, else the refusal. The one decision for both
    checks, the start gate and the last look before the switch; the AP profile's method does not matter."""
    state = svc._fw_integration_state()
    if state == "absent":
        return None
    if state == "partial":                 # not repaired by a pass here: it would apply before the AP rules are saved
        cmds = svc._fw_apply_lines()
        return ActionResult(False, "Cannot switch to AP: the firewall is only partly installed or a change to it is not "
                                   "finished, so LHPC cannot tell whether it lets the AP's clients in. Try again in a "
                                   "minute",
                            details=["If it stays so, apply the firewall, then switch:"] + [f"  {c}" for c in cmds],
                            next_commands=cmds, data={"reason": "firewall-partial"})
    cand, iface, fw = str(ap_subnet.validate(effective(svc))), _ap_interface(svc), svc.config().firewall
    saved, cmd = fw.ap_cidr, f"lhpc firewall --ap on --ap-interface {iface} --ap-cidr {cand}"
    if iface and saved and saved != cand:
        return ActionResult(False, f"Cannot switch to AP: the firewall's AP subnet is {saved}, the AP subnet "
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
    return ActionResult(False, f"Cannot switch to AP: {line}",
                        details=["Make the firewall's AP rules live, then switch:"] + [f"  {c}" for c in cmds],
                        next_commands=cmds, data={"reason": "ap-rules-not-live"})


def ap_start_gate(svc) -> ActionResult | None:
    """The AP start's gate: the firewall step for the candidate, the gate, then the profile modify. None when
    the switch may go on (the profile now carries the candidate), else the refusal, which leaves the AP profile
    unchanged."""
    if (refused := _config_refusal(svc)) is not None:
        return refused
    net = ap_subnet.validate(effective(svc))
    cand = str(net)
    iface = _ap_interface(svc)
    if _saves_rules_first(svc, iface, cand) and (refused := save_ap_rules(svc, iface, cand)) is not None:
        return refused
    if (refused := firewall_refusal(svc)) is not None:
        return refused
    rc, _out, err = svc._nmcli(["connection", "modify", svc.AP_PROFILE, "ipv4.addresses", ap_subnet.ap_address(net)])
    if rc != 0:
        return ActionResult(False, f"Cannot switch to AP: the AP profile's address could not be set (nmcli rc {rc}: "
                                   f"{(err or '').strip()[:200]})", data={"reason": "profile-modify-failed"})
    return None
