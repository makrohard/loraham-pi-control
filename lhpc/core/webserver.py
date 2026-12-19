"""Production webserver orchestration: Nginx (TLS + mTLS + CIDR, the only TCP listener)
in front of Waitress over a protected Unix socket.

This module owns:
  * nginx config GENERATION from FIXED templates + already-validated typed data only
    (injection-resistant: every dynamic value is a `WebserverConfig` field that passed
    `validators`, or a fixed LHPC-owned runtime path);
  * the access-mode / allowed-CIDR POLICY (three modes; real $remote_addr; strip untrusted
    forwarded headers; loopback vs remote);
  * `nginx -t` VALIDATION before any activation (through the injected System.runner);
  * the exposure-policy gate (remote needs >=1 CIDR; 0.0.0.0/0 needs elevated confirmation).

It does NOT enable or install systemd units (that is `service_webserver.py`'s `systemctl --user enable --now`); its only systemctl use is `restart()` (`systemctl --user restart lhpc-nginx.service`, operator context only) plus `is-active` queries and it does NOT decide, from
desired config, that anything is active — effective/exposed truth lives in state/webserver.json
(the verification evidence, written by `verify()` / `record_applied()` below). Nginx reload/activation proof also lives
in the service layer.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path

from . import commands, pki
from .config import WebserverConfig
from .paths import Paths

# Fixed runtime-owned locations (never user-controlled).
WAITRESS_SOCK = ("state", "run", "lhpc-web.sock")
NGINX_CONF = ("config", "nginx", "lhpc.conf")
NGINX_CONF_STAGED = ("config", "nginx", "lhpc.conf.staged")   # validated here before promotion
NGINX_PID = ("state", "run", "nginx.pid")
NGINX_TEMP = ("state", "run", "nginx")
_ERR_LOG = ("logs", "nginx-error.log")
_ACC_LOG = ("logs", "nginx-access.log")
# Static "not responding" page nginx serves on a 502/503/504 — for the console (e.g. during a
# self-update when
# the Waitress upstream is briefly gone) — no JS, no upstream, so it always renders.
_UPDATING_PAGE = ("config", "nginx", "_lhpc_updating.html")
# The console's proxy body after `proxy_pass`, shared by `location /` and the ungated ca.crt block so
# both send the same Host and evidence headers.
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

# Declared SYSTEM (apt) dependencies of the production webserver. LHPC never installs system
# packages itself — each is surfaced with the exact operator command (matching deps.py's model).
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
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


def plan_exposure(cfg: WebserverConfig) -> dict:
    """Pure policy evaluation of a DESIRED config (no side effects). Returns a dict describing
    whether remote exposure is permitted and what confirmation strength it needs. The caller
    (CLI/GUI) enforces the confirmation; this never mutates or activates anything."""
    problems: list = []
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
    # Remote + (public | no client auth | unencrypted http) each demand the strong phrase — mirror
    # plan_stack_exposure so the console and a per-stack proxy elevate on the same conditions.
    danger = "elevated" if (public or no_auth or cleartext) else "normal"
    return {"remote": True, "problems": problems, "danger": danger,
            "public": public, "cidrs": list(cfg.allowed_cidrs),
            "no_auth": no_auth, "cleartext": cleartext}


def plan_stack_exposure(swc, console_port: int, other_ports=(), owners=None) -> dict:
    """Policy evaluation of ONE stack's desired web-UI proxy. Mirrors `plan_exposure`:
    `problems` refuse the save outright; `danger` selects the confirmation strength. Pure: with
    `owners` (listeners.owner_map, built once by the caller) every stack listener on the port is an
    owner too, named in the refusal with the lowest free port at or above it (B1b C)."""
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
    """Does the SET of allowed CIDRs cover an entire address family?

    Per-entry `/0` checking is not enough: `0.0.0.0/1` + `128.0.0.0/1` is the whole IPv4
    internet, yet neither entry is a default route, so an allow-list of the two read as a
    restricted LAN. `collapse_addresses` merges adjacent ranges, so the union is judged rather
    than the individual entries. Each family is judged on its own — an allow-list that opens all
    of IPv6 is public even if its IPv4 half is narrow.

    Unparseable entries are skipped: CIDRs are validated where they are saved, and treating a
    typo as "the whole internet" here would flag a config that never reaches nginx."""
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
    """The ONE bind address of a port's live listener scopes ("*" = a wildcard), "" for none or several (U3, K2)."""
    addrs = {s["addr"] for s in scopes}
    return addrs.pop() if len(addrs) == 1 else ""


def bind_fields(scopes, live: bool) -> dict:
    """A raw row's `bind` (single_bind, of a live listener only) and `binds`: every address of a port that listens on
    several ("0.0.0.0, 127.0.0.1", "*" named as its wildcard), so the one row with the worst verdict of them names each
    (G2-UIU3-R3); [] for one address or none."""
    wild = "0.0.0.0" if any(s["addr"] == "*" and s.get("family") != "ipv6" for s in scopes) else "::"
    addrs = sorted({wild if s["addr"] == "*" else s["addr"] for s in scopes}) if live else []
    return {"bind": single_bind(scopes) if live else "", "binds": addrs if len({s["addr"] for s in scopes}) > 1 else []}


def raw_link(stack, comp, inst, pages) -> dict:
    """A raw-port row's label and link (U3, K2): "<stack> @rN", linked to the page of the same component on that radio,
    else to that radio's Settings; a row with no attributed instance gets no radio (none is invented, G2-B3)."""
    rid = commands.own_rid(inst)
    page = next((p for p in pages if rid and p.component_id == comp.id and p.page_id.partition("@")[2] == rid), None)
    return {"name": f"{stack.name} @{rid}" if rid else stack.name, "rid": rid, "component": comp.id,
            "cfg": "" if page else stack.id, "anchor": page.anchor if page else f"#stack-settings-{stack.id}"}


def home_rows(rows: list, insts, started: bool = True) -> list:
    """One stack's Home Webserver box rows (U3, PLAN-UI-v5 K2): its page rows (`kind="stack"`), then its
    raw-port rows (`kind="port"`).

    - A page row stays while its instance runs (`insts`: the running instances, None = unknown). An unknown
      running set, and a page without a radio, keep the rule from before (every page of a started stack).
    - A page row of an instance that does not run stays while its own listener is up (G2-PRELAND7B10 §UI-U3): its
      proxy listens (`live`, also a disable-pending one) or its direct upstream is not absent. It is marked
      `stopped`. Only a not-running instance's row with nothing listening goes.
    - A stack that is not `started` runs no instance: only its page rows with a listener up (marked `stopped`) and
      its raw rows whose listener is not absent stay, so a live socket still counts in the security pill
      (SECOND-READ-CODE-UI-U3-DELTA-v1 N1).
    - `rows` holds a raw row for EVERY instance, running or not (G2-PRELAND7B10-R2 §UI-U3); the running state only
      labels them. A running instance's raw row (and a started stack's radio-less one) stays; any other stays while
      its listener is not absent, marked `stopped` where the running set is known. Rows go only as EQUAL verified
      listeners (G2-UIU3-R3): same component, bind address, port, scope and verdict; the one kept is a running
      instance's, else a stopped one's, else the radio-less fallback's. A fallback row only adds: an unverified one,
      or one with another verdict, never stands for a verified row.
    - A not-proxied page row and a raw row that are the SAME effective listener — component + radio + the live
      socket's bind address + port (G2-N2; the Zero's meshcom@r1 :18083 was listed twice) — show as one line.
      Only a live, verified, single-address listener merges: a raw row's `bind` is "" otherwise (absent,
      unverified, or two bind addresses on the port). Both rows read the same port from the same listener
      snapshot, so the raw row's bind address is the page's too.
    - Every raw row stays in the list, so the security pill still counts it: a merged one is marked `merged`, its
      page row names it by `raw_key`, and the adapter attaches it. Only a not-running instance's raw row with its
      listener confirmed absent goes (an absent listener counts for nothing in the pill, security_pill), and the
      EQUAL duplicate of a kept verified row (the same verdict, counted once)."""
    running = set() if not started else None if insts is None else {i.rid for i in insts} | {""}
    pages = []
    for r in (r for r in rows if r["kind"] == "stack"):
        if running is None or r["rid"] in running:
            pages.append(r)
        elif r["live"] or r["direct_scope"] not in ("absent", None, ""):
            pages.append({**r, "stopped": True})
    others = {(r["component"], r["port"], r["rid"]) for r in rows if r["kind"] == "port" and r.get("foreign")}
    for p in pages:                                    # another program listens where a not-proxied page would
        p["foreign"] = not p["posture"] and (p["component"], p["direct_port"], p["rid"]) in others
    kept = {""} if running is None else running        # raw rows kept whatever their listener
    ports = [r if r["rid"] in kept or running is None else {**r, "stopped": True}
             for r in rows if r["kind"] == "port" and (r["rid"] in kept or r["live_scope"] != "absent")]
    # EQUAL verified listeners are one row: a running instance's, else a stopped one's, else the radio-less fallback's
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
    """SECURITY posture for the FIRST webserver/proxy summary pill — the same meaning for the controller
    console and every per-stack proxy. The RUNNING (second) pill is context-specific and computed by the
    caller (see monitor_view / stack_web_view).

    `public` means "all source addresses allowed" (0.0.0.0/0), NOT merely a non-loopback bind (that is
    `exposed`). `has_cidrs` is whether ANY allowed source CIDR is set. Tri-state `sec_level` →
    pill-bad / pill-warn / pill-ok:
      - "bad"  (red)    — reachable off loopback with NO auth (unauthenticated remote access);
      - "warn" (yellow) — authenticated but bound to ALL source addresses (public 0.0.0.0/0), OR
                          off loopback with NO allowed CIDRs at all (an unappliable desired state);
      - "ok"   (green)  — loopback (any auth), or LAN-restricted with auth.

    `iface` labels the exposure: Local (loopback), LAN (off-loopback, restricted CIDRs), All interfaces
    (off-loopback, public 0.0.0.0/0), or unset (off-loopback with no CIDRs — not appliable)."""
    auth = _AUTH_LABEL.get(access_mode, access_mode)
    exposed = not local
    # FAIL CLOSED on an unrecognized access mode: only the two explicit auth modes count as authenticated,
    # so a typo / future / hand-edited value never renders a green "authenticated" pill.
    authed = access_mode in ("local-open-remote-auth", "auth-everywhere")
    if local:
        iface = "Local"
    elif public:
        iface = "All interfaces"
    elif has_cidrs:
        iface = "LAN"
    else:
        iface = "unset"           # off loopback, no CIDRs — plan_exposure refuses it; never reaches nginx
    # A VERIFIED firewall that provably restricts this listener softens the unauthenticated case
    # from red to yellow — reachable, but only from the allowed sources. It softens ONLY this
    # dimension: `scheme_level` below still reds remote cleartext http, and `max()` keeps it.
    contained = firewall_contained is True and exposed and not authed and not public and has_cidrs
    if exposed and not authed:
        sec_level = "warn" if contained else "bad"
    elif exposed and authed and (public or not has_cidrs):
        # public 0.0.0.0/0, or a remote intent with no CIDRs at all — the pill must AGREE with the
        # "no allowed source CIDR" warning shown right below it, not read green.
        sec_level = "warn"
    else:
        sec_level = "ok"
    # The summary is rendered as ONE PILL PER ITEM (auth · iface · URL · running), each coloured on its
    # OWN dimension so a green item never masks a red neighbour:
    #   auth_level   — authenticated -> green; unauthenticated & reachable off loopback -> red
    #                  (unauth remote); unauthenticated but loopback-only -> green (safe, local).
    #   iface_level  — Local/LAN (loopback or restricted CIDRs) -> green; All interfaces (0.0.0.0/0)
    #                  or unset (off loopback, no CIDRs — not appliable) -> yellow.
    #   scheme_level — https -> green; http on loopback -> yellow; http off loopback (remote
    #                  cleartext) -> red.
    # The no-auth verdict lives in TWO places — here and `sec_level` above — and `max()` below
    # takes the worst, so softening only one of them would be silently undone.
    auth_level = "ok" if (authed or local) else ("warn" if contained else "bad")
    iface_level = "warn" if iface in ("All interfaces", "unset") else "ok"
    scheme_level = "ok" if scheme == "https" else ("warn" if local else "bad")
    # `sec_level` stays the WORST across the dimensions (kept for non-pill consumers/back-compat).
    _rank = {"ok": 0, "warn": 1, "bad": 2}
    sec_level = max(sec_level, auth_level, iface_level, scheme_level, key=_rank.__getitem__)
    # WHY this row is yellow, resolved HERE and carried — so the summary can aggregate without
    # re-reading firewall state. Only "unauthenticated but verified source-restricted" earns the
    # `lan-exposed` wording; every other yellow (local cleartext http, authenticated-but-public,
    # an unappliable no-CIDR intent) is a different fact and must read as a generic review.
    warn_reason = "restricted_noauth" if (contained and sec_level == "warn") else (
        "review" if sec_level == "warn" else "")
    return {"iface": iface, "auth": auth, "sec_level": sec_level, "scheme": scheme,
            "auth_level": auth_level, "iface_level": iface_level, "scheme_level": scheme_level,
            "warn_reason": warn_reason}


def posture_for(desired: dict, applied: dict | None, live_scope: str,
                firewall_contained: bool | None = None) -> dict:
    """`posture()` for a listener, resolved against what is ACTUALLY live.

    SAVING IS NOT APPLYING. Every field the summary pill colours — bind, scheme, access mode,
    allowed CIDRs — is written by a Save and only takes effect at Apply, while the old nginx keeps
    serving the OLD policy on the OLD socket. Colouring a live listener with the saved policy
    therefore turns "I intend to lock this down" into "it is locked down": narrowing the bind,
    adding client auth, switching to https or tightening the CIDR list each read safer immediately,
    before a single byte reached nginx. So:

      * nothing live (`absent`) — the pill describes DESIRED config. There is no listener to
        misrepresent, and intent is all there is to show;
      * live LOOPBACK — local, whatever any policy says: the socket cannot be reached off-box.
        Auth/scheme still come from the applied policy, which describes that same live listener;
      * live EXPOSED — the APPLIED policy, never the saved one;
      * live EXPOSED with NO recorded applied policy (never applied, or the record is old or
        malformed) — nothing is known about what protects it, so fail closed: unauthenticated,
        no source restriction, never green. One Apply records it and the pill recovers.

    `desired`/`applied` are the plain field dicts described in `applied_snapshot_of`. An
    independently live-verified firewall containment may still soften the applied verdict — that
    is evidence about the running socket, not about saved intent."""
    if live_scope == "loopback":
        pol = applied or {}
        return posture(local=True, public=False,
                       access_mode=pol.get("access_mode", desired["access_mode"]),
                       has_cidrs=bool(pol.get("allowed_cidrs", ())) if pol else desired["has_cidrs"],
                       scheme=pol.get("scheme", desired["scheme"]))
    if live_scope != "exposed":
        return posture(local=desired["local"], public=desired["public"],
                       access_mode=desired["access_mode"], has_cidrs=desired["has_cidrs"],
                       scheme=desired["scheme"], firewall_contained=firewall_contained)
    if not applied:
        # `access_mode="unknown"` is not one of the two authenticated modes, and `has_cidrs=False`
        # renders the iface as "unset" — the honest "we cannot say" state, which is red.
        # `firewall_contained` is withheld here ON PURPOSE, not by oversight: containment softens
        # "unauthenticated but source-restricted", and with no applied policy we do not know
        # whether this listener is authenticated at all. (posture() would drop it anyway on
        # has_cidrs=False — do not rely on that coincidence.)
        return posture(local=False, public=False, access_mode="unknown", has_cidrs=False,
                       scheme=desired["scheme"])
    return posture(local=False, public=bool(applied.get("public")),
                   access_mode=applied.get("access_mode", "unknown"),
                   has_cidrs=bool(applied.get("allowed_cidrs")),
                   scheme=applied.get("scheme", desired["scheme"]),
                   firewall_contained=firewall_contained)


def applied_snapshot_of(cfg: WebserverConfig, stack_webs=()) -> dict:
    """The policy that was just ACTIVATED in nginx — the console's and every enabled proxy's.

    Recorded ONLY by the Apply path, and only after the config was promoted, the reload/restart
    succeeded AND the listener-match gate passed. `verify()` never writes it: validating the
    desired config proves it COULD be loaded, not that it IS. The saved config and this record
    differ exactly in the saved-but-not-applied window that `posture_for` exists to render
    honestly."""
    return {
        "console": {"bind": cfg.bind, "port": int(cfg.port), "scheme": cfg.scheme,
                    "access_mode": cfg.access_mode,
                    "allowed_cidrs": list(cfg.allowed_cidrs),
                    "public": cidr_set_is_public(cfg.allowed_cidrs)},
        "proxies": [{"stack_id": p.swc.stack_id, "mode": p.swc.mode,
                     # Bind semantics, as the renderer emits them: a proxy listens 0.0.0.0 when
                     # remote and 127.0.0.1 when local (see `_stack_blocks`).
                     "bind": "0.0.0.0" if p.swc.remote else "127.0.0.1",
                     "remote": bool(p.swc.remote), "port": int(p.swc.port),
                     "scheme": p.swc.scheme, "access_mode": p.swc.access_mode,
                     "allowed_cidrs": list(p.swc.allowed_cidrs),
                     "public": p.swc.mode == "public"}
                    for p in stack_webs if p.swc.enabled],
        "at": _now_iso(),
    }


def read_applied(paths: Paths) -> dict:
    """The last ACTIVATED policy from the existing evidence file, or `{}`.

    `{}` means UNKNOWN — missing, written by an older version, or structurally wrong — and an
    unknown policy behind a live exposed listener must never read green (`posture_for`). No new
    state file: this rides in the evidence `verify()` already writes."""
    snap = read_evidence(paths).get("applied_snapshot")
    if not isinstance(snap, dict):
        return {}
    if not isinstance(snap.get("console"), dict) or not isinstance(snap.get("proxies"), list):
        return {}
    return snap


def applied_proxy(applied: dict, stack_id: str) -> dict:
    """One stack's entry from an applied snapshot, or `{}` (unknown => conservative)."""
    for p in (applied or {}).get("proxies") or []:
        if isinstance(p, dict) and p.get("stack_id") == stack_id:
            return p
    return {}


def record_applied(paths: Paths, cfg: WebserverConfig, stack_webs=()) -> dict:
    """Advance `applied_snapshot` in the evidence file. ONLY the Apply/start path calls this, and
    only once activation is proven. A failed validate/reload/restart, and every standalone
    `verify`, leave the previous snapshot byte-for-byte alone."""
    from . import proxy_rerender, runtime_fs
    proxy_rerender.clear(paths)                # CO-14: this release's render is what nginx loaded
    runtime_fs.unlink(paths, paths.under(*proxy_rerender.REPLACED))
    ev = read_evidence(paths)
    if not ev:
        return {}                              # no evidence to amend; nothing was proven either
    snap = applied_snapshot_of(cfg, stack_webs)
    write_evidence(paths, {**{k: v for k, v in ev.items() if k != "schema"},
                           "applied_snapshot": snap})
    return snap


def exposure_warnings(*, remote: bool, access_mode: str, allowed_cidrs, bind: str, port: int,
                      live_scope) -> list:
    """Standing remote-exposure / auth / live-listener warnings for a webserver listener — the SAME set
    (wording and values) for the controller console AND every per-stack proxy, so all three Monitor
    panels read identically. `remote` = DESIRED remote exposure; `live_scope` = the /proc-observed
    listener scope ("exposed" | "loopback" | "absent" | None). Callers may append their own extra lines
    (e.g. the console's nginx system-dependency line, a proxy's upstream-bypass line)."""
    w = []
    if remote and access_mode == "no-auth":
        w.append({"level": "danger", "text": "Remote access is enabled without client authentication."})
    if remote and not allowed_cidrs:
        w.append({"level": "warn", "text": "Remote exposure desired but no allowed source CIDR is set."})
    if remote:
        if live_scope == "exposed":
            w.append({"level": "ok", "text": f"Remote listener active on {bind}:{port}."})
        elif live_scope == "loopback":
            w.append({"level": "warn", "text": "Remote exposure is enabled but the listener is still "
                                               "loopback-only — run Apply to rebind nginx to 0.0.0.0."})
        else:            # "absent" — and `live_scope is None` (nothing proven) honestly lands here too
            w.append({"level": "warn", "text": "Remote exposure is enabled but no listener is confirmed — run "
                                               "`lhpc webserver start-service`, or apply/repair the webserver."})
    elif live_scope == "exposed":
        # Desired disabled, but the LIVE listener is still off-loopback — the common saved-but-not-applied
        # state. Reporting "disabled — loopback only" here would lie about what is actually reachable.
        w.append({"level": "warn", "text": f"Remote exposure is disabled, but the listener on port {port} "
                                           "is still exposed — run Apply to close it."})
    else:
        w.append({"level": "info", "text": "Remote exposure is disabled — listening on loopback only."})
    return w


# --------------------------------------------------------------------------- nginx config generation

def _abs(paths: Paths, parts) -> str:
    return str(paths.under(*parts))


@dataclass(frozen=True)
class StackWebProxy:
    """One proxied web PAGE's reverse proxy: the operator's LISTENER policy (`swc`, whose
    `stack_id` is the page id — a stack's first page keeps the stack id) plus the UPSTREAM, which
    is read from the manifest endpoint and is NEVER operator-settable.

    Keeping `swc.scheme` (listener) and `upstream_scheme` apart is deliberate: MeshCom's upstream is
    plain http on loopback, and that must not talk anyone into dropping TLS on the public listener."""

    swc: object                    # config.StackWebConfig
    upstream_address: str            # "127.0.0.1:18083"
    upstream_scheme: str             # "http" | "https"
    deny_paths: tuple = ()           # request paths this proxy refuses (rendered as 404 regex locations)
    deny_notice: bool = False        # refuse with a 200 + the backend's error shape (see below)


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


def _ssl_suffix(scheme: str) -> str:
    return " ssl" if scheme == "https" else ""


def _listen(cfg: WebserverConfig) -> str:
    # Bind is a validated host literal; port a validated int. FAIL-SAFE: unless remote
    # exposure is explicitly enabled we ALWAYS listen on loopback, regardless of a stale
    # `bind` value — so a leftover 0.0.0.0 can never open a remote listener by itself.
    bind = cfg.bind if cfg.remote_exposed else "127.0.0.1"
    return f"listen {bind}:{cfg.port}{_ssl_suffix(cfg.scheme)};"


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
    """The nginx location regex that refuses `path` however a backend might spell it.

    An exact `location = P` was bypassable in two ways (reproduced against the
    pinned openHop dashboard): CherryPy folds every punctuation character of a path segment to
    `_` before the attribute lookup (`/api/set-mode` reaches `set_mode`), and it binds extra
    path segments to positional handler arguments (`/api/config_export/true` exports secrets).
    So each non-alphanumeric character of the declared path matches ANY punctuation, and an
    optional sub-path (or trailing slash) is refused with it. A regex location beats the plain
    `location /` prefix, so nothing else is affected."""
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
        # Never 403: single-page dashboards (openHop's) treat a 403 on ANY call as a lost
        # login and log the operator out the moment they touch a denied feature (on a box: the
        # first call after login was a denied /api/update/check). Default 404: the route is
        # simply absent and the app reports one failed feature. `deny_notice` pages answer 200
        # with the backend's own error shape, so the dashboard keeps the login; how a page shows
        # the error is the page's own (openHop's settings pages show a generic message).
        answer = (f"default_type application/json; return 200 '{DENY_NOTICE_BODY}';"
                  if getattr(s, "deny_notice", False) else "return 404;")
        out.append(f"        location ~ {deny_location_regex(base)} {{ {answer} }}")
    return "\n".join(out)


# The HSTS line every TLS listener sends: the console and each stack UI proxy.
_HSTS = '        add_header Strict-Transport-Security "max-age=31536000" always;\n'
_HSTS_CLEAR = '        add_header Strict-Transport-Security "max-age=0" always;\n'


def _hsts(cfg: WebserverConfig, stack_webs) -> str:
    """HSTS binds the whole host, every port. With the console and every enabled stack UI on TLS,
    the policy; with any plain-http listener on the host, `max-age=0`, which a browser obeys on its
    next https visit by dropping a cached policy (RFC 6797 6.1.1), so none stays refused."""
    mixed = cfg.scheme == "http" or any(s.swc.enabled and s.swc.scheme == "http" for s in stack_webs)
    return _HSTS_CLEAR if mixed else _HSTS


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
                   f"        ssl_protocols TLSv1.2 TLSv1.3;\n")
            if swc.access_mode != "no-auth":
                # The SAME client CA as the console: one client certificate authenticates everywhere.
                tls += (f"        ssl_client_certificate {client_ca};\n"
                        f"        ssl_crl {crl};\n")
            tls += f"        {_verify_client(swc)}\n" + _hsts(cfg, stack_webs)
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
            if ($lhpc_need_auth_{tok}) {{ return 403; }}

            proxy_pass {s.upstream_scheme}://lhpc_ui_{tok};
{proxy_ssl}            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header Upgrade $http_upgrade;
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
    stack_webs = tuple(stack_webs)                  # read twice: the HSTS rule and the blocks
    sock = _abs(paths, WAITRESS_SOCK)
    server_crt = _abs(paths, ("config", "tls", "server", "server.crt"))
    server_key = _abs(paths, ("config", "tls", "server", "server.key"))
    client_ca = _abs(paths, ("config", "tls", "client-ca", "ca.crt"))
    crl = _abs(paths, ("config", "tls", "client-ca", "crl.pem"))
    # No TLS => no client-cert material and no HSTS (which is meaningless over http and would
    # poison the host for a future https listener).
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
                     f"        ssl_session_timeout 10m;\n")
        mtls = "" if cfg.access_mode == "no-auth" else (
            f"    ssl_client_certificate {client_ca};\n"
            f"    ssl_crl {crl};\n")
        verify = f"        {_verify_client(cfg)}\n"
        hsts = _hsts(cfg, stack_webs)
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
    # `combined` with the certificate's subject as the user.
    log_format lhpc '$remote_addr - $ssl_client_s_dn [$time_local] "$request" $status '
                    '$body_bytes_sent "$http_referer" "$http_user_agent"';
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
    """Render the nginx config to a STAGED path and `nginx -t` it. NEVER touches the live
    config. Returns (ok, message, staged_path). On success the caller may `promote_config()`;
    on failure the previous live config is left byte-for-byte intact.

    `stack_webs` defaults to empty so every existing caller keeps rendering the console-only config."""
    from . import runtime_fs
    # Rootless nginx creates each `*_temp_path` with a SINGLE-level mkdir and writes its pid/logs
    # under the runtime root — so their parents must already exist or `nginx -t` dies with
    # `[emerg] mkdir() ".../state/run/nginx/body" failed`. Nothing else creates state/run/nginx, so
    # ensure it (and the pid/log parents) here, before every validation. Persistent on disk → the
    # systemd unit needs no runtime-dir setup of its own.
    runtime_fs.mkdir(paths, "state", "run", "nginx")
    runtime_fs.mkdir(paths, "logs")
    # The branded 502/503/504 fallback page nginx serves from disk (no upstream, no JS).
    runtime_fs.atomic_write(paths, paths.under(*_UPDATING_PAGE), _UPDATING_PAGE_HTML, mode=0o644)
    staged = paths.under(*NGINX_CONF_STAGED)
    runtime_fs.atomic_write(paths, staged, render_nginx_config(paths, cfg, stack_webs), mode=0o644)
    ok, msg = validate_config(system, str(staged))
    return ok, msg, staged


# Standalone (no Jinja, no script) page nginx returns when the console upstream is briefly gone —
# e.g. while a self-update stops+restarts lhpc-web. The user clicks the link when it is back.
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


def promote_config(paths: Paths) -> Path:
    """Atomically promote the validated staged config to the live path (same-dir rename over
    the previous file). Only ever called AFTER a successful `nginx -t` on the staged file."""
    from . import proxy_rerender, runtime_fs
    proxy_rerender.note_replaced(paths)
    runtime_fs.rename_leaf(paths, paths.under(*NGINX_CONF_STAGED), paths.under(*NGINX_CONF),
                           replace=True)
    return paths.under(*NGINX_CONF)


# --------------------------------------------------------------------------- reload (correction #1)

def _read_pid(paths: Paths):
    from . import runtime_fs
    try:
        raw = runtime_fs.read_text_regular(paths, paths.under(*NGINX_PID)).strip()
    except (FileNotFoundError, OSError):
        return None
    return int(raw) if raw.isdigit() else None


def nginx_master_active(paths: Paths) -> bool:
    """True iff an LHPC-owned nginx master appears to be running (pidfile present + a live
    process for that PID). NOTE: this is a pragmatic pidfile+liveness check; a full PID-reuse
    identity check (procident) is a hardening follow-up."""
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
        # systemctl CAN fail without a word (notably when our own budget expires). Say which of
        # the two it was and what the unit ended up as — a bare "restart failed" sent the operator
        # to the nginx log for a problem that was never nginx's.
        why = (f"our restart budget of {NGINX_START_TIMEOUT_S:.0f}s expired"
               if getattr(r, "timed_out", False)
               else f"systemctl exited {r.returncode} without a message")
        act = system.runner.run(["systemctl", "--user", "is-active", "lhpc-nginx.service"], 5.0)
        state = (getattr(act, "stdout", "") or "").strip() or "unknown"
        msg = (f"{why} — the unit is now {state}"
               + ("; re-run `lhpc webserver apply` to prove the new listener"
                  if state == "active" else ""))
    # This bus EPERM means the CALLER cannot reach the operator's
    # user manager — either it runs as root/sudo, or inside the managed web unit (whose sandbox
    # deliberately blocks %t/bus). The generic advice pointed at the nginx log; name the remedy.
    if "user scope bus" in msg or "Operation not permitted" in msg:
        msg += (" — `systemctl --user` needs the operator's own session: re-run `lhpc webserver "
                "apply` from an operator shell (not sudo/root, not the web console)")
    return "failed", msg


# --------------------------------------------------------------------------- effective evidence (M9)

EVIDENCE = ("state", "webserver.json")
EVIDENCE_SCHEMA = 1


def _now_iso() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat()


def read_evidence(paths: Paths) -> dict:
    """Fail-safe read of the last-proven EFFECTIVE evidence — the ONLY source Monitor/GET
    renders. Absent/unsafe/malformed/wrong-schema -> {} (shown as 'unknown / not proven').
    Never raises, never probes."""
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
    """URLs a stack's proxied web UI ANSWERS on, most useful first — DISPLAY only.

    A `local` proxy really is loopback-only, so we never hand a remote browser a LAN URL it cannot
    reach, nor a loopback URL pretending to be reachable. `local_ip()` fail-softs to ''.

    `port` overrides the desired one with the port a listener was actually found on: after a saved
    but unapplied port move the running nginx still holds the OLD socket, and offering the new
    number here would hand out URLs that connect to nothing. Defaults to the desired port, which
    is the honest answer when nothing is live."""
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
                 applied_console: dict | None = None, live_port: int | None = None) -> dict:
    """READ-ONLY status for Monitor/GET. Merges DESIRED config (intent) with EFFECTIVE evidence +
    read-only PKI state. It never infers active/exposed from desired config, and makes NO
    network/subprocess probe — but the console's listener SCOPE is local /proc evidence, allowed here.

    `live_listener_scope` ("exposed" | "loopback" | "absent") is the freshly-read console-port scope;
    when the caller supplies it (the GUI path does) it is authoritative, so the panel is correct
    without a re-verify. When None, fall back to the scope persisted by the last `verify()`. It is a
    SCOPE STRING, not a bool, on purpose: a bool collapses `loopback` and `absent`, which would make
    "listener is still loopback-only" a lie when nginx is not running at all.

    `applied_console` is the console half of the last ACTIVATED policy (see `applied_snapshot_of`)
    and `live_port` the port the caller actually found a listener on — after a saved port move
    that is the OLD port, and the still-live old listener is what has to be represented."""
    ev = read_evidence(paths)
    effective = ev.get("effective", {}) if isinstance(ev.get("effective"), dict) else {}
    scope = live_listener_scope if live_listener_scope is not None else effective.get("listener_scope")
    proven = (scope == "exposed") if scope is not None else bool(effective.get("remote_listener"))
    if live_listener_scope is not None:
        effective = {**effective, "remote_listener": proven, "listener_scope": scope}
    applied_console = applied_console or {}
    port = int(live_port) if live_port else int(cfg.port)
    # Name the socket that EXISTS. With a live listener behind an applied policy, its bind/port are
    # the applied ones — after a saved port or bind change the desired pair describes a listener
    # nobody can reach yet, and reporting it as "remote listener active" would be a lie.
    bind = cfg.bind
    if scope in ("exposed", "loopback") and applied_console.get("bind"):
        bind = applied_console["bind"]
    # Shared remote-exposure/auth/listener warnings (identical wording+values on the console AND every
    # per-stack proxy — see exposure_warnings). The console appends its own extra lines below.
    warnings = exposure_warnings(remote=cfg.remote_exposed, access_mode=cfg.access_mode,
                                 allowed_cidrs=cfg.allowed_cidrs, bind=bind, port=port,
                                 live_scope=scope)
    # Declared system (apt) dependencies with their LAST-PROVEN present/absent status (from cached
    # verify evidence — nginx presence is not re-checked here; only the listener scope, if the caller
    # passed one, is live /proc evidence).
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
    # Controller running pill: is THIS console session served THROUGH nginx (proxied), or directly by
    # lhpc-web? It is request-scoped (nginx sets X-LHPC-Peer; the bare :8770 dev server does not), so the
    # GUI caller supplies it. `nginx_master_active` (global) is the WRONG signal — nginx can be up on :8443
    # while you view the raw dev server. When unsupplied (non-request callers), fall back to the console
    # port being live (nginx owns it; lhpc-web has no TCP console listener).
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
        # Live console-port scope for the compact summary pill (exposed/loopback/absent/None), and a
        # derived drift flag (live listener disagrees with desired remote intent).
        "live_scope": scope,
        # Security + running posture for the two summary pills. Security via posture(); the RUNNING pill
        # for the CONTROLLER is: green "nginx" when this session is proxied through nginx, yellow
        # "lhpc-web" when served directly (the raw dev server / no proxy). No grey — lhpc-web is always up
        # while this page renders.
        "posture": {
            **posture_for({"local": _is_loopback_bind(cfg.bind),
                           "public": cidr_set_is_public(cfg.allowed_cidrs),
                           "access_mode": cfg.access_mode,
                           "has_cidrs": bool(cfg.allowed_cidrs), "scheme": cfg.scheme},
                          applied_console, scope, firewall_contained=firewall_contained),
            "run": "nginx" if via_nginx else "lhpc-web",
            "run_level": "ok" if via_nginx else "warn",
        },
        # The port a listener was actually found on — the OLD one while a saved port move is
        # unapplied. `desired.port` stays untouched for the settings form.
        "live_port": port,
        "pending": bool(scope is not None
                        and (scope == "absent" or cfg.remote_exposed != (scope == "exposed"))),
        "checks": checks,
        "system_deps": system_deps,
        "pki": pki.pki_status(paths),
        "last_verified": ev.get("checked_at"),
        "warnings": warnings,
    }


def verify(system, paths: Paths, cfg: WebserverConfig, stack_webs=(),
           probe_console: bool = False, bypassable=None, console_serving: bool = False) -> dict:
    """Assemble the effective-state proof checklist and PERSIST it as evidence. Static + config
    checks are proven here (deps present, CA/cert present, nginx -t valid). The console's LISTENER
    SCOPE is proven from /proc/net/tcp (local evidence, not a network/subprocess probe); the
    HTTPS-cert / mTLS-behaviour / revocation-enforcement checks still need a real client handshake and
    stay 'unproven' unless run under opt-in integration. This never reports remote exposure as active
    unless the listener is actually bound off-loopback.

    `stack_webs` MUST be the same proxy set `apply` would promote. Validating a console-only config
    and then reporting "verified" would be a lie about a config that is never loaded.

    `applied_snapshot` is CARRIED FORWARD verbatim, never recomputed here: verifying proves the
    desired config is valid and says nothing about whether it was activated. Only the Apply path
    advances it (`record_applied`), so a Save + Verify cycle can never make the still-running old
    policy look like the new one.

    `bypassable` (optional) decides whether a stack's off-loopback upstream really is reachable
    around the proxy; without it any off-loopback upstream counts, which over-warns for an
    endpoint the verified firewall provably drops."""
    checks: dict = {}
    prior = read_evidence(paths)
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
    ok, msg, _staged = stage_and_validate(system, paths, cfg, stack_webs)
    checks["nginx_config_valid"] = "ok" if ok else "failed"
    checks["nginx_config_message"] = msg

    # Is the console actually SERVING? Everything above validates configuration and
    # material; none of it notices that the thing nginx proxies to is dead. `verify`
    # reported "webserver verified" with the console unit failed and every page
    # answering 502 — a live-probing command must not give a green for that.
    # `probe_console` only on the EXPLICIT verify: `apply` shares this function to
    # validate the config it is about to promote, and must not gain a subprocess call
    # (its tests pin that a reload-only apply touches systemctl not at all).
    # `console_serving`: the caller IS the console, answering this request. That proves the console
    # process answers, not that lhpc-web.service is active (a hand-run `lhpc web` reads green too).
    # Inside the unit `systemctl --user` cannot answer at all: its sandbox denies the user bus
    # (InaccessiblePaths=%t/bus %t/systemd/private), so probing there always read "failed".
    if console_serving:
        checks["console_running"] = "ok"
    elif probe_console:
        from .updater_units import WEB_UNIT
        act = system.runner.run(["systemctl", "--user", "is-active", "--quiet", WEB_UNIT], 5.0)
        if getattr(act, "not_found", False):
            checks["console_running"] = "unknown"      # no systemd here: invent no verdict
        else:
            checks["console_running"] = "ok" if act.returncode == 0 else "failed"

    # Per-stack proxy evidence, including the upstream's REAL bind scope. An upstream listening off
    # loopback is reachable around this proxy, so its access mode protects nothing — a standing
    # warning, never a config "failure" (nothing here can fix it).
    proxies: list = []
    for p in stack_webs:
        if not p.swc.enabled:
            continue
        try:
            up_port = int(str(p.upstream_address).rsplit(":", 1)[1])
        except (IndexError, ValueError):
            up_port = 0
        scope = listener_scope(system, up_port) if up_port else "absent"
        # The proxy's OWN listener, same F3 rule as the console below: a bind change (local <->
        # lan/public flips the rendered listen between 127.0.0.1 and 0.0.0.0) applied via
        # `nginx -s reload` cannot rebind the held socket, so the old listener can survive a
        # successful-looking reload. Desired exposure is exactly `swc.remote` (what the render
        # binds); absent counts as not-exposed, mirroring the console check.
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
            # EXACT scope required: local ⇒ "loopback", lan/public ⇒ "exposed". ABSENT always FAILS —
            # an enabled proxy with no listener is a dead front-end, not a successful local bind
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

    # The console's listener scope IS provable here — from /proc/net/tcp (local evidence, NOT a
    # network/subprocess probe), the same source already used for the stack-proxy upstreams above.
    # HTTPS-cert presentation / mTLS behaviour / revocation enforcement still need a real client
    # handshake, so they are not recorded (the note says so).
    console_scope = listener_scope(system, cfg.port)         # "exposed" | "loopback" | "absent"
    # F3: the DESIRED remote-exposure MUST match the EFFECTIVE listener EXACTLY. A bind change
    # applied via `nginx -s reload` cannot rebind a socket the old worker still holds, so the master
    # can keep the old (loopback) listener while reload returns success — this makes that never
    # verify as OK. ALL THREE mismatches fail: exposed-desired but not exposed (silent exposure
    # failure, the F3 incident), loopback-desired but exposed (residual exposure), and ABSENT in
    # either direction — no listener at all is a dead front-end (a failed restart), never a
    # "successful local bind".
    checks["remote_listener_matches"] = (
        "ok" if console_scope == ("exposed" if cfg.remote_exposed else "loopback") else "failed")
    effective = {
        "remote_listener": console_scope == "exposed",       # bound off-loopback == remotely reachable
        "listener_scope": console_scope,
        "note": "listener scope proven from /proc; HTTPS cert / mTLS / revocation require integration proof",
    }
    evidence = {
        "checked_at": _now_iso(),
        "checks": checks,
        "effective": effective,
        "stack_proxies": proxies,
    }
    if prior.get("applied_snapshot") is not None:
        evidence["applied_snapshot"] = prior["applied_snapshot"]
    write_evidence(paths, evidence)
    return evidence
