"""The production webserver: nginx (TLS, client certificates, source addresses) in front of Waitress on a Unix socket.

Here: the exposure policy, the nginx config (a fixed template, filled with validated settings and fixed LHPC paths), its
`nginx -t` check, reload and restart, and the evidence file state/webserver.json. The saved settings do not prove that
something is active: that comes from the evidence file and from /proc. `service_webserver.py` enables the systemd unit.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import ipaddress
import json
import os
import re
from dataclasses import dataclass

from . import commands, exposure_hints, pki
from .config import WebserverConfig
from .paths import PathContainmentError, Paths

# Fixed runtime-owned locations (never user-controlled).
WAITRESS_SOCK = ("state", "run", "lhpc-web.sock")
NGINX_CONF = ("config", "nginx", "lhpc.conf")
NGINX_CONF_STAGED = ("config", "nginx", "lhpc.conf.staged")   # validated here before promotion
NGINX_PID = ("state", "run", "nginx.pid")
NGINX_TEMP = ("state", "run", "nginx")
_ERR_LOG = ("logs", "nginx-error.log")
_ACC_LOG = ("logs", "nginx-access.log")
# The static page nginx serves on a 502/503/504, e.g. while a self-update restarts the console. It comes from disk, so
# it renders without the upstream.
_UPDATING_PAGE = ("config", "nginx", "_lhpc_updating.html")
# What follows `proxy_pass` in the console's location blocks: each sends the same Host and evidence headers.
_PROXY_TO_APP = """            proxy_http_version 1.1;
            proxy_set_header Host $host;

            # STRIP any client-supplied trust/forwarded headers, then set our own evidence
            # (the app trusts ONLY these nginx-set values).
            proxy_set_header X-Forwarded-For "";
            proxy_set_header X-Forwarded-Proto "";
            proxy_set_header X-Forwarded-Host "";
            proxy_set_header Forwarded "";
            proxy_set_header X-LHPC-Peer $lhpc_peer;
            proxy_set_header X-LHPC-Client-Verify $ssl_client_verify;
            proxy_set_header X-LHPC-Client-DN $ssl_client_s_dn;
"""

_NGINX_VALIDATE_TIMEOUT_S = 15.0
# Starting the unit runs its ExecStartPre (`nginx -t`, `lhpc webserver --firewall-boot-gate`) and,
# for a restart, ExecStop first: about 4 s on a Pi Zero 2 W, about 20 s under emulation. An upper
# limit against a frozen start, not a speed check; every start and restart of the unit uses it.
NGINX_START_TIMEOUT_S = 120.0

# System (apt) packages the production webserver needs: LHPC shows the command, the operator runs it.
NGINX_INSTALL_CMD = "sudo apt install -y nginx"
SYSTEM_DEPS = (
    {"name": "nginx", "install": NGINX_INSTALL_CMD,
     "purpose": "HTTPS/mTLS TLS front-end (the only network listener)"},
)


def nginx_installed(system) -> bool:
    """True iff the nginx system binary is present (via `nginx -v`)."""
    res = system.runner.run(["nginx", "-v"], _NGINX_VALIDATE_TIMEOUT_S)
    return not getattr(res, "not_found", False)


# --------------------------------------------------------------------------- exposure policy

def _is_loopback_bind(bind: str) -> bool:
    try:
        return ipaddress.ip_address(bind.strip()).is_loopback        # as it is saved
    except ValueError:
        return False


def plan_exposure(cfg: WebserverConfig) -> dict:
    """Judge a wanted console config, without side effects: `problems` refuse it, `danger` ("none", "normal",
    "elevated") is the confirmation it needs. The caller asks for that confirmation."""
    from .config import console_port_problem
    problems: list = [why] if (why := console_port_problem(cfg.port)) else []
    bind_is_remote = not _is_loopback_bind(cfg.bind)

    if not cfg.remote_exposed:
        # Not exposing: a non-loopback bind is contradictory — refuse it to avoid an
        # accidental listener.
        if bind_is_remote:
            problems.append("remote_exposed is false but bind is non-loopback: set bind=127.0.0.1 "
                            "or enable remote exposure")
        return {"remote": False, "problems": problems, "danger": "none",
                "public": False, "cidrs": list(cfg.allowed_cidrs),
                "no_auth": cfg.access_mode == "no-auth", "cleartext": cfg.scheme == "http"}

    # Exposing remotely:
    if not bind_is_remote:
        problems.append("remote_exposed is true but bind is loopback; set bind=0.0.0.0")
    if not cfg.allowed_cidrs:
        problems.append("remote exposure requires at least one allowed source CIDR")
    public = cidr_set_is_public(cfg.allowed_cidrs)
    no_auth = cfg.access_mode == "no-auth"
    cleartext = cfg.scheme == "http"
    # Each of them needs the strong phrase, as in plan_stack_exposure.
    danger = "elevated" if (public or no_auth or cleartext) else "normal"
    return {"remote": True, "problems": problems, "danger": danger,
            "public": public, "cidrs": list(cfg.allowed_cidrs),
            "no_auth": no_auth, "cleartext": cleartext}


def open_without_auth(cfg: WebserverConfig) -> bool:
    """Whether this console config admits remote clients without a client certificate."""
    plan = plan_exposure(cfg)
    return plan["remote"] and plan["no_auth"] and not plan["problems"]


def plan_stack_exposure(swc, console_port: int, other_ports=(), owners=None) -> dict:
    """Judge one stack page's wanted proxy, as `plan_exposure` does for the console. With `owners`
    (`listeners.owner_map`) a stack listener on the port is a problem too, named with the lowest free port at or above
    it."""
    from .config import STACKWEB_MIN_PORT
    problems: list = []
    if not swc.enabled:                          # port 0 = not proxied; nothing to police
        return {"remote": False, "problems": problems, "danger": "none",
                "public": False, "cidrs": [], "no_auth": False, "cleartext": False}

    if not (STACKWEB_MIN_PORT <= swc.port <= 65535):
        problems.append(f"port {swc.port} out of range — rootless nginx needs "
                        f"{STACKWEB_MIN_PORT}..65535")
    if swc.port == console_port:
        problems.append(f"port {swc.port} is already the console's port")
    if swc.port in tuple(other_ports):
        problems.append(f"port {swc.port} is already used by another stack's web UI")
    from . import listeners as _listeners
    here = _listeners.listener_owners(owners, swc.port) if owners is not None else []
    if here:
        free = _listeners.free_port(owners, swc.port, other_ports)
        problems.append(f"port {swc.port} is already {', '.join(here)}'s listener — "
                        + (f"free: {free}" if free else f"no free port at or above {swc.port}"))
    # Hard technical constraint, not a preference: a client certificate is presented during the TLS
    # handshake, so a plain-http listener has nothing to verify.
    if swc.scheme == "http" and swc.access_mode != "no-auth":
        problems.append("scheme=http cannot do client-certificate authentication; "
                        "access_mode must be 'no-auth'")
    if not swc.remote:
        return {"remote": False, "problems": problems, "danger": "none",
                "public": False, "cidrs": list(swc.allowed_cidrs), "no_auth": False,
                "cleartext": swc.scheme == "http"}

    if not swc.allowed_cidrs:
        problems.append("remote exposure requires at least one allowed source CIDR")
    public = cidr_set_is_public(swc.allowed_cidrs)
    no_auth = swc.access_mode == "no-auth"
    cleartext = swc.scheme == "http"
    # Remote + (public | no client auth | unencrypted) each demand the strong phrase.
    danger = "elevated" if (public or no_auth or cleartext) else "normal"
    return {"remote": True, "problems": problems, "danger": danger, "public": public,
            "cidrs": list(swc.allowed_cidrs), "no_auth": no_auth, "cleartext": cleartext}


def cidr_set_is_public(cidrs) -> bool:
    """Do the allowed CIDRs together cover a whole address family?

    `0.0.0.0/1` + `128.0.0.0/1` is the whole IPv4 internet, though neither is a /0: the merged set is judged, each
    family on its own. An entry that does not parse is skipped: CIDRs are validated where they are saved."""
    fams: dict[int, list] = {4: [], 6: []}
    for c in cidrs or ():
        try:
            net = ipaddress.ip_network(str(c).strip(), strict=False)
        except (ValueError, TypeError):
            continue
        fams[net.version].append(net)
    for ver, total in ((4, 1 << 32), (6, 1 << 128)):
        nets = fams[ver]
        if nets and sum(n.num_addresses
                        for n in ipaddress.collapse_addresses(nets)) >= total:
            return True
    return False


_LOOPBACK_NET = ipaddress.ip_network("127.0.0.0/8")


def port_exposure(bind_value: str) -> tuple[str, str]:
    """Classify a no-auth service-port allow-list value (a bare IPv4 or CIDR, as stored for
    kiss `--bind` / meshcore `wifi.allow`) into a dashboard exposure ``(level, label)``:
      * loopback (within 127.0.0.0/8)  -> ("ok",   "local")   green — not reachable off-host
      * default route (0.0.0.0/0)      -> ("bad",  "public")  red   — anyone may connect
      * any other reachable CIDR       -> ("warn", "LAN")     yellow
    An empty/invalid/IPv6 value fails closed to "local" (matches the apps' own fail-closed).
    These ports carry NO authentication, so the colour IS the exposure warning."""
    try:
        net = ipaddress.ip_network(str(bind_value).strip(), strict=False)
    except (ValueError, TypeError):
        return ("ok", "local")
    if net.version != 4 or net.subnet_of(_LOOPBACK_NET):
        return ("ok", "local")
    if net.prefixlen == 0:
        return ("bad", "public")
    return ("warn", "LAN")


def single_bind(scopes) -> str:
    """The one bind address of a port's live listener scopes ("*" = a wildcard), "" for none or several."""
    addrs = {s["addr"] for s in scopes}
    return addrs.pop() if len(addrs) == 1 else ""


def bind_fields(scopes, live: bool) -> dict:
    """A raw row's `bind` (`single_bind`, "" without a live listener) and `binds`: every address when the port listens
    on several ("*" as the wildcard it stands for), else []."""
    wild = "0.0.0.0" if any(s["addr"] == "*" and s.get("family") != "ipv6" for s in scopes) else "::"
    addrs = sorted({wild if s["addr"] == "*" else s["addr"] for s in scopes}) if live else []
    return {"bind": single_bind(scopes) if live else "", "binds": addrs if len({s["addr"] for s in scopes}) > 1 else []}


def raw_link(stack, comp, inst, pages) -> dict:
    """A raw-port row's label "<stack> @rN" and its link: the page of the same component on that radio, else the stack's
    Settings. Without a radio the label is the stack's name."""
    rid = commands.own_rid(inst)
    page = next((p for p in pages if rid and p.component_id == comp.id and p.page_id.partition("@")[2] == rid), None)
    return {"name": f"{stack.name} @{rid}" if rid else stack.name, "rid": rid, "component": comp.id,
            "cfg": "" if page else stack.id, "anchor": page.anchor if page else f"#stack-settings-{stack.id}"}


def home_rows(rows: list, insts, started: bool = True, unread: bool = False) -> list:
    """One stack's rows of the home page's webserver box: its pages (`kind="stack"`), then its raw ports
    (`kind="port"`).

    - `insts` are the running instances, None = unknown; a stack that is not `started` runs none. A row without a radio
      counts as running while the stack is started.
    - A page stays while its instance runs or that is unknown. Else it stays, marked `stopped`, while its proxy is
      `live` or its direct upstream is not absent, or its proxy is enabled and `unread`: no listener is proven absent.
    - A raw port stays while its instance runs. Else it stays while its listener is not absent, marked `stopped` unless
      the running set is unknown: an open socket must still count in the security pill.
    - Raw ports of equal listeners (component, bind address, port, scope, verdict) are one row: one that is not
      `stopped` first, then one with a radio. Another verdict keeps its own row.
    - A page without a proxy and the raw port of the same listener (component, port, radio) show as one line: the raw
      row is marked `merged`, the page names it in `raw_key`. The raw row stays in the list, so the security pill counts
      it.
    - `direct_level` colours the link to a page's own port: the worst level of that port's raw rows. Without one it is
      green only for a listener on loopback.
    - Only a raw row with a `bind` is folded or merged: "" is absent, unverified or on several addresses."""
    running = set() if not started else None if insts is None else {i.rid for i in insts} | {""}
    pages = []
    for r in (r for r in rows if r["kind"] == "stack"):
        if running is None or r["rid"] in running:
            pages.append(r)
        elif r["live"] or r["direct_scope"] not in ("absent", None, "") or (unread and r["posture"]):
            pages.append({**r, "stopped": True})
    others = {(r["component"], r["port"], r["rid"]) for r in rows if r["kind"] == "port" and r.get("foreign")}
    for p in pages:
        own = [r["exposure"]["level"] for r in rows if r["kind"] == "port"
               and (r["component"], r["port"]) == (p["component"], p["direct_port"])]
        p["direct_level"] = max(own, key=exposure_hints.RANK.__getitem__) if own else \
            "ok" if p["direct_scope"] == "loopback" else "warn"
        # another program listens where a not-proxied page would
        p["foreign"] = not p["posture"] and (p["component"], p["direct_port"], p["rid"]) in others
    kept = {""} if running is None else running        # raw rows kept whatever their listener
    ports = [r if r["rid"] in kept or running is None else {**r, "stopped": True}
             for r in rows if r["kind"] == "port" and (r["rid"] in kept or r["live_scope"] != "absent")]
    # Equal listeners are one row: one that is not stopped first, then one with a radio.
    keyed = [((r["component"], r["bind"], r["port"], r["live_scope"], r["exposure"]["level"], r["exposure"]["label"]), r)
             for r in ports]
    best: dict = {}
    for k, r in keyed:
        if r["bind"]:
            best[k] = min(best.get(k, r), r, key=lambda x: (x.get("stopped", False), not x["rid"]))
    ports = [r for k, r in keyed if not r["bind"] or best[k] is r]
    for r in ports:
        p = next((p for p in pages if r["bind"] and not p.get("raw_key") and not p["posture"]
                  and (p["component"], p["direct_port"], p["rid"]) == (r["component"], r["port"], r["rid"])), None)
        if p is not None:
            p["raw_key"] = r["merge_key"] = f"{r['component']}@{r['rid']} {r['bind']}:{r['port']}"
            r["merged"] = True
    return pages + ports


_AUTH_LABEL = {"no-auth": "no-auth", "local-open-remote-auth": "remote-auth",
               "auth-everywhere": "auth-everywhere"}


def posture(*, local: bool, public: bool, access_mode: str, has_cidrs: bool = True,
            scheme: str = "https", firewall_contained: bool | None = None) -> dict:
    """The security state of one listener, the console's or a stack proxy's, as pill levels ("ok", "warn", "bad").

    `public`: all source addresses are allowed, not merely a non-loopback bind. `has_cidrs`: an allowed range is set.
    `iface` is Local (loopback), LAN, All interfaces (`public`) or unset (off loopback without a range). Each item has
    its own level, so a good one does not hide a bad one; `sec_level` is the worst of them."""
    auth = _AUTH_LABEL.get(access_mode, access_mode)
    exposed = not local
    # An unknown access mode (a typo, a hand edit) counts as not authenticated.
    authed = access_mode in ("local-open-remote-auth", "auth-everywhere")
    if local:
        iface = "Local"
    elif public:
        iface = "All interfaces"
    elif has_cidrs:
        iface = "LAN"
    else:
        iface = "unset"           # off loopback, no CIDRs: plan_exposure refuses it
    # A verified firewall that limits the listener makes "no authentication" yellow instead of red: reachable, but only
    # from the allowed sources. Remote cleartext http stays red (`scheme_level`).
    contained = firewall_contained is True and exposed and not authed and not public and has_cidrs
    if exposed and not authed:
        sec_level = "warn" if contained else "bad"
    elif exposed and authed and (public or not has_cidrs):
        # Every address is allowed, or no range is set (`exposure_warnings` warns about that one).
        sec_level = "warn"
    else:
        sec_level = "ok"
    # `sec_level` above holds the verdict on missing authentication too, and the worst wins: soften both or neither.
    auth_level = "ok" if (authed or local) else ("warn" if contained else "bad")
    iface_level = "warn" if iface in ("All interfaces", "unset") else "ok"
    scheme_level = "ok" if scheme == "https" or local else "bad"      # plain http that only this box can reach is fine
    sec_level = max(sec_level, auth_level, iface_level, scheme_level, key=exposure_hints.RANK.__getitem__)
    # Why it is yellow: `restricted_noauth` is only a listener without authentication that a verified firewall limits,
    # any other yellow is a `review`.
    warn_reason = "restricted_noauth" if (contained and sec_level == "warn") else (
        "review" if sec_level == "warn" else "")
    return {"iface": iface, "auth": auth, "sec_level": sec_level, "scheme": scheme,
            "auth_level": auth_level, "iface_level": iface_level, "scheme_level": scheme_level,
            "warn_reason": warn_reason}


def posture_for(desired: dict, applied: dict | None, live_scope: str,
                firewall_contained: bool | None = None) -> dict:
    """`posture()` of a listener from what is live, not from what is saved.

    A saved change takes effect at Apply. Until then nginx serves the old policy, so colours from the saved one could
    show a listener as safe that is not.

      * `exposed`: the applied policy. Without one nothing is known: no authentication, no ranges, so red. An
        Apply records one.
      * `loopback`: local, whatever a policy says; access mode and scheme are the applied ones, else the saved ones.
      * else (`absent`, unknown): the saved settings. Unknown is not proven: safe saved settings are yellow.

    `applied`: one listener's fields from `applied_snapshot_of`. A verified firewall may soften the applied verdict: it
    is evidence about the running socket."""
    if live_scope == "loopback":
        pol = applied or {}
        return posture(local=True, public=False,
                       access_mode=pol.get("access_mode", desired["access_mode"]),
                       has_cidrs=bool(pol.get("allowed_cidrs", ())) if pol else desired["has_cidrs"],
                       scheme=pol.get("scheme", desired["scheme"]))
    if live_scope != "exposed":
        saved = posture(local=desired["local"], public=desired["public"],
                        access_mode=desired["access_mode"], has_cidrs=desired["has_cidrs"],
                        scheme=desired["scheme"], firewall_contained=firewall_contained)
        if live_scope != "absent" and saved["sec_level"] == "ok":
            plain = desired["local"] and desired["scheme"] != "https"
            saved.update({"scheme_level" if plain else "iface_level": "warn"}, sec_level="warn", warn_reason="unread")
        return saved
    if not applied:
        # Nothing is known about this listener: "unknown" is not authenticated, no CIDRs reads "unset". The firewall is
        # left out on purpose: it softens "no authentication", and whether there is any is not known here.
        return posture(local=False, public=False, access_mode="unknown", has_cidrs=False,
                       scheme=desired["scheme"])
    return posture(local=False, public=cidr_set_is_public(applied.get("allowed_cidrs")),
                   access_mode=applied.get("access_mode", "unknown"),
                   has_cidrs=bool(applied.get("allowed_cidrs")),
                   scheme=applied.get("scheme", desired["scheme"]),
                   firewall_contained=firewall_contained)


def page_policy(swc) -> dict:
    """One page's settings, in the form the applied record keeps them."""
    return {"stack_id": swc.stack_id, "mode": swc.mode,
            # the address `_stack_blocks` makes the proxy listen on
            "bind": "0.0.0.0" if swc.remote else "127.0.0.1",
            "remote": bool(swc.remote), "port": int(swc.port),
            "scheme": swc.scheme, "access_mode": swc.access_mode,
            "allowed_cidrs": list(swc.allowed_cidrs),
            # The mode's name, not the range (`posture_for` reads the range). It stays: an automatic Apply compares
            # stored settings as a whole with this form.
            "public": swc.mode == "public"}


def applied_snapshot_of(cfg: WebserverConfig, stack_webs=()) -> dict:
    """The policy of the console and of each enabled proxy, in the form `record_applied` stores."""
    return {
        "console": {"bind": cfg.bind, "port": int(cfg.port), "scheme": cfg.scheme,
                    "access_mode": cfg.access_mode,
                    "allowed_cidrs": list(cfg.allowed_cidrs),
                    "public": cidr_set_is_public(cfg.allowed_cidrs)},
        "proxies": [page_policy(p.swc) for p in stack_webs if p.swc.enabled],
    }


def read_applied(paths: Paths) -> dict:
    """The policy nginx was last proven to run, or {}: no record, or one that is not well-formed. {} means unknown, and
    `posture_for` shows an exposed listener with an unknown policy red."""
    snap = read_evidence(paths).get("applied_snapshot")
    if not isinstance(snap, dict):
        return {}
    if not isinstance(snap.get("console"), dict) or not isinstance(snap.get("proxies"), list):
        return {}
    return snap


def live_lock(paths: Paths):
    """nginx's config file and the applied record are changed, and compared with each other, under this one lock. It
    covers file work only, no reload, restart or wait. It is not reentrant."""
    from . import reslock
    return reslock.operation_lock(paths, "webserver-live", "webserver-live", blocking=True)


def drop_applied(paths: Paths) -> None:
    """Forget the applied record: nginx runs something else and it is not known what. Under `live_lock`."""
    write_evidence(paths, {k: v for k, v in read_evidence(paths).items() if k not in ("schema", "applied_snapshot")})


def applied_proxy(applied: dict, stack_id: str, any_radio: bool = False) -> dict:
    """One page's entry from an applied snapshot, or `{}` (unknown => conservative). `any_radio`: the one page of a stack
    with fixed ports, which nginx may still have under another radio's id than the saved settings."""
    def known_as(key):
        return str(key).partition("@")[0] if any_radio else key
    for p in (applied or {}).get("proxies") or []:
        if isinstance(p, dict) and known_as(p.get("stack_id")) == known_as(stack_id):
            return p
    return {}


def saved_pages(policy: dict) -> list:
    """The page settings that an Apply's record or marker confirms. LHPC 0.17.0 wrote the served pages only."""
    return policy["saved"] if "saved" in policy else policy["proxies"]


def record_applied(paths: Paths, policy: dict) -> dict:
    """Store `policy` (`_ws_policy`) as the one nginx runs. Call it only once the activation is proven: a config that is
    merely saved or verified must not be recorded. Under `live_lock`."""
    from . import proxy_rerender, runtime_fs
    proxy_rerender.clear(paths)                # nginx loaded this release's config: no re-render is owed
    runtime_fs.unlink(paths, paths.under(*proxy_rerender.REPLACED))
    ev = read_evidence(paths)
    if not ev:
        return {}                              # no evidence to add it to
    snap = {**policy, "at": _now_iso()}
    write_evidence(paths, {**{k: v for k, v in ev.items() if k != "schema"},
                           "applied_snapshot": snap})
    return snap


def forget_pages(paths: Paths, rid: str, moved: dict) -> None:
    """Radio `rid` is removed: its pages go from the record's saved settings, and one whose settings move ({old id: new
    id}) gets its new id there, so that a later page under a free id is not taken for one of an earlier Apply."""
    with live_lock(paths):
        snap = read_applied(paths)
        if not snap:
            return
        pages = {p["stack_id"]: p for p in saved_pages(snap)}
        left = {key: p for key, p in pages.items() if key.partition("@")[2] != rid}
        left |= {new: {**pages[old], "stack_id": new} for old, new in moved.items() if old in pages}
        ev = {k: v for k, v in read_evidence(paths).items() if k != "schema"}
        write_evidence(paths, {**ev, "applied_snapshot": {**snap, "saved": list(left.values())}})


def exposure_warnings(*, remote: bool, access_mode: str, allowed_cidrs, bind: str, port: int,
                      live_scope, posture: dict | None = None, name: str = "", known: bool = True) -> list:
    """The remote-access warnings of one listener, worded the same for the console and a stack proxy. `remote`: what is
    wanted. `live_scope`: what listens ("exposed", "loopback", "absent", None = not known). `posture`, `name`: the
    listener's; a live exposed one is warned about in the colour and the words of Home's Webserver box. A saved setting
    that this does not cover keeps its own warning. A caller may add its own. Without `known` the saved settings could not be
    read: only what the listener itself shows is said."""
    seen = posture if posture and live_scope == "exposed" else {}
    w = exposure_hints.warnings(seen, name) if seen else []
    if not known:
        return w
    judged = bool(w)
    if remote and access_mode == "no-auth" and seen.get("auth") != "no-auth":
        w.append({"level": "danger", "text": "Remote access is enabled without client authentication."})
    if remote and not allowed_cidrs and not (seen.get("iface") == "unset" and seen.get("auth_level") == "ok"):
        w.append({"level": "warn", "text": "Remote exposure desired but no allowed source CIDR is set."})
    if remote:
        if live_scope == "exposed":
            w.append({"level": "info" if judged else "ok", "text": f"Remote listener active on {bind}:{port}."})
        elif live_scope == "loopback":
            w.append({"level": "warn", "text": "Remote exposure is enabled but the listener is still "
                                               "loopback-only — run Apply to rebind nginx to 0.0.0.0."})
        else:            # "absent", or None: nothing is proven
            w.append({"level": "warn", "text": "Remote exposure is enabled but no listener is confirmed — run "
                                               "`lhpc webserver start-service`, or apply/repair the webserver."})
    elif live_scope == "exposed":
        # Saved but not applied: the listener is still open to others, so "loopback only" would be wrong.
        w.append({"level": "warn", "text": f"Remote exposure is disabled, but the listener on port {port} "
                                           "is still exposed — run Apply to close it."})
    elif live_scope is None:
        w.append({"level": "warn", "text": f"Remote exposure is disabled, but whether port {port} is still exposed "
                                           "can't be read right now."})
    elif live_scope == "absent":
        w.append({"level": "info", "text": f"Remote exposure is disabled — nothing listens on port {port}."})
    else:
        w.append({"level": "info", "text": "Remote exposure is disabled — listening on loopback only."})
    return w


# --------------------------------------------------------------------------- nginx config generation

def _abs(paths: Paths, parts) -> str:
    return str(paths.under(*parts))


@dataclass(frozen=True)
class StackWebProxy:
    """One proxied web PAGE's reverse proxy: the operator's LISTENER policy (`swc`) plus the UPSTREAM, which
    is read from the manifest endpoint and is NEVER operator-settable.

    Keeping `swc.scheme` (listener) and `upstream_scheme` apart is deliberate: MeshCom's upstream is
    plain http on loopback, and that must not talk anyone into dropping TLS on the public listener."""

    swc: object                    # config.StackWebConfig
    upstream_address: str            # "127.0.0.1:18083"
    upstream_scheme: str             # "http" | "https"
    deny_paths: tuple = ()           # request paths this proxy refuses (rendered as 404 regex locations)
    deny_notice: bool = False        # refuse with a 200 + the backend's error shape (see below)
    page_id: str = ""                # the page served; `swc.stack_id` is the id its settings are saved under
    start_page: bool = False         # an address that names no file gets the start page (see _START_PAGE)
    isolated: bool = False           # its answers carry the two headers of _ISOLATED
    own_page: bool = False           # its server is told which requests come from this page (see _own_page)

    @classmethod
    def of(cls, swc, page) -> StackWebProxy:
        """The proxy of `page` (model.WebPage) under its saved settings."""
        return cls(swc, page.address, page.scheme, page.deny_paths, page.deny_notice, page.page_id,
                   page.start_page, page.isolated, page.own_page)


def nginx_token(stack_id: str) -> str:
    """A page id (a stack id, or `<stack>-<component>`) reduced to `[a-z0-9_]` for use in nginx
    VARIABLE / `map` / `upstream` names.

    Stack ids may contain `-`, `.`, `@` (`validators.path_component`), none of which are legal in an
    nginx variable name. Never interpolate a raw id into one. Folding is lossy by design, so callers
    must collision-check across the set (`assert_distinct_tokens`)."""
    out = "".join(ch if ch.isalnum() and ch.isascii() else "_" for ch in stack_id.lower())
    return out or "_"


def assert_distinct_tokens(stack_ids) -> dict:
    """{stack_id: token}, or raise when two ids fold to the same nginx token.

    `mesh-com` and `mesh_com` both fold to `mesh_com`; silently merging their proxy blocks would
    hand one stack's UI the other's access policy. Refuse to render instead."""
    seen: dict = {}
    out: dict = {}
    for sid in stack_ids:
        tok = nginx_token(sid)
        if tok in seen:
            raise ValueError(f"stack ids {seen[tok]!r} and {sid!r} both map to the nginx "
                             f"identifier {tok!r} — rename one before proxying both")
        seen[tok] = sid
        out[sid] = tok
    return out


def tls_required(cfg: WebserverConfig, stack_webs=()) -> bool:
    """Does ANY public listener in the DESIRED config terminate TLS?

    The whole config's PKI needs follow from this, not from the console alone: an http console with
    an https stack proxy still needs a server certificate, and an all-http config needs none."""
    if cfg.scheme == "https":
        return True
    return any(p.swc.enabled and p.swc.scheme == "https" for p in stack_webs)


def client_auth_required(cfg: WebserverConfig, stack_webs=()) -> bool:
    """Does any TLS listener actually verify client certificates? (=> client CA + CRL must exist.)

    A `no-auth` console with a cert-auth stack proxy still makes nginx load `ssl_client_certificate`/`ssl_crl`."""
    if cfg.scheme == "https" and cfg.access_mode != "no-auth":
        return True
    return any(p.swc.enabled and p.swc.scheme == "https" and p.swc.access_mode != "no-auth"
               for p in stack_webs)


def listener_scope(system, port: int, listeners=None) -> str:
    """"loopback" | "exposed" | "absent" for a local TCP `port`, from /proc/net/tcp.

    AUTHORITATIVE, and read on THIS host — a client-side probe cannot distinguish a loopback bind
    from a firewalled one. Used to tell the operator when an upstream (e.g. meshtasticd :9443, which
    has no bind knob) is reachable directly on the LAN, bypassing this proxy's authentication.

    Pass `listeners` (one `tcp_listeners()` snapshot) to classify many ports against a SINGLE read —
    a dashboard render checks one port per endpoint/stack, and re-reading /proc/net/tcp{,6} each time
    is measurable on a Zero 2W."""
    if listeners is None:
        try:
            listeners = system.procfs.tcp_listeners()
        except Exception:
            return "absent"
    found = False
    for ln in listeners:
        if ln.port != port:
            continue
        found = True
        ip = (ln.ip or "").strip()
        # Anything not loopback answers to some other interface: 0.0.0.0, ::, or a concrete LAN IP.
        if not (ip.startswith("127.") or ip in ("::1", "0:0:0:0:0:0:0:1")):
            return "exposed"
    return "loopback" if found else "absent"


def listener_addresses(system, port: int) -> list:
    """The DEDUPLICATED non-loopback bind addresses currently listening on `port`, from the same
    /proc/net/tcp probe as `listener_scope()`.

    `listener_scope()` answers "is it exposed"; the firewall's narrowing exception additionally
    needs to know WHICH address, because the console may bind a concrete LAN address and the
    firewall candidate scopes the allow rule to exactly that address. Returns [] when nothing
    non-loopback listens (the caller then refuses rather than guessing)."""
    try:
        listeners = system.procfs.tcp_listeners()
    except Exception:
        return []
    out = []
    for ln in listeners:
        if ln.port != port:
            continue
        ip = (ln.ip or "").strip()
        if ip.startswith("127.") or ip in ("::1", "0:0:0:0:0:0:0:1"):
            continue
        if ip not in out:
            out.append(ip)
    return out


def serves_beyond_box(paths: Paths) -> bool:
    """Whether the nginx config on the disk listens on an address others reach; also when it cannot be read."""
    from . import runtime_fs
    try:
        text = runtime_fs.read_text_regular(paths, paths.under(*NGINX_CONF))
    except (OSError, PathContainmentError):
        return True
    listens = re.findall(r"^\s*listen\s+(\S+)", text, re.MULTILINE)
    # A server without a `listen` is one that nginx opens to every address.
    return not listens or any(not at.startswith("127.0.0.1:") for at in listens)


def _ssl_suffix(scheme: str) -> str:
    return " ssl" if scheme == "https" else ""


def _console_bind(cfg: WebserverConfig) -> str:
    # Bind is a validated host literal. FAIL-SAFE: unless remote exposure is explicitly enabled
    # we ALWAYS listen on loopback, regardless of a stale `bind` value — so a leftover 0.0.0.0
    # can never open a remote listener by itself.
    return cfg.bind if cfg.remote_exposed else "127.0.0.1"


def _listen(cfg: WebserverConfig) -> str:
    return f"listen {_console_bind(cfg)}:{cfg.port}{_ssl_suffix(cfg.scheme)};"   # the port is a validated int


def wanted_listeners(cfg: WebserverConfig, stack_webs) -> list:
    """(address, port, page id, danger) of each listener the rendered config asks nginx for: the console's (page "") and
    one per enabled stack page. danger: the confirmation its save needs (`plan_exposure`)."""
    return [(_console_bind(cfg), int(cfg.port), "", plan_exposure(cfg)["danger"])] + [
        (page_policy(s.swc)["bind"], int(s.swc.port), s.page_id or s.swc.stack_id,
         plan_stack_exposure(s.swc, int(cfg.port))["danger"]) for s in stack_webs if s.swc.enabled]


def _nginx_sockets(system, paths: Paths, listeners) -> set[int]:
    """The inodes of the `listeners` that this box's nginx holds, read from its master process; none without a master.
    Where they cannot be read (from the console's unit), nginx can hold only a port that its config or the record of the
    last Apply names: each socket of this user on such a port counts as nginx's."""
    if not nginx_master_active(paths):
        return set()
    if (own := system.procfs.open_sockets(_read_pid(paths))) is not None:
        return own
    try:
        told = {int(p) for p in re.findall(r"^\s*listen \S+:(\d+)", live_config(paths), re.MULTILINE)}
    except OSError:
        told = set()
    applied = read_applied(paths)
    told |= {p.get("port") for p in [applied.get("console") or {}, *applied.get("proxies", [])]}
    return {ln.inode for ln in listeners if ln.port in told and ln.uid in (None, os.getuid())}


def held_ports(system, paths: Paths) -> set[int]:
    """The ports this box's nginx listens on now (`_nginx_sockets`); none when the listeners cannot be read."""
    try:
        live = system.procfs.tcp_listeners()
    except Exception:
        return set()
    nginx = _nginx_sockets(system, paths, live)
    return {ln.port for ln in live if ln.inode in nginx}


# ::ffff:a.b.c.d as /proc/net/tcp6 writes it: an IPv6 socket bound to that IPv4 address, which it takes.
_MAPPED_V4 = "0000000000000000ffff0000"


def port_taken(bind: str, port: int, listeners, nginx: set) -> str:
    """Whether a program other than nginx listens where nginx would have to bind `bind`:`port`: on that address, or with
    a wildcard address on either side. "is"; "may be" for an IPv6 `::` socket, which can take IPv4 too (/proc does not
    tell); "" for a free port. `nginx`: the inodes that nginx holds (`_nginx_sockets`)."""
    from .probes.backends import _decode_hex_ip
    found = ""
    for ln in listeners:
        if ln.port != int(port) or ln.inode in nginx:
            continue
        mapped = ln.family == "ipv6" and ln.ip.startswith(_MAPPED_V4)
        ip = _decode_hex_ip(ln.ip[len(_MAPPED_V4):]) if mapped else ln.ip
        if (ln.family != "ipv6" or mapped) and (ip == bind or "0.0.0.0" in (ip, bind)):
            return "is"
        if ip == "::":
            found = "may be"
    return found


def first_free(system, paths: Paths, ports: list, owner_map) -> int:
    """The first of `ports` that no other program holds for the console on this box, the first one when all are taken; 0 for
    no ports."""
    return next((p for p in ports if port_in_use(system, paths, WebserverConfig(port=p), (), owner_map) is None),
                ports[0] if ports else 0)


def reset_port(system, paths: Paths, console_ports: list, owner_map) -> tuple[int, str]:
    """(the console's port after a reset, what to say when it is not the default one). While another program has the
    default port, nginx could not move there and would keep its old config, remote pages too: the console stays on the
    last of `console_ports` that no other program has."""
    from .config import console_port_problem
    default = WebserverConfig()
    if (hit := port_in_use(system, paths, default, (), owner_map)) is None:
        return default.port, ""
    others = [p for p in reversed(console_ports) if p != default.port and not console_port_problem(p)]
    port = first_free(system, paths, others, owner_map) or default.port
    return port, f"; the console stays on port {port}: {hit['port']} {hit['held']} in use by another program"


def port_in_use(system, paths: Paths, cfg: WebserverConfig, stack_webs, owner_map) -> dict | None:
    """The first listener the config asks for (`wanted_listeners`) that another program holds on the live box
    (`port_taken`), else None; None too when the listeners cannot be read. nginx cannot bind such a port, and a reload
    then keeps its whole old config and still reports success.

    port; held: "is" or "may be" (in use); page: its page id, "" for the console; phrase: what the forms want typed to
    save another port for it, "" for a listener on this box only; free: the port to offer (`listeners.free_port_near`),
    else None; whose, search: the sentences that say whose port it is and which one is free; command: the command that
    saves the free port, or ""."""
    from . import listeners as _listeners
    from .config import ConfigError
    try:
        live = system.procfs.tcp_listeners()
    except Exception:
        return None
    nginx = _nginx_sockets(system, paths, live)
    hit = next(((held, *w) for w in wanted_listeners(cfg, stack_webs)
                if (held := port_taken(*w[:2], live, nginx))), None)
    if hit is None:
        return None
    held, _bind, port, page, danger = hit
    phrase = {"none": "", "normal": "enable-remote", "elevated": "enable-remote-danger"}[danger]
    try:
        first, last, free = _listeners.free_port_near(owner_map(), port, live)
        search = f"{free} is free." if free else f"No port from {first} to {last} is free."
    except ConfigError as exc:
        free, search = None, f"Which port is free is not known: {exc}."
    command = (f"lhpc webserver proxy {page} --port {free}" + (f" --confirm-phrase {phrase}" if phrase else "")
               if page else f"lhpc webserver configure --port {free}") if free else ""
    return {"port": port, "held": held, "page": page, "phrase": phrase, "free": free, "search": search,
            "command": command, "whose": f"{port} is set for {f'the {page} web page' if page else 'the console'}."}


def _need_auth_map(cfg: WebserverConfig) -> str:
    """A `map` producing $lhpc_need_auth (1 => reject) from peer + client-verify result.
    Revocation enforces here: a revoked cert yields $ssl_client_verify=FAILED => need_auth=1."""
    if cfg.access_mode == "no-auth":
        return ('map "$ssl_client_verify" $lhpc_need_auth {\n'
                '        default 0;\n'
                '    }')
    if cfg.access_mode == "auth-everywhere":
        return ('map "$ssl_client_verify" $lhpc_need_auth {\n'
                '        default 1;\n'
                '        "SUCCESS" 0;\n'
                '    }')
    # local-open-remote-auth: loopback always ok; remote requires SUCCESS.
    return ('map "$lhpc_peer:$ssl_client_verify" $lhpc_need_auth {\n'
            '        default 1;\n'
            '        "~^loopback:" 0;\n'
            '        "~^remote:SUCCESS$" 0;\n'
            '    }')


def _verify_client(cfg: WebserverConfig) -> str:
    if cfg.access_mode == "no-auth":
        return "ssl_verify_client off;"
    if cfg.access_mode == "auth-everywhere":
        # Prefer mandatory handshake-level verification where safe.
        return "ssl_verify_client on;"
    return "ssl_verify_client optional;"


def _allow_deny(cfg: WebserverConfig) -> str:
    """Source-address allow list on the REAL peer address. Loopback is always allowed; when
    exposed remotely, only the configured CIDRs; everything else denied. IPv4 CIDRs only
    (IPv6 remote rejected upstream)."""
    lines = ["allow 127.0.0.1;", "        allow ::1;"]
    if cfg.remote_exposed:
        for c in cfg.allowed_cidrs:      # already normalized IPv4 CIDRs
            lines.append(f"        allow {c};")
    lines.append("        deny all;")
    return "\n        ".join(lines)


def _stack_need_auth_map(swc, tok: str) -> str:
    """Per-stack `$lhpc_need_auth_<tok>` (1 => reject). Same policy vocabulary as the console."""
    if swc.access_mode == "no-auth":
        return (f'map "$ssl_client_verify" $lhpc_need_auth_{tok} {{\n'
                f'        default 0;\n'
                f'    }}')
    if swc.access_mode == "auth-everywhere":
        return (f'map "$ssl_client_verify" $lhpc_need_auth_{tok} {{\n'
                f'        default 1;\n'
                f'        "SUCCESS" 0;\n'
                f'    }}')
    return (f'map "$lhpc_peer:$ssl_client_verify" $lhpc_need_auth_{tok} {{\n'
            f'        default 1;\n'
            f'        "~^loopback:" 0;\n'
            f'        "~^remote:SUCCESS$" 0;\n'
            f'    }}')


def _stack_allow_deny(swc) -> str:
    lines = ["allow 127.0.0.1;", "        allow ::1;"]
    if swc.remote:
        for c in swc.allowed_cidrs:
            lines.append(f"        allow {c};")
    lines.append("        deny all;")
    return "\n        ".join(lines)


def deny_location_regex(path: str) -> str:
    """The nginx location regex that refuses `path`, its spellings with other punctuation and its sub-paths.

    CherryPy (openHop) folds punctuation in a path segment to `_` (`/api/set-mode` reaches `set_mode`) and takes further
    segments as arguments (`/api/config_export/true`): an exact `location = P` lets both through. So each character but
    a letter, a digit or `/` matches any punctuation, and a sub-path is refused too. A regex location wins over the
    `location /` prefix."""
    base = path.rstrip("/") or "/"
    pat = "".join(ch if (ch.isalnum() and ch.isascii()) or ch == "/" else "[^A-Za-z0-9/]"
                  for ch in base)
    return f"^{pat}(/.*)?$"


DENY_NOTICE_BODY = '{"success": false, "error": "Managed by LoRaHAM Pi Control"}'


def _stack_deny_locations(s) -> str:
    """`location ~` blocks that refuse LHPC-owned operations a proxied web-UI backend exposes
    (factory reset, radio/GPS mutation, configuration, …) — one per declared deny path (a
    trailing-slash duplicate folds into its base), in the spelling-tolerant form of
    `deny_location_regex`. Enforced at LHPC's perimeter; the backend is loopback-only."""
    paths = getattr(s, "deny_paths", ()) or ()
    if not paths:
        return ""
    out, seen = [], set()
    for p in paths:
        base = p.rstrip("/") or "/"
        if base in seen:
            continue
        seen.add(base)
        # Not a 403: openHop's dashboard takes one for a lost login and logs the operator out. With the 404 one feature
        # fails. `deny_notice` answers 200 with openHop's own error shape, so the dashboard keeps the login; how a page
        # shows the error is the page's own.
        answer = (f"default_type application/json; return 200 '{DENY_NOTICE_BODY}';"
                  if getattr(s, "deny_notice", False) else "return 404;")
        out.append(f"        location ~ {deny_location_regex(base)} {{ {answer} }}")
    return "\n".join(out)


# Plain http to a TLS listener (nginx's code 497) is sent on to https, to the address and port that the browser typed: an
# SSH tunnel can have another port than the listener. A 302: a browser keeps a 301, also when the listener is later set to
# plain http.
_HTTP_TO_HTTPS = "        error_page 497 https://$http_host$request_uri;\n"


# LHPC sets no HSTS policy: a browser applies one to the whole host name, every port, and would then refuse the
# plain-http pages of other programs on the box. Each TLS listener (the console, a stack UI proxy) sends `max-age=0`,
# which a browser obeys on its next https visit by dropping a policy it kept from an older LHPC (RFC 6797 6.1.1).
_HSTS_CLEAR = '        add_header Strict-Transport-Security "max-age=0" always;\n'


# With these a browser closes the page off from other sites' pages and gives it the storage for a database. Upstream's guide
# names `credentialless`; `require-corp` is the stricter form, which Safari and Firefox on Android know too (MDN). They
# belong beside the line above: an `add_header` inside a `location` would drop both.
_ISOLATED = ('        add_header Cross-Origin-Opener-Policy "same-origin" always;\n'
             '        add_header Cross-Origin-Embedder-Policy "require-corp" always;\n')


# The addresses that a one-page web UI writes itself (/nodes, /map/13.4/52.5/14) name no file of its server. The last part
# of a file's address has a dot: it stays as it is, so a missing file is still a 404, and so does everything under /api/.
_START_PAGE = "            rewrite ^/(?!api/)(.*/)?[^/.]*$ /index.html break;\n"


def _own_page(s: StackWebProxy, tok: str) -> tuple:
    """(map, Host, Origin) for a server that refuses a page whose address is not one of its own (`proxy_own_page`).

    The sender is the page itself when `Origin` is the address the browser asked: only then the server gets its own
    scheme there. Any other sender goes on as it came, so the server still refuses another site's page.
    On https the server also gets its own address as `Host`: a site that points its name at this box fails at the
    certificate. Plain http has no such guard, so there the server judges the name that was typed."""
    host = s.upstream_address if s.swc.scheme == "https" else "$http_host"
    return (f'    map "$http_origin $scheme://$http_host" $lhpc_origin_{tok} {{\n'
            f'        default $http_origin;\n'
            f'        "~^(\\S+) \\1$" "{s.upstream_scheme}://{host}";\n'
            f'    }}', host, f"            proxy_set_header Origin $lhpc_origin_{tok};\n")


def _stack_blocks(paths: Paths, cfg: WebserverConfig, stack_webs) -> tuple:
    """(http_prelude, server_blocks) for the per-stack web-UI proxies. ('', '') when none are
    enabled — which is what keeps a default deployment's config byte-identical."""
    active = [s for s in stack_webs if s.swc.enabled]
    if not active:
        return "", ""
    tokens = assert_distinct_tokens([s.swc.stack_id for s in active])
    server_crt = _abs(paths, ("config", "tls", "server", "server.crt"))
    server_key = _abs(paths, ("config", "tls", "server", "server.key"))
    client_ca = _abs(paths, ("config", "tls", "client-ca", "ca.crt"))
    crl = _abs(paths, ("config", "tls", "client-ca", "crl.pem"))

    # Emitted ONLY when at least one proxy block exists; these UIs use websockets.
    prelude = ['    map $http_upgrade $lhpc_conn_upgrade {\n'
               '        default upgrade;\n'
               '        "" close;\n'
               '    }']
    blocks = []
    for s in active:
        swc, tok = s.swc, tokens[s.swc.stack_id]
        prelude.append(f"    upstream lhpc_ui_{tok} {{ server {s.upstream_address}; }}")
        prelude.append(f"    {_stack_need_auth_map(swc, tok)}")
        # With the port, as the browser typed it: an app may compare it with the page's own address.
        host, origin = "$http_host", ""
        if s.own_page:
            own, host, origin = _own_page(s, tok)
            prelude.append(own)
        # LISTENER scheme is the operator's choice; UPSTREAM scheme comes from the manifest
        # endpoint. They are independent: a cleartext upstream must never disable outside TLS.
        #
        # The bind follows THIS stack's own mode, not the console's `cfg.bind`. The two are separately
        # confirmed policies: resetting the console to loopback must not silently relocate a mesh UI
        # the operator deliberately exposed, and vice versa. The CIDR gate below is the access control.
        listen_bind = "0.0.0.0" if swc.remote else "127.0.0.1"
        tls = ""
        if swc.scheme == "https":
            tls = (f"        ssl_certificate {server_crt};\n"
                   f"        ssl_certificate_key {server_key};\n"
                   f"        ssl_protocols TLSv1.2 TLSv1.3;\n" + _HTTP_TO_HTTPS)
            if swc.access_mode != "no-auth":
                # The SAME client CA as the console: one client certificate authenticates everywhere.
                tls += (f"        ssl_client_certificate {client_ca};\n"
                        f"        ssl_crl {crl};\n")
            tls += f"        {_verify_client(swc)}\n" + _HSTS_CLEAR + (_ISOLATED if s.isolated else "")
        # A self-signed loopback upstream (meshtasticd) cannot be verified and needs no verification.
        proxy_ssl = "            proxy_ssl_verify off;\n" if s.upstream_scheme == "https" else ""
        blocks.append(f"""
    # {swc.stack_id} web UI -> {s.upstream_scheme}://{s.upstream_address}
    server {{
        listen {listen_bind}:{swc.port}{_ssl_suffix(swc.scheme)};
        server_name _;
{tls}
        {_stack_allow_deny(swc)}
{_stack_deny_locations(s)}
        # Same branded fallback the console block gets: a stack UI whose upstream is down (stopped,
        # restarting, or crashed) must not answer with nginx's raw "502 Bad Gateway". The page is
        # written unconditionally by stage_and_validate() before every validation, so it is always
        # present wherever this references it — if that write ever becomes conditional, every 502
        # here silently degrades into a misleading 404.
        error_page 502 503 504 /_lhpc_updating.html;
        location = /_lhpc_updating.html {{
            internal;
            alias {_abs(paths, _UPDATING_PAGE)};
        }}

        location / {{
            # An error line quotes the whole address, a login token in it too (the access log's format cuts it).
            # So only `crit` and higher are written here, and such a line can still quote it; the access log has the
            # failed request itself.
            error_log {_abs(paths, _ERR_LOG)} crit;
            if ($lhpc_need_auth_{tok}) {{ return 403; }}
{_START_PAGE if s.start_page else ""}            # The app decides how large an upload may be: nginx's own limit of 1 MiB refuses a MeshChat message with a
            # photo. The body goes to the app as it arrives, nginx writes no copy of it to the box's disk.
            client_max_body_size 0;
            proxy_request_buffering off;

            proxy_pass {s.upstream_scheme}://lhpc_ui_{tok};
{proxy_ssl}            proxy_http_version 1.1;
            proxy_set_header Host {host};
{origin}            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $lhpc_conn_upgrade;

            proxy_set_header X-Forwarded-For "";
            proxy_set_header X-Forwarded-Proto "";
            proxy_set_header X-Forwarded-Host "";
            proxy_set_header Forwarded "";
        }}
    }}
""")
    return "\n".join(prelude) + "\n", "".join(blocks)


def render_nginx_config(paths: Paths, cfg: WebserverConfig, stack_webs=()) -> str:
    """Generate the complete nginx config. ONLY validated typed data + fixed LHPC paths are
    interpolated; the structure is a fixed template. A rootless (user) nginx: writable pid,
    logs and temp dirs live under the runtime root; TLS terminates here; the backend is the
    Waitress Unix socket. Untrusted forwarded headers are stripped and replaced with
    nginx-set evidence headers.

    `stack_webs` is a sequence of `StackWebProxy` (per-stack web-UI reverse proxies). It defaults to
    empty, and an empty set renders BYTE-IDENTICALLY to the console-only config — the websocket `map`,
    the upstreams and the extra server blocks all appear only when a stack is actually proxied."""
    sock = _abs(paths, WAITRESS_SOCK)
    server_crt = _abs(paths, ("config", "tls", "server", "server.crt"))
    server_key = _abs(paths, ("config", "tls", "server", "server.key"))
    client_ca = _abs(paths, ("config", "tls", "client-ca", "ca.crt"))
    crl = _abs(paths, ("config", "tls", "client-ca", "crl.pem"))
    # No TLS => no client-cert material and no HSTS header (a browser ignores it over http).
    if cfg.scheme == "http":
        tls_lines = ""
        mtls = ""
        verify = ""
        hsts = ""
    else:
        tls_lines = (f"        ssl_certificate {server_crt};\n"
                     f"        ssl_certificate_key {server_key};\n"
                     f"        ssl_protocols TLSv1.2 TLSv1.3;\n"
                     f"        ssl_prefer_server_ciphers on;\n"
                     f"        ssl_session_timeout 10m;\n" + _HTTP_TO_HTTPS)
        mtls = "" if cfg.access_mode == "no-auth" else (
            f"    ssl_client_certificate {client_ca};\n"
            f"    ssl_crl {crl};\n")
        verify = f"        {_verify_client(cfg)}\n"
        hsts = _HSTS_CLEAR
    ui_prelude, ui_blocks = _stack_blocks(paths, cfg, stack_webs)
    return f"""# Generated by LoRaHAM Pi Control — DO NOT EDIT (regenerated on Apply).
# Rootless nginx: TLS boundary on {cfg.bind}:{cfg.port}; backend = Waitress unix socket.
pid {_abs(paths, NGINX_PID)};
error_log {_abs(paths, _ERR_LOG)} warn;
worker_processes 1;
events {{ worker_connections 256; }}
http {{
    # Non-2xx/3xx, plus one line per client-certificate login (the first request after a full TLS
    # handshake with a verified cert). A console page polls continuously, so routine success is the
    # bulk of the traffic and none of the evidence (6,836 of 6,919 lines on 2026-09-15). The
    # console's controller-logs pass caps the file (updater_units.CONTROLLER_LOGS). The format is
    # `combined` with the certificate's subject as the user, and "?..." for the query of an address:
    # openHop's dashboard sends its login token there.
    map $request $lhpc_request {{
        "~^(?P<lhpc_path>[^?]*)[?].*?(?P<lhpc_http> HTTP/[0-9.]+)?$"  "$lhpc_path?...$lhpc_http";
        default $request;
    }}
    map $http_referer $lhpc_referer {{
        "~^(?P<lhpc_page>[^?]*)[?]"  "$lhpc_page?...";
        ""  "-";
        default $http_referer;
    }}
    log_format lhpc '$remote_addr - $ssl_client_s_dn [$time_local] "$lhpc_request" $status '
                    '$body_bytes_sent "$lhpc_referer" "$http_user_agent"';
    map "$status:$ssl_client_verify:$ssl_session_reused:$connection_requests" $lhpc_loggable {{
        "~^[23][0-9][0-9]:SUCCESS:\\.:1$"  1;
        "~^[23]"  0;
        default 1;
    }}
    access_log {_abs(paths, _ACC_LOG)} lhpc if=$lhpc_loggable;
    client_body_temp_path {_abs(paths, NGINX_TEMP)}/body;
    proxy_temp_path {_abs(paths, NGINX_TEMP)}/proxy;
    fastcgi_temp_path {_abs(paths, NGINX_TEMP)}/fastcgi;
    uwsgi_temp_path {_abs(paths, NGINX_TEMP)}/uwsgi;
    scgi_temp_path {_abs(paths, NGINX_TEMP)}/scgi;
    server_tokens off;

    # Real peer classification — NEVER from a client-supplied header.
    geo $lhpc_peer {{
        default remote;
        127.0.0.0/8 loopback;
        ::1/128 loopback;
    }}
    {_need_auth_map(cfg)}

    upstream lhpc_waitress {{ server unix:{sock}; }}
{ui_prelude}
    server {{
        {_listen(cfg)}
        server_name _;
{tls_lines}{mtls}{verify}{hsts}
        # Source-address gate (real peer; loopback always, remote only from allowed CIDRs).
        {_allow_deny(cfg)}

        # When the Waitress upstream is gone (e.g. mid self-update restart), serve a branded static
        # page instead of nginx's raw "502 Bad Gateway". Served from disk, no upstream, no JS.
        error_page 502 503 504 /_lhpc_updating.html;
        location = /_lhpc_updating.html {{
            internal;
            alias {_abs(paths, _UPDATING_PAGE)};
        }}

        # The server CA CERTIFICATE (public, no key): reachable without a client certificate so a
        # browser or phone can fetch the trust first. Exact match, and the upstream URI is fixed: this
        # block reaches ONLY the app's ca.crt route (a normalised alias such as /x/../webserver/ca.crt
        # is still sent as /webserver/ca.crt).
        location = /webserver/ca.crt {{
            proxy_pass http://lhpc_waitress/webserver/ca.crt;
{_PROXY_TO_APP}        }}

        # Scripts and styles go out compressed (pages and data do not); the same gate and upstream as `/`.
        # Both spellings of the script type: Python names .js text/javascript from 3.12 on.
        location /static/ {{
            if ($lhpc_need_auth) {{ return 403; }}
            gzip on;
            gzip_vary on;
            gzip_types text/css text/javascript application/javascript;
            proxy_pass http://lhpc_waitress;
{_PROXY_TO_APP}        }}

        location / {{
            # Access-mode enforcement (revoked client cert => FAILED => rejected here).
            if ($lhpc_need_auth) {{ return 403; }}
            client_max_body_size 1g;

            proxy_pass http://lhpc_waitress;
{_PROXY_TO_APP}        }}
    }}
{ui_blocks}}}
"""


# --------------------------------------------------------------------------- validation (nginx -t)

def validate_config(system, conf_path: str) -> tuple:
    """Run `nginx -t -c <conf_path>` through the injected runner. Returns (ok, message).
    Validation ALWAYS precedes activation; a config that fails `nginx -t` is never loaded."""
    res = system.runner.run(["nginx", "-t", "-c", conf_path], _NGINX_VALIDATE_TIMEOUT_S)
    if getattr(res, "not_found", False):
        return False, f"nginx is not installed — required system dependency: {NGINX_INSTALL_CMD}"
    ok = res.returncode == 0
    # nginx writes the test result to stderr as TWO lines: the '[emerg] …' root cause followed by a
    # generic 'nginx: configuration file … test failed' tail. On failure surface the CAUSE
    # (emerg/error line), not the useless tail. nginx -t output carries no secrets, so it's safe.
    lines = [ln.strip() for ln in (res.stderr or res.stdout or "").splitlines() if ln.strip()]
    if ok:
        return True, (lines[-1] if lines else "configuration OK")
    cause = next((ln for ln in lines if "[emerg]" in ln or "[error]" in ln),
                 lines[-1] if lines else "nginx -t failed")
    return False, cause[:300]


def stage_and_validate(system, paths: Paths, cfg: WebserverConfig, stack_webs=()) -> tuple:
    """Render the config to the staged path and check it with `nginx -t`: (ok, message, the config's text). A config that
    cannot be written is not ok. The live config is not touched: the caller puts that text in its place with
    `promote_config`, never the staged file, which every Apply and every verify writes. A lock of its own keeps them from
    writing theirs before nginx has read this one."""
    from . import reslock, runtime_fs
    staged = paths.under(*NGINX_CONF_STAGED)
    try:
        # nginx makes each `*_temp_path` with a single-level mkdir and writes its pid and logs under the runtime root.
        # Without the parents `nginx -t` fails: `[emerg] mkdir() ".../state/run/nginx/body" failed`.
        runtime_fs.mkdir(paths, "state", "run", "nginx")
        runtime_fs.mkdir(paths, "logs")
        # The branded 502/503/504 fallback page nginx serves from disk (no upstream, no JS).
        runtime_fs.atomic_write(paths, paths.under(*_UPDATING_PAGE), _UPDATING_PAGE_HTML, mode=0o644)
        conf = render_nginx_config(paths, cfg, stack_webs)
        with reslock.operation_lock(paths, "webserver-draft", "webserver-draft", blocking=True):
            runtime_fs.atomic_write(paths, staged, conf, mode=0o644)
            ok, msg = validate_config(system, str(staged))
    except (OSError, PathContainmentError) as exc:                  # e.g. a full disk
        return False, f"the nginx config could not be written: {exc}", ""
    return ok, msg, conf


# No external assets: the upstream may be down. The page does not refresh itself.
_UPDATING_PAGE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Not responding — LoRaHAM Pi Control</title>
<style>
  body { font-family: system-ui, sans-serif; background: #f4f6f9; color: #223; margin: 0;
         display: flex; min-height: 100vh; align-items: center; justify-content: center; }
  .card { background: #fff; border: 1px solid #dbe1e8; border-radius: 12px; padding: 2rem 2.4rem;
          box-shadow: 0 2px 10px rgba(0,0,0,.06); max-width: 30rem; text-align: center; }
  h1 { font-size: 1.3rem; margin: 0 0 .6rem; }
  p { color: #556; line-height: 1.5; }
  /* Match the console's normal outline button (border-only, fills on hover). Hardcoded — this page
     can't use style.css. */
  a.btn { display: inline-block; margin-top: 1rem; padding: .7rem 1.4rem; background: #fff;
          color: #0b5cab; border: 1px solid #0b5cab; text-decoration: none; border-radius: 8px;
          font-weight: 600; }
  a.btn:hover { background: #0b5cab; color: #fff; }
  /* Standalone page (nginx-served during the outage): can't read the console's theme choice, so it
     follows the OS scheme. */
  @media (prefers-color-scheme: dark) {
    body { background: #0e1116; color: #e6edf3; }
    .card { background: #171b21; border-color: #2a313a; box-shadow: 0 2px 10px rgba(0,0,0,.5); }
    p { color: #9aa7b4; }
    a.btn { background: #171b21; color: #58a6ff; border-color: #58a6ff; }
    a.btn:hover { background: #1f6feb; color: #fff; border-color: #1f6feb; }
  }
</style></head>
<body><div class="card">
  <h1>This page is not responding</h1>
  <p>The service behind this page is starting, restarting or stopped. This page does not refresh
     on its own &mdash; use the button below to try again, and once more if it is still coming up.</p>
  <a class="btn" href="/">Try again &rarr;</a>
</div></body></html>
"""


def live_config(paths: Paths) -> str:
    """The text of the config file that nginx loads."""
    from . import runtime_fs
    return runtime_fs.read_text_regular(paths, paths.under(*NGINX_CONF))


def promote_config(paths: Paths, conf: str) -> dict:
    """Atomically replace the live config with `conf`, the text that `stage_and_validate` returned with ok. Returns the
    applied record from before, read under the same lock: a record that a later Apply writes is never taken for it."""
    from . import proxy_rerender, runtime_fs
    with live_lock(paths):
        before = read_applied(paths)
        proxy_rerender.note_replaced(paths)
        runtime_fs.atomic_write(paths, paths.under(*NGINX_CONF), conf, mode=0o644)
    return before


def write_config(paths: Paths, conf: str) -> tuple[dict, str]:
    """`promote_config` for an answer to the operator: what it returns, and "" or why the config could not be written."""
    try:
        return promote_config(paths, conf), ""
    except (OSError, PathContainmentError) as exc:                      # e.g. a full disk
        return {}, f"the nginx config could not be written: {exc}; the previous one stays active"


# --------------------------------------------------------------------------- reload

def _read_pid(paths: Paths):
    from . import runtime_fs
    try:
        raw = runtime_fs.read_text_regular(paths, paths.under(*NGINX_PID)).strip()
    except (FileNotFoundError, OSError):
        return None
    return int(raw) if raw.isdigit() else None


def nginx_master_active(paths: Paths) -> bool:
    """Whether the process named in nginx's pid file is alive. A pid that another process has taken over counts too."""
    pid = _read_pid(paths)
    if pid is None or pid <= 1:
        return False
    from . import procident
    return procident.signal0_state(pid) == "alive"      # a pid the kernel cannot hold is gone, not an exception


def reload(system, paths: Paths) -> tuple:
    """Reload an ALREADY-RUNNING, LHPC-owned nginx master via `nginx -s reload` (the binary
    signals its own master through the pidfile). It NEVER calls systemctl and NEVER starts the
    unit — if no active master is present it returns ('repair_required', msg) and the caller
    must direct the operator to install/repair (operator context only). Returns one of:
    ('reloaded'|'failed'|'repair_required', message)."""
    if not nginx_master_active(paths):
        return "repair_required", ("LHPC nginx master not confirmed active — install or repair the webserver "
                                   "service from the operator shell")
    conf = str(paths.under(*NGINX_CONF))
    res = system.runner.run(["nginx", "-s", "reload", "-c", conf], _NGINX_VALIDATE_TIMEOUT_S)
    if getattr(res, "not_found", False):
        return "failed", "nginx binary not found"
    if res.returncode == 0:
        return "reloaded", "nginx reloaded"
    return "failed", ((res.stderr or res.stdout or "reload failed").strip().splitlines() or ["reload failed"])[-1]


def restart(system, paths: Paths) -> tuple:
    """Restart the LHPC-owned nginx user unit via `systemctl --user restart lhpc-nginx.service`.
    Unlike `reload` (SIGHUP, which cannot rebind a listen socket the old worker still holds), a
    restart runs ExecStop (`nginx -s quit`, releasing the socket) then ExecStart (a fresh bind) —
    the ONLY way a BIND CHANGE (loopback 127.0.0.1 <-> 0.0.0.0) actually takes effect. Returns one
    of ('restarted'|'failed', message)."""
    r = system.runner.run(["systemctl", "--user", "restart", "lhpc-nginx.service"],
                          NGINX_START_TIMEOUT_S)
    if getattr(r, "not_found", False):
        return "failed", "systemctl not found"
    if r.returncode == 0:
        return "restarted", "nginx restarted"
    msg = ((r.stderr or r.stdout or "").strip().splitlines() or [""])[-1]
    if not msg:
        # systemctl can fail without a message, e.g. when our own time limit ends it. Say which it was and what state
        # the unit is in: the bare "restart failed" points at nginx.
        why = (f"our restart budget of {NGINX_START_TIMEOUT_S:.0f}s expired"
               if getattr(r, "timed_out", False)
               else f"systemctl exited {r.returncode} without a message")
        act = system.runner.run(["systemctl", "--user", "is-active", "lhpc-nginx.service"], 5.0)
        state = (getattr(act, "stdout", "") or "").strip() or "unknown"
        msg = (f"{why} — the unit is now {state}"
               + ("; re-run `lhpc webserver apply` to prove the new listener"
                  if state == "active" else ""))
    # These mean that the caller cannot reach the operator's user manager: it runs as root (sudo) or inside the
    # console's unit, whose sandbox blocks %t/bus. Name the remedy.
    if "user scope bus" in msg or "Operation not permitted" in msg:
        msg += (" — `systemctl --user` needs the operator's own session: re-run `lhpc webserver "
                "apply` from an operator shell (not sudo/root, not the web console)")
    return "failed", msg


# --------------------------------------------------------------------------- effective evidence

EVIDENCE = ("state", "webserver.json")
EVIDENCE_SCHEMA = 1


def _now_iso() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat()


def read_evidence(paths: Paths) -> dict:
    """The stored evidence, or {} when it is absent, unreadable, malformed or of another schema (shown as unknown).
    It probes nothing."""
    from . import runtime_fs
    try:
        raw = runtime_fs.read_text_regular(paths, paths.under(*EVIDENCE))
    except (FileNotFoundError, OSError):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict) or data.get("schema") != EVIDENCE_SCHEMA:
        return {}
    return data


def write_evidence(paths: Paths, evidence: dict) -> None:
    """Persist effective evidence (0600). Written ONLY by an explicit verify/mutation — never
    during GET rendering."""
    from . import runtime_fs
    payload = {"schema": EVIDENCE_SCHEMA, **evidence}
    runtime_fs.write_marker(paths, paths.under(*EVIDENCE),
                            json.dumps(payload, indent=2, sort_keys=True), mode=0o600)


def store_checks(paths: Paths, evidence: dict) -> dict:
    """Store what a verify found. The applied record in the file stays, also one that is newer than `evidence`. On a
    full or read-only disk nothing is stored and the caller still gets its answer."""
    kept = {k: v for k, v in evidence.items() if k != "applied_snapshot"}
    with contextlib.suppress(OSError), live_lock(paths):
        applied = read_evidence(paths).get("applied_snapshot")
        if applied is not None:
            kept["applied_snapshot"] = applied
        write_evidence(paths, kept)
    return kept


def local_ip() -> str:
    """Best-effort primary LAN IPv4 of this host, for DISPLAY only (so the operator sees the
    address to reach the console and which IP to add to SANs/CIDRs). Reads the kernel's chosen
    source address via a connected UDP socket to a TEST-NET address — NO packet is sent and no
    service is contacted (not a network probe). Fail-soft: '' when it can't be determined."""
    import socket
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))          # RFC 5737 TEST-NET-1 — never actually contacted
        ip = s.getsockname()[0]
    except OSError:
        return ""
    finally:
        if s is not None:
            s.close()
    return "" if ip.startswith("127.") else ip


def console_urls(cfg: WebserverConfig) -> list[str]:
    """The URL(s) the console is reachable at, most useful first — for DISPLAY only.

    nginx owns the only TCP listener, so these come from the DESIRED config, not from a probe. When
    the console is not remotely exposed the LAN address is omitted entirely: it would not answer,
    and offering it would be a lie. `local_ip()` fail-softs to '' (loopback-only host, or unknown).
    The scheme follows the configured LISTENER — never a hardcoded https.
    """
    loopback = f"{cfg.scheme}://127.0.0.1:{cfg.port}/"
    if not cfg.remote_exposed:
        return [loopback]
    ip = local_ip()
    return ([f"{cfg.scheme}://{ip}:{cfg.port}/", loopback] if ip else [loopback])


def stack_ui_urls(swc, port: int | None = None) -> list:
    """The URLs a stack's proxied web page answers on, most useful first, for display only. A `local` proxy gets no LAN
    URL: it would not answer there.

    `port`: the port a listener was found on. After a saved port move nginx holds the old one until Apply, and the new
    number would connect to nothing. Without it the saved port is named."""
    if not swc.enabled:
        return []
    p = port or swc.port
    loopback = f"{swc.scheme}://127.0.0.1:{p}/"
    if not swc.remote:
        return [loopback]
    ip = local_ip()
    return ([f"{swc.scheme}://{ip}:{p}/", loopback] if ip else [loopback])


def monitor_view(paths: Paths, cfg: WebserverConfig, live_listener_scope: str | None = None,
                 served_via_nginx: bool | None = None,
                 firewall_contained: bool | None = None,
                 applied_console: dict | None = None, live_port: int | None = None,
                 unread: bool = False, unreadable: str = "", known: bool = True) -> dict:
    """What the Monitor shows: the saved settings, the stored evidence and the PKI state. It makes no network or
    subprocess probe, and the saved settings never count as proof that something is active.

    `live_listener_scope`: what the caller read from /proc just now ("exposed", "loopback", "absent"); None takes the
    scope of the last `verify()`. A string and not a bool: "absent" is not "still loopback-only".
    `applied_console`: the console's entry of `applied_snapshot_of`. `live_port`: the port a listener was found on,
    after a saved port move the old one. `unread`: the listeners could not be read, so "absent" is not proven.
    `unreadable`: why the saved settings, or a table of them, could not be read. `known`: the console's own could be, so
    `cfg` is what was saved; else it holds the defaults, and `pending` is None."""
    ev = read_evidence(paths)
    effective = ev.get("effective", {}) if isinstance(ev.get("effective"), dict) else {}
    scope = live_listener_scope if live_listener_scope is not None else effective.get("listener_scope")
    proven = (scope == "exposed") if scope is not None else bool(effective.get("remote_listener"))
    if live_listener_scope is not None:
        effective = {**effective, "remote_listener": "unknown" if unread else proven,
                     "listener_scope": "unknown" if unread else scope}
    applied_console = applied_console or {}
    port = int(live_port) if live_port else int(cfg.port)
    # With a live listener the applied bind is named: after a saved change the new one is not open yet.
    bind = cfg.bind
    if scope in ("exposed", "loopback") and applied_console.get("bind"):
        bind = applied_console["bind"]
    security = posture_for({"local": _is_loopback_bind(cfg.bind),
                            "public": cidr_set_is_public(cfg.allowed_cidrs),
                            "access_mode": cfg.access_mode,
                            "has_cidrs": bool(cfg.allowed_cidrs), "scheme": cfg.scheme},
                           applied_console, None if unread else scope, firewall_contained=firewall_contained)
    warnings = exposure_warnings(remote=cfg.remote_exposed, access_mode=cfg.access_mode,
                                 allowed_cidrs=cfg.allowed_cidrs, bind=bind, port=port,
                                 live_scope=None if unread else scope, posture=security,
                                 name=exposure_hints.page_name({"kind": "console"}), known=known)
    if unreadable:
        warnings.insert(0, {"level": "warn", "text": f"The settings cannot be read ({unreadable}). "
                            + ("" if known else "The values shown are the defaults, not yours. ")
                            + "nginx keeps the settings of its last Apply."})
    # nginx present or absent as the last verify found it, not checked here.
    checks = ev.get("checks", {})
    _st = {"ok": "present", "failed": "absent"}
    system_deps = [
        {"name": d["name"], "install": d["install"], "purpose": d["purpose"],
         "status": _st.get(checks.get("nginx_present"), "unknown")}
        for d in SYSTEM_DEPS
    ]
    if any(d["status"] == "absent" for d in system_deps):
        warnings.append({"level": "warn",
                         "text": f"nginx (system dependency) is not installed — {NGINX_INSTALL_CMD}"})
    # Does this request come through nginx, or straight from lhpc-web? Only the caller can tell (nginx sets
    # X-LHPC-Peer): `nginx_master_active` is no answer, nginx may run while the page is opened on the dev server.
    # Without the caller's word it is nginx when the console's port has a listener.
    via_nginx = served_via_nginx if served_via_nginx is not None else scope not in (None, "absent")
    return {
        "local_ip": local_ip(),
        "desired": {
            "bind": cfg.bind, "port": cfg.port, "access_mode": cfg.access_mode,
            "remote_exposed": cfg.remote_exposed, "allowed_cidrs": list(cfg.allowed_cidrs),
            "dns_sans": list(cfg.dns_sans), "ip_sans": list(cfg.ip_sans),
            "scheme": cfg.scheme,
        },
        "effective": effective,                 # last proven; empty => unknown
        # of the console's port: "exposed", "loopback", "absent" or None
        "live_scope": scope,
        # The two summary pills: the security (`posture_for`) and what serves this request (nginx green, lhpc-web
        # yellow).
        "posture": {
            **security,
            "run": "nginx" if via_nginx else "lhpc-web",
            "run_level": "ok" if via_nginx else "warn",
        },
        # After a saved port move this is the old port until Apply; the settings form takes `desired.port`.
        "live_port": port,
        "pending": bool(scope is not None
                        and (scope == "absent" or cfg.remote_exposed != (scope == "exposed"))) if known else None,
        "checks": checks,
        "system_deps": system_deps,
        "pki": pki.pki_status(paths),
        "last_verified": ev.get("checked_at"),
        "warnings": warnings,
    }


def verify(system, paths: Paths, cfg: WebserverConfig, stack_webs=(),
           probe_console: bool = False, bypassable=None, console_serving: bool = False) -> dict:
    """Check the saved config and store the result as the evidence: the settings, nginx and the key material present,
    `nginx -t`, and the listeners from /proc. What a client sees (the certificate, client login, a revocation) needs a
    real handshake and is not checked.

    `stack_webs`: the proxies an Apply would render; with fewer, the result is about a config that is never loaded.
    `bypassable(port)`: can the stack's upstream be reached around its proxy? Without it every off-loopback upstream
    counts, also one that the firewall closes.
    `probe_console`, `console_serving`: see the console check below.
    The recorded applied policy is kept as it is: a verify proves that the config is valid, not that nginx loaded it."""
    checks: dict = {}
    plan = plan_exposure(cfg)
    problems = list(plan["problems"])
    # Each stack proxy is part of the desired config; its problems are the config's problems.
    other_ports: list = []
    for p in stack_webs:
        if not p.swc.enabled:
            continue
        sp = plan_stack_exposure(p.swc, cfg.port, tuple(other_ports))
        problems += [f"{p.swc.stack_id}: {x}" for x in sp["problems"]]
        other_ports.append(p.swc.port)
    checks["config"] = "ok" if not problems else "failed"
    if problems:
        checks["config_problems"] = problems

    res = system.runner.run(["nginx", "-v"], _NGINX_VALIDATE_TIMEOUT_S)
    checks["nginx_present"] = "failed" if getattr(res, "not_found", False) else "ok"

    # PKI is required only by what the DESIRED config actually loads. An all-http config needs none.
    st = pki.pki_status(paths)
    needs_tls = tls_required(cfg, stack_webs)
    checks["tls_required"] = "yes" if needs_tls else "no"
    if needs_tls:
        checks["server_ca"] = "ok" if st["server_ca"].get("present") else "failed"
        checks["server_cert"] = "ok" if st["server_cert"].get("present") else "failed"
        chain_ok, chain_why = pki.server_cert_chain_ok(paths)     # issued by THIS box's server CA?
        checks["server_chain"] = "ok" if chain_ok else "failed"
        if not chain_ok:
            checks["server_chain_reason"] = chain_why
    if client_auth_required(cfg, stack_webs):
        checks["client_ca"] = "ok" if st["client_ca"].get("present") else "failed"
        checks["crl"] = "ok" if st["crl_present"] else "failed"
    # Minted under an unverified clock (fixed provisional window) and not yet normalised. NOT a
    # failure -- the material verifies -- so it is reported, never counted as "failed".
    checks["pki_provisional"] = "yes" if st.get("provisional") else "no"

    # Render + validate a STAGED config (verify NEVER mutates the live config) — the SAME config
    # `apply` would promote, stack proxies included.
    ok, msg, _conf = stage_and_validate(system, paths, cfg, stack_webs)
    checks["nginx_config_valid"] = "ok" if ok else "failed"
    checks["nginx_config_message"] = msg

    # Does the console itself answer? nginx and its config can be fine while every page is a 502.
    # `probe_console` asks systemctl, for an explicit verify only: an apply runs this function too, and a reload-only
    # apply makes no systemctl call.
    # `console_serving`: the caller is the console, answering this request. Inside its unit systemctl would read
    # "failed", as the sandbox denies the user bus. It proves that the process answers, not that lhpc-web.service is
    # active (a hand-run `lhpc web` reads green too).
    if console_serving:
        checks["console_running"] = "ok"
    elif probe_console:
        from .updater_units import WEB_UNIT
        act = system.runner.run(["systemctl", "--user", "is-active", "--quiet", WEB_UNIT], 5.0)
        if getattr(act, "not_found", False):
            checks["console_running"] = "unknown"      # no systemd here: invent no verdict
        else:
            checks["console_running"] = "ok" if act.returncode == 0 else "failed"

    # Each stack proxy, with the scope its upstream really listens on. Off loopback the upstream may be reached around
    # the proxy, whose access mode then protects nothing: a warning, not a failure of this config.
    proxies: list = []
    for p in stack_webs:
        if not p.swc.enabled:
            continue
        try:
            up_port = int(str(p.upstream_address).rsplit(":", 1)[1])
        except (IndexError, ValueError):
            up_port = 0
        scope = listener_scope(system, up_port) if up_port else "absent"
        # The proxy's own listener, checked as the console's below: a reload cannot move a held socket between 127.0.0.1
        # and 0.0.0.0, so the old listener can outlive a reload that reports success.
        own_scope = listener_scope(system, p.swc.port)
        proxies.append({
            "stack_id": p.swc.stack_id, "port": p.swc.port, "mode": p.swc.mode,
            "scheme": p.swc.scheme, "access_mode": p.swc.access_mode,
            "allowed_cidrs": list(p.swc.allowed_cidrs),
            "upstream": p.upstream_address, "upstream_scheme": p.upstream_scheme,
            "upstream_scope": scope,
            "bypassable": (bool(bypassable(up_port)) if bypassable is not None
                           else scope == "exposed"),
            "listener_scope": own_scope,
            # Exactly the wanted scope. "absent" fails too: an enabled proxy without a listener serves nobody.
            "listener_matches": ("ok" if own_scope == ("exposed" if p.swc.remote else "loopback")
                                 else "failed"),
        })
    if proxies:
        checks["stack_proxies"] = "ok"
    _mismatched = [p["stack_id"] for p in proxies if p["listener_matches"] == "failed"]
    checks["stack_listener_matches"] = "failed" if _mismatched else "ok"
    if _mismatched:
        checks["stack_listener_mismatch_stacks"] = _mismatched
    bypassed = [p["stack_id"] for p in proxies if p["bypassable"]]
    if bypassed:
        checks["upstream_bypass"] = "warn"        # not "failed": the managed firewall can close it
        checks["upstream_bypass_stacks"] = bypassed

    # The console's own listener, from /proc like the upstreams above.
    console_scope = listener_scope(system, cfg.port)         # "exposed" | "loopback" | "absent"
    # It must be exactly the wanted one. A reload cannot move a held socket between loopback and 0.0.0.0, yet it can
    # report success. So each mismatch fails: wanted but not exposed, exposed but not wanted, and no listener at all.
    checks["remote_listener_matches"] = (
        "ok" if console_scope == ("exposed" if cfg.remote_exposed else "loopback") else "failed")
    effective = {
        "remote_listener": console_scope == "exposed",       # bound off-loopback == remotely reachable
        "listener_scope": console_scope,
        "note": "listener scope proven from /proc; HTTPS cert / mTLS / revocation require integration proof",
    }
    return store_checks(paths, {
        "checked_at": _now_iso(),
        "checks": checks,
        "effective": effective,
        "stack_proxies": proxies,
    })
