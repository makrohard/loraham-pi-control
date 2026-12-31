"""Opening LHPC to a network the box is in, in one way for a join's tick, Home's question and `lhpc network --open`. Only what
was opened to a network before opens, and what has no login is named first. Networks are told apart by their addresses:
two with the same range are one here."""
from __future__ import annotations

import ipaddress
import json
import socket

from . import config as _config
from . import net_devices, open_ports, proxy_rerender, runtime_fs
from . import webserver as _ws
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot

CONSOLE, CONSOLE_ID = "the console", "console"
NEVER = "LHPC is not open to any network yet. Open it on the Webserver page."
UNREAD = "The settings (config/local.toml) cannot be read; `lhpc doctor` says why. Repair that file first"
UNAPPLIED = "Other web server settings are saved and not applied. Press Apply on the Webserver page first."
ALREADY = "Already open: {} was allowed before (by you, or in another network with the same addresses)."
KEPT_OUT = "LHPC cannot say that all is open to {} before the firewall is applied again"
UNSURE = ("LHPC cannot confirm that the firewall lets {} in: see `lhpc firewall`, and the Allowed CIDRs for 0.0.0.0/0 beside "
          "another network")
CLOSED = "the saved settings do not let {} in any more"
CHANGED = "What you opened to a network has changed since the question. To be asked again: lhpc network --open {}"
SAVED = "; {} is saved in the Allowed CIDRs and is let in at the next Apply that works"
_ASKED_KEPT = 100


def _ranges(cidrs) -> list:
    """These Allowed CIDRs as networks; an entry that does not parse allows nothing."""
    out = []
    for c in cidrs:
        try:
            out.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            continue
    return out


def _listens(console) -> bool:
    return console.remote_exposed and console.bind == "0.0.0.0"


def counted(svc, first: bool = False) -> list[tuple]:
    """What was opened to a network, not only to single devices, by the saved settings: (key, name, settings) of the
    console (key "") and of each stack page. `first`: the console also when it was never opened."""
    cfg = svc.config()
    names = {svc._page_keys(p)[0]: p.label for p in svc.web_pages()}
    pages = [(k, names.get(k, k), cfg.stackweb[k]) for k in dict.fromkeys([*names, *cfg.stackweb]) if k in cfg.stackweb]
    console = [("", CONSOLE, cfg.webserver)] if first or (_listens(cfg.webserver) and _wide(cfg.webserver)) else []
    return console + [row for row in pages if row[2].enabled and row[2].remote and _wide(row[2])]


def _wide(settings) -> bool:
    return any(n.num_addresses > 1 for n in _ranges(settings.allowed_cidrs))


def closed(rows: list, cidr: str) -> list:
    """Those of `counted` that do not let all of the network `cidr` in."""
    net = ipaddress.ip_network(cidr)
    return [(k, name, s) for k, name, s in rows if not open_ports.covered(net, _ranges(s.allowed_cidrs)) or not (k or _listens(s))]


def without_login(rows: list) -> dict[str, str]:
    """{id: name} of those that anybody can open without a client certificate; http always has that access mode. A yes to
    them names the ids it was given for (`approved`): the page ids and CONSOLE_ID."""
    return {key or CONSOLE_ID: name for key, name, s in rows if s.access_mode == "no-auth"}


def said(rows: list) -> str:
    """Their names for a sentence: LHPC for the console, then the pages."""
    names = ["LHPC" if name == CONSOLE else name for _, name, _ in rows]
    return " and ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))


def no_record(svc) -> bool:
    return not _ws.read_applied(svc._paths) and svc._ws_apply_pending_policy() is None


def only_saved(svc) -> list[str]:
    """On a box without a record of an Apply: what the first one opens beside the access point, with the networks saved for
    it and a missing login."""
    return [f"{name} ({', '.join(s.allowed_cidrs)}{', no login' * (s.access_mode == 'no-auth')})"
            for _, name, s in counted(svc)] if no_record(svc) else []


def tick(svc, first: bool = False) -> dict:
    """What the page before a join shows at its tick, and with `first` the access point's: {opens: the names for its
    sentence, ids: those of `counted`, lhpc: LHPC is one of them, without_login: those without a login, why_not: why the
    tick cannot be set, saved: `only_saved`, for the access point's}."""
    rows = counted(svc, first)
    return {"opens": said(rows), "ids": [key for key, *_ in rows], "lhpc": any(not key for key, *_ in rows),
            "without_login": without_login(rows), "why_not": why_not(svc, first), "saved": only_saved(svc) if first else []}


def pages_of(svc, rec: dict) -> list | None:
    """The ids that the pending record of a join or an access point start opens: those its question named, without them all
    that count now; None without the tick. What is added later stays closed."""
    if not rec["allow_console"]:
        return None
    named = rec.get("pages")
    return named if named is not None else [key for key, *_ in counted(svc, rec["op"] != "connect")]


def open_without_login(svc, cidr: str) -> list[str]:
    """What everybody in the network `cidr` can open by the saved settings, by name."""
    rows = counted(svc)
    shut = {k for k, *_ in closed(rows, cidr)}
    return list(without_login([r for r in rows if r[0] not in shut]).values())


def open_there(svc, cidr: str) -> dict:
    """What lets the network `cidr` in, for the outcome of a join: {already: all that was opened to a network does, open: the
    names of those that do, for a sentence, kept_out: the words of `kept_out`, which the other two do not count, without_login:
    see `open_without_login`}. Only {unsure: True} while the saved web server settings are not those of the last Apply."""
    config = svc.config()                                               # before `counted`: only a good read is kept for it
    rows, ran = counted(svc), _ws.read_applied(svc._paths)
    if (rows or ran) and not proxy_rerender.confirmed(svc._ws_policy(svc._stack_web_proxies(config), config), ran):
        return {"unsure": True}
    shut = closed(rows, cidr)
    return {"already": bool(rows) and not shut, "open": said([row for row in rows if row not in shut]),
            "kept_out": kept_out(svc, cidr)[1], "without_login": open_without_login(svc, cidr)}


def lets_in_now(svc, cidr: str) -> dict:
    """What the saved settings open to the network `cidr` now, for the outcome of a join that waited: they can have changed since."""
    shut = closed(rows := counted(svc), cidr)
    return {"opened": said([row for row in rows if row not in shut]), "open": "", "already": False,
            "without_login": open_without_login(svc, cidr)}


def why_not(svc, first: bool = False) -> str:
    """Why nothing can be opened now, "" when it can. An Apply that waits for the firewall counts as applied. `first`, the
    access point's tick: a box without a record of an Apply may be opened."""
    config = svc.config()
    if config.unreadable:                                               # its defaults say nothing about what was opened
        return f"{UNREAD}; {_config.compare_with(svc._paths)}."
    if not first and not counted(svc):
        return NEVER
    if first and no_record(svc):
        return ""
    return "" if svc._ws_confirmed(svc._ws_policy(svc._stack_web_proxies(config), config)) else UNAPPLIED


def firewall_lets_in(svc, cidr: str) -> bool | None:
    """Whether the firewall in force lets the network `cidr` reach all that the saved settings open to it. The gate of an Apply
    does not ask that: it looks at the ports, and changed networks count only from the firewall's own next apply on. False:
    it does with that apply. None: not even then, as with 0.0.0.0/0 beside another network, which is everyone for nginx only."""
    from .service_firewall import _ingress_key
    rows, net = counted(svc), ipaddress.ip_network(cidr)
    ports = {s.port for *_, s in rows} - {s.port for *_, s in closed(rows, cidr)}
    if not ports or svc._fw_integration_state() == "absent":
        return True

    def lets_in(rules) -> bool:                                         # off and compatibility drop nothing on these ports
        allowed = {_ingress_key(e): _ranges(e["allow_cidrs"] or ["0.0.0.0/0"]) for e in rules["proxy_ingress"]}
        return rules.get("off") or rules["mode"] == "compatibility" or all(
            open_ports.covered(net, allowed.get(("tcp", "ipv4", "*", port), [])) for port in ports)
    st = svc.firewall_status()
    applied = st["candidate"] if st["live_ok"] else svc._fw_applied_candidate()
    if applied and lets_in(applied):
        return True
    return False if lets_in(st["candidate"]) else None


def kept_out(svc, cidr: str) -> tuple[str, str]:
    """(the state of an opening to `cidr` that does not count because of the firewall, the words for it), ("", "") when it
    counts. "pending" waits for the firewall's command, which "refused" has none of."""
    try:
        lets = firewall_lets_in(svc, cidr)
    except Exception:                                                   # it must not end a join that opens nothing
        lets = None
    return ("", "") if lets else ("refused", UNSURE.format(cidr)) if lets is None else ("pending", KEPT_OUT.format(cidr))


def busy(svc) -> str:
    """Why nothing can be saved now, "" when it can: an install holds the settings for its whole run, and the helper that
    opens LHPC finds that out only after the box has left its network."""
    try:
        with _config.config_lock(svc._paths, timeout=0):
            return ""
    except _config.ConfigLockBusy as exc:
        return f"{exc}."


def _plan(svc, cidr: str, approved, first: bool, only=None) -> tuple[str, list | None, dict]:
    """(why nothing opens, the console's new list or None when it stays, {page: its new list}). `approved`: the ids without
    a login that were named and answered with yes. Another console without a login refuses all, and another such page stays
    closed."""
    if why := why_not(svc, first):
        return why, None, {}
    console, pages = None, {}
    for key, name, s in closed([r for r in counted(svc, first) if only is None or r[0] in only], cidr):
        if not key:
            console, missing = svc._net_exposure(s, cidr, CONSOLE_ID in approved)
            if missing:
                return "console not extended — unmet requirement(s): " + "; ".join(missing), None, {}
        elif s.access_mode != "no-auth" or key in approved:
            pages[key] = list(dict.fromkeys([*s.allowed_cidrs, cidr]))
            if _ws.cidr_set_is_public(pages[key]):
                return f"{name} would be open to every address with {cidr}", None, {}
    return "", console, pages


def unnamed(svc, approved, first: bool = False) -> str:
    """Why a yes does not count, while nothing is changed yet: something has no login that the question did not name."""
    new = [name for key, name in without_login(counted(svc, first)).items() if key not in approved]
    return f"{', '.join(new)} would be open there without a login, which the question did not say" if new else ""


def refusal(svc, cidr: str, approved, first: bool) -> str:
    """Why the tick cannot be followed now, "" when it can."""
    return _plan(svc, cidr, approved, first)[0] or unnamed(svc, approved, first)


def let_in(svc, cidr: str, ip: str, names, approved, first: bool, only=None) -> tuple[str, str]:
    """Save the network `cidr` for all that `_plan` opens, and the box's address and names there for the certificate, in one
    step under the config lock (`hold_lock=False`: a save that takes it again would block itself); then the certificate.
    `only`: the keys that `counted` had at the yes (None: all of now). ("", its note), or ("refused" | "error", why) with
    nothing saved by a refusal. The Apply is the caller's."""
    try:
        with _config.config_lock(svc._paths):
            svc._invalidate_config()                                    # fresh from disk under the lock
            why, console, pages = _plan(svc, cidr, approved, first, only)
            if why:
                return "refused", why
            cfg = svc.config().webserver
            opens = {} if console is None else {"bind": "0.0.0.0", "remote_exposed": True, "allowed_cidrs": console}
            _config.save_webserver_config(
                svc._paths, ip_sans=list(dict.fromkeys([*cfg.ip_sans, *([ip] if ip else [])])),
                dns_sans=list(dict.fromkeys([*cfg.dns_sans, *(d for d in names if d)])), hold_lock=False,
                pages={key: {"allowed_cidrs": allowed} for key, allowed in pages.items()}, **opens)
    except Exception as exc:
        return "error", f"console extension failed: {exc}"
    finally:
        svc._invalidate_config()
    remember(svc, cidr)
    return "", svc._net_certificate_note(ip)


def tried(opening, outcome: dict, *args, **kw) -> bool:
    """`opening`, `_net_open_console`, for this `outcome`. An error in it counts as any opening that failed: "not open there",
    and the caller decides where the box stays."""
    try:
        return opening(outcome, *args, **kw)
    except Exception as exc:
        outcome.update(console="error", console_detail=f"the opening broke off: {exc}")
        return False


def came_of(svc, shut: list, cidr: str, approved, first: bool) -> dict:
    """What a tick did, by the settings saved now: {opened: which of `shut`, closed before it, let `cidr` in ("": it was open
    before), left_out: the names that stay closed because their login went after the question, without_login: what
    everybody there can open}."""
    rows = counted(svc, first)
    now = closed(rows, cidr)
    lets_in = {key for key, *_ in rows} - {key for key, *_ in now}
    return {"opened": said([row for row in shut if row[0] in lets_in]),
            "left_out": [name for key, name in without_login(now).items() if key not in approved],
            "without_login": open_without_login(svc, cidr)}


def kept(svc) -> str:
    """What a Forget leaves, "" while nothing is opened to a network. A stored network's addresses are not known here."""
    return ("LHPC stays open to its addresses if you opened it to them: the Allowed CIDRs on the Webserver page and on each "
            "stack page keep them") if svc.config().unreadable or counted(svc) else ""      # in this order, as in `open_there`


def networks(svc, view: dict) -> list[dict]:
    """The networks the box is in by cable or Wi-Fi, from a `network_view`, without its own access point: {device, name,
    cidr, ip, ids: of those that do not let all of it in, closed: their names, opens: the same for a sentence,
    without_login: those of them without a login, new: nothing that counts lets it in}."""
    rows, out = counted(svc), {}
    for d in view["devices"]:
        if d["kind"] not in ("cable", "wifi") or not d["address"] or net_devices.has_ap(view, d):
            continue
        own = ipaddress.ip_interface(d["address"])
        if not 8 <= own.network.prefixlen <= 30:
            continue
        shut = closed(rows, cidr := str(own.network))
        out.setdefault(cidr, {"device": d["device"], "name": d["network"] or d["label"], "cidr": cidr, "ip": str(own.ip),
                              "ids": [key for key, *_ in shut], "closed": [name for _, name, _ in shut], "opens": said(shut),
                              "without_login": without_login(shut), "new": bool(rows) and len(shut) == len(rows)})
    return list(out.values())


def open_now(svc) -> list[dict]:
    """Home's red line: each of `networks` where others can open something without a login now, as {name, cidr, part: the
    addresses there that can ("": all), pages: their names for a sentence}; a page let in for single addresses is left
    out. What counts is what nginx was last proven to run and still listens on, not the saved settings: a change that
    waits for its Apply has closed nothing and opened nothing yet."""
    ran = _ws.read_applied(svc._paths)
    rows = [("", CONSOLE, ran["console"]), *((p.get("stack_id"), "", p) for p in ran["proxies"])] if ran else []
    rows = [row for row in rows if row[2].get("access_mode") == "no-auth"]
    if not rows:
        return []
    listeners = svc._request_memo(("tcp-listeners",), svc._system.procfs.tcp_listeners)
    rows = [(k, name or getattr(svc.web_page(k), "label", k), _ranges(p.get("allowed_cidrs") or [])) for k, name, p in rows
            if _ws.listener_scope(svc._system, p.get("port"), listeners) == "exposed"]
    out = []
    for n in networks(svc, svc.network_view()) if rows else []:
        net, parts = ipaddress.ip_network(n["cidr"]), {}
        for row in rows:
            inside = [net] if open_ports.covered(net, row[2]) else [
                r for r in row[2] if r.version == net.version and r.num_addresses > 1 and r.subnet_of(net)]
            if inside:
                parts.setdefault(", ".join(map(str, ipaddress.collapse_addresses(inside))), []).append(row)
        out += [{"name": n["name"], "cidr": n["cidr"], "part": "" if part == n["cidr"] else part, "pages": said(those)} for part, those in parts.items()]
    return out


def questions(svc) -> list[dict]:
    """What Home asks: each of `networks` with private addresses that nothing lets in and Home has not asked about, with
    `tick`'s names; none when nothing can be opened now."""
    done = asked(svc)
    home = [ipaddress.ip_network(c) for c in open_ports.HOME]
    new = [n for n in networks(svc, svc.network_view())
           if n["new"] and open_ports.covered(ipaddress.ip_network(n["cidr"]), home) and _entry(n) not in done]
    return [{**n, **tick(svc)} for n in new] if new and not why_not(svc) else []


def here(svc, cidr: str) -> dict | None:
    """The one of `networks` with these addresses that the box is in now."""
    svc._net_view_invalidate()
    return next((n for n in networks(svc, svc.network_view()) if n["cidr"] == cidr), None)


@invalidates_snapshot
def open_to(svc, cidr: str, approved=(), restart_later: bool = False, only=None) -> ActionResult:
    """Open to `cidr`, a network the box is in now, all that counts and does not let it in; then apply. `approved`: the
    ids without a login that the answer was given under; with another one now, nothing opens. `restart_later`: see
    `webserver_apply`, `only`: `let_in`."""
    if (net := here(svc, cidr)) is None:
        return ActionResult(False, f"This box is not in the network {cidr} now. Nothing was opened.")
    if unseen := [name for key, name in net["without_login"].items() if key not in approved]:
        return ActionResult(False, f"Nothing was opened: everybody in {cidr} could open {', '.join(unseen)} without a login.")
    host, shut = socket.gethostname(), closed(counted(svc), cidr)
    why, note = let_in(svc, cidr, net["ip"], (host, f"{host}.local"), approved, False, only)
    if why:
        return ActionResult(False, f"Nothing was opened to {cidr}: {note}")
    did = came_of(svc, shut, cidr, approved, False)
    left = [f"Not opened: {', '.join(did['left_out'])} (no login, which the question did not say)."] if did["left_out"] else \
        [CHANGED.format(cidr)] if not did["opened"] and closed(counted(svc), cidr) else []
    says = f"Opened to {cidr}: {did['opened']}." if did["opened"] else f"Nothing was opened to {cidr}." if left else ALREADY.format(cidr)

    def result(ar):
        more = [*left, *([note] if note else [])]
        state, words = kept_out(svc, cidr)
        if ar.ok and not state:
            return ActionResult(bool(did["opened"]) or not left, says, details=more)
        if ar.ok or (state == "refused" and ar.data.get("firewall_gate")):    # the gate's own command does not let `cidr` in either
            return ActionResult(False, f"{words}.", details=more, next_commands=svc._fw_apply_lines()[:1] if state == "pending" else [])
        return ActionResult(False, f"Saved, but not all is open to {cidr} yet: {ar.summary}", details=[*ar.details, *more],
                            next_commands=ar.next_commands)
    return svc._apply_saved(result, restart_later)


# ---- the networks Home has asked about, or that were opened by an answer: not asked again once one is removed from a list

def _asked_path(svc):
    return svc._paths.under("state", "network-asked.json")


def _entry(network: dict) -> str:
    return f"{network['name']}|{network['cidr']}"


def asked(svc) -> list[str]:
    """`<name>|<cidr>` of each; [] when the file is missing or unreadable, so Home asks once more."""
    try:
        rec = json.loads(runtime_fs.read_text_regular(svc._paths, _asked_path(svc), max_bytes=1 << 16) or "")
        return [x for x in rec if isinstance(x, str)] if isinstance(rec, list) else []
    except (OSError, ValueError, runtime_fs.PathContainmentError):
        return []


def remember(svc, cidr: str) -> bool:
    """The box's network `cidr` counts as asked about: is that saved? Never the end of an opening."""
    try:
        svc._net_view_invalidate()
        now = [_entry(n) for n in networks(svc, svc.network_view()) if n["cidr"] == cidr]
        if now:
            old = asked(svc)
            rec = ([x for x in old if x not in now] + now)[-_ASKED_KEPT:]
            if rec != old:
                runtime_fs.atomic_write(svc._paths, _asked_path(svc), json.dumps(rec), 0o600)
        return bool(now)
    except Exception as exc:
        print(f"network-asked: not recorded ({exc})", flush=True)
        return False


def not_now(svc, cidr: str) -> ActionResult:
    """Home's other answer: nothing opens, and it does not ask again."""
    if not remember(svc, cidr):
        return ActionResult(False, "The answer could not be saved, so Home asks again. Nothing was opened.")
    return ActionResult(True, f"Not opened to {cidr}. To open it later: `lhpc network --open`, or the Allowed CIDRs on the "
                        "Webserver page and on each stack page.")
