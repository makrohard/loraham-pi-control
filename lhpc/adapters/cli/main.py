"""CLI adapter (`lhpc`).

Layered help:
    lhpc --help                 short top-level help
    lhpc help <topic>           detailed help on demand
    lhpc <command> --help       per-command help

Every command renders an ActionResult: a compact result line plus actionable
"Next:" commands. Routine commands (status/list/explain/doctor) are bounded and
read-only. Mutating commands (install/build/start/stop/test/…) print a plan and
apply only after confirmation (or --yes).
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import shlex
import signal
import sys
import threading

from lhpc.core import abortflag, commands, known_bands, manual_pin, source_registry
from lhpc.core.services import ActionResult, ControllerService
from lhpc.version import __version__

# Captured at import from the service facade (single source of truth). Held as a module constant so
# parser help / the disable branch don't read `ControllerService.HMAC_DISABLE_CONFIRM` at call time —
# tests monkeypatch the module-level `ControllerService` name with a bare factory lambda.
_HMAC_DISABLE_CONFIRM = ControllerService.HMAC_DISABLE_CONFIRM
_IF_INET6 = "/proc/net/if_inet6"

_TOPICS = {
    "safety": (
        "TX safety: the controller never auto-enables TX. A freshly installed or\n"
        "configured stack is RX-only until you explicitly enable TX. Host-side\n"
        "tests are TX-safe by default; TX-capable tests require --tx and an\n"
        "explicit confirmation (or --yes for unattended use)."
    ),
    "resources": (
        "Resource safety: each LoRa band (and the shared SPI bus) has one owner\n"
        "at a time — a stack, or the daemon its client stacks share.\n"
        "Conflicting starts are rejected with the current owner and the\n"
        "stop/status commands to resolve it."
    ),
    "profiles": (
        "Source versions: the 'Known working' install/update selector\n"
        "(--source pinned) is this LHPC's manifest pin for each source;\n"
        "'Development' (--source dev) follows the configured branch and\n"
        "'Latest stable' (--source stable) the newest release or version tag;\n"
        "'Manual' (--source manual) installs your own pins (lhpc pin)."
    ),
}


def _add_clock_override(parser) -> None:
    """The one-shot acceptance of an unverified clock, on every PKI-mutating subcommand.

    Deliberately its own flag rather than a meaning folded into `--confirm-recreate` or
    `--confirm-label`: those confirm that the operator wants something DESTROYED, which is a
    different statement from "I know this box's clock is not verified and I accept certificates
    dated from it". Nothing persists it — it is a parameter on one call.
    """
    parser.add_argument("--accept-unverified-clock", action="store_true",
                        help="Proceed even though this box's clock is not verified (certificates "
                             "and CRLs will be dated from it)")


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except (EOFError, OSError):
        # Non-interactive / closed stdin -> treat as "no" (safe default).
        return False


def _unit_plumbing_refusal(flag: str, unit: str, use: str):
    """Hidden unit plumbing runs from its systemd unit. It is refused when the systemd invocation
    marker (`INVOCATION_ID`) is absent, e.g. a hand-run in a shell. The marker is an indicator, not an
    authentication boundary. Returns the exit code 2 when refused, else None."""
    if os.environ.get("INVOCATION_ID"):
        return None
    print(f"ERR   {flag} is for {unit} (INVOCATION_ID not set). Use {use} instead.")
    return 2



def _web_job_gate(svc, web: str, expected: str, op: str, target: str, aid: str) -> int | None:
    """The three gates a console job's child passes before it touches the box: its result name is bound to
    this target, the parent tracked this attempt, and the startup flag is cleared. None = passed, else 3
    (nothing changed)."""
    import os as _os

    from lhpc.core import jobresult, webjob_gate
    if web != expected:
        print(f"web {op}: the job's result name does not match this target — refusing (nothing changed).")
        return 3
    if not webjob_gate.verify_tracked(svc.paths, web, op, target, aid, _os.getpid()):
        print(f"web {op}: could not confirm job registration — refusing (nothing changed).")
        return 3
    if not jobresult.mark_gate_passed(svc.paths, web, aid):
        print(f"web {op}: could not mark the job as started — refusing (nothing changed).")
        return 3
    return None


def _apply_flow(run, yes: bool) -> int:
    """Show a dry-run plan, then apply it after confirmation (or with --yes)."""
    plan = run(False)
    rc = _render(plan)
    if not plan.ok:
        return rc
    if plan.data.get("changes", 0) == 0:
        print("\nNothing to do.")
        return 0
    if not yes and not _confirm("\nApply these changes? [y/N] "):
        print("Aborted.")
        return 0
    return _render(run(True))


def _apply_flow_pins(run, yes: bool) -> int:
    """`_apply_flow` of `run(apply, shown)`: the apply gets the data of the plan that the user said yes to."""
    shown = {}

    def step(apply):
        res = run(apply, shown)
        shown.update(res.data)
        return res
    return _apply_flow(step, yes)


def _start_flow(run, stack: str, yes: bool, stop_cmds=None, stop_labels=None, join: bool = False) -> int:
    """`lhpc stack start`: `_apply_flow`, except when the plan names running stacks that hold what
    the start needs. Then it asks, as the console's confirm page does, whether to stop them and
    start; `--yes` answers yes. A no, or no terminal to ask on, refuses with nothing stopped; its
    suggested retry names the instance (`<stack>@<rid>`)."""
    plan = run(False)
    blockers = (plan.data.get("blockers") or []) if plan.ok else []
    if not blockers:
        return _apply_flow(lambda a: run(True) if a else plan, yes)
    _render(plan)
    holders = sorted({b["holder_stack"] for b in blockers})
    held = ", ".join(sorted({b["resource"] for b in blockers}))
    # Who is stopped, the daemon by band ("daemon on 868"), as the stop itself does.
    who = ", ".join(lbl for lbl, _ in stop_labels(blockers)) if stop_labels else ", ".join(holders)
    if yes or (sys.stdin.isatty() and sys.stdout.isatty() and _confirm(
            f"\n{held} held by {who} — stop them and start {stack}? [y/N] ")):
        return _render(run(True, stop_owners=True))
    retry = f"lhpc stack start {stack} {'--join ' if join else ''}--yes"     # `stack` names its radio; no --band
    return _render(ActionResult(
        False, f"Cannot run '{stack}': {who} must be stopped first.",
        details=[f"  `{retry}` stops them and starts it without asking"],
        next_commands=[*(stop_cmds(blockers) if stop_cmds else (f"lhpc stack stop {h}" for h in holders)),
                       retry]))


def _print_install_dep_gate(svc, stack, check: bool = False, action: str = "install", ids=None,
                            source: str = "") -> bool:
    """Install-time system-dependency gate for the CLI `install` and a source `update` (`action`; it builds too).
    Prints a WARN line for each missing OPTIONAL dep (advisory — install still proceeds) and, when a MANDATORY dep is
    missing, an ERR line plus the copyable install command(s). Returns True when a mandatory dep is missing.
    `check=False` (apply path) phrases it as a hard refusal; `check=True` (read-only preview) phrases
    it as a report — the caller renders the plan regardless and only reflects the block in the exit
    code. `stack` None → aggregate over all managed stacks, or over `ids` when given (a bare update's). `source` = the
    install source about to be used ("" = each component's recorded one: a bare update)."""
    ids = ids if ids is not None else ([stack] if stack else [s.id for s in svc.stacks()])
    block, warn = [], []
    for sid in ids:
        gate = svc.install_dep_gate(sid, source=source)
        block += [(sid, d) for d in gate["block"]]
        warn += [(sid, d) for d in gate["warn"]]
    for sid, d in warn:
        hint = f"  -> {d['install']}" if d.get("install") else ""
        kind = "GUI-only (opt-in: --with-gui)" if d.get("gui") else "optional"
        print(f"WARN  {kind} dependency not installed for '{sid}': {d['what']}{hint}")
    if not block:
        return False
    if check:
        print(f"ERR   Install is blocked for '{stack or 'all'}': missing mandatory system dependencies")
    else:
        print(f"ERR   Refusing to {action} '{stack or 'all'}': missing mandatory system dependencies.")
    cmds = []
    for sid, d in block:
        print(f"  {sid}: {d['what']}")
        if d.get("install") and d["install"] not in cmds:
            cmds.append(d["install"])
    if cmds:
        print("\nInstall them, then retry:")
        for c in cmds:
            print(f"  {c}")
    return True


def _render_gps_monitor(m: dict, sats: bool) -> int:
    """`lhpc gps --monitor`: the same snapshot the console's Monitor shows. Coordinates go to
    this terminal only; nothing here is logged."""
    ok = m["state"] != "unavailable"
    print(f"{'OK   ' if ok else 'WARN '} GPS monitor — source {m['source']}"
          + (f" (resolved: {m['resolved_source']})" if m["resolved_source"] != m["source"] else "")
          + f": {m['label']}")
    if m.get("error"):
        print(f"  error:     {m['error']}")
    if m.get("note"):
        print(f"  note:      {m['note']}")
    if m.get("device"):
        print(f"  device:    {m['device']}")
    elif m.get("devices"):
        print(f"  devices:   {', '.join(m['devices'])}")
    if m.get("lat") is not None and m.get("lon") is not None:
        print(f"  position:  {m['lat']:.6f}, {m['lon']:.6f}")
        if m.get("alt") is not None:
            kind = {"msl": "m MSL", "hae": "m HAE"}.get(m.get("alt_kind"), "m (legacy alt)")
            print(f"  altitude:  {m['alt']:.1f} {kind}")
    if m.get("time"):
        print(f"  time:      {m['time']}" + ("" if m.get("time_has_date") else " (date unavailable)"))
    if m.get("sats_used") is not None or m.get("sats_seen") is not None:
        used = "?" if m.get("sats_used") is None else m["sats_used"]
        seen = "n/a" if m.get("sats_seen") is None else m["sats_seen"]
        print(f"  satellites: {used} used of {seen} seen")
    if sats:
        rows = m.get("satellites") or []
        if not rows:
            print("  (no satellites reported)")
        for s_ in rows:
            def _f(v, w):
                return f"{v:>{w}.0f}" if isinstance(v, (int, float)) and v is not None else " " * (w - 1) + "-"
            used = {True: "used", False: "    ", None: "  ? "}.get(s_.get("used"), "  ? ")
            print(f"  {s_.get('talker', '  ')}{s_['prn']:>4}  el {_f(s_.get('el'), 3)}  "
                  f"az {_f(s_.get('az'), 3)}  snr {_f(s_.get('ss'), 3)}  {used}")
    return 0 if ok else 1


def _render_daemon(view, channel: dict[str, str] | None = None, *, start: str, last_rx: dict | None = None) -> int:
    """`start`: `daemon@<rid>`; `last_rx`: `rflog.last_rx`'s answer, as on the console's RX-TX Monitor."""
    if not view.reachable:
        print(f"ERR   daemon {view.band}: not reachable ({view.error or 'no CONF socket'})")
        print(f"\nNext:\n  lhpc stack start {start}")
        return 1
    s, st, ch = view.status, view.stats, (channel if channel is not None else {})
    if view.ready:
        print(f"OK    daemon {view.band} monitor.")
    else:
        # Reachable but the radio is not usable: never present it as a serving band.
        print(f"WARN  daemon {view.band} live but RADIO={view.radio_state or 'unknown'} "
              "(NOT READY) — no usable radio; dependents cannot start.")
    print(f"Radio: {s.get('RADIO','?')}   TX mode: {s.get('TXMODE','?')}   "
          f"TX active: {s.get('TX','?')}")
    # daemon 1.2.0 witnesses: the RUNNING chip family and +20 dBm permission (never the saved
    # switch). Absent fields = an older daemon: say "unknown", never "off".
    hp, fam = s.get("HIGHPOWER"), s.get("CHIPFAMILY")
    print(f"Chip:  {fam or 'unknown'}   high-power permission: "
          f"{'ON' if hp == '1' else 'off' if hp == '0' else 'unknown (older daemon)'}")
    if hp == "1" and str(fam).upper() == "SX127X":
        print("WARN  SX127x +20 dBm permission is enabled on this band. At +20 dBm obey the 1 % "
              "duty-cycle and 3:1 VSWR limits and provide suitable supply and cooling; nothing "
              "measures or enforces this. Warranty void if disregarded.")
    last = "-" if last_rx is None else f"{last_rx['rssi']} dBm"
    if last_rx is not None and last_rx["snr"] is not None:
        last += f" SNR {last_rx['snr']}"
    print(f"RSSI:  live {ch.get('LIVERSSI','?')} dBm   Last RX {last}   "
          f"CAD threshold {s.get('CADRSSI','?')} dBm")
    print(f"CAD:   state {ch.get('CADSTATE','?')}   CADWAIT {s.get('CADWAIT','?')}ms   "
          f"CADIDLE {s.get('CADIDLE','?')}ms")
    print(f"Stats: RX ok / err {st.get('RX','?')} / {st.get('RXDROPS','?')}  "
          f"TXOK {st.get('TXOK','?')}  TXERR {st.get('TXERR','?')}  uptime {st.get('UPTIME','?')}s")
    rid = start.partition("@")[2]                              # the radio's daemon, never a band
    print(f"\nNext:\n  lhpc daemon {rid} --feed\n  lhpc daemon {rid} --set TXMODE=DIRECT")
    return 0


def _restore_asks(file: str) -> bool:
    """An encrypted backup asks for its password on the terminal (an unreadable file: the restore says why)."""
    from lhpc.core import secrets_backup as sb
    try:
        fd = os.open(os.path.expanduser(file), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return sb.is_encrypted(fd)
    except OSError:
        return False
    finally:
        os.close(fd)


def _ask_password(ask: bool, file: str | None, *, twice: bool):
    """A password: the first line of `file`, or asked on the terminal (twice for a new one);
    None = no password; False = refused (said here)."""
    import getpass
    if file:
        try:
            with open(os.path.expanduser(file), encoding="utf-8") as f:
                return f.readline().rstrip("\r\n")     # an empty one is refused by the service
        except (OSError, UnicodeDecodeError) as exc:
            print(f"The password file {file} cannot be read ({getattr(exc, 'strerror', None) or exc}).")
            return False
    if not ask:
        return None
    try:
        password = getpass.getpass("Password: ")
        if twice and getpass.getpass("Password again: ") != password:
            print("The two passwords differ; nothing was written.")
            return False
    except (EOFError, KeyboardInterrupt):
        print("\nAborted; nothing was written.")
        return False
    return password


def _render(result: ActionResult) -> int:
    status = "OK   " if result.ok else "ERR  "
    print(f"{status} {result.summary}")
    for line in result.details:
        print(line)
    if result.next_commands:
        print("\nNext:")
        for cmd in result.next_commands:
            print(f"  {cmd}")
    return 0 if result.ok else 1


def _config_rows(svc, stack: str, inst=None) -> list[dict]:
    """Flatten config_param_groups into rows (each carries component/name/value/default/is_identity)."""
    return [r for g in svc.config_param_groups(stack, inst=inst) for r in g["rows"]]


def _config_list(svc, stack: str, inst=None) -> int:
    groups = svc.config_param_groups(stack, inst=inst)
    if not groups:
        print(f"OK    '{stack}' has no configurable parameters")
        return 0
    print(f"OK    {stack}" + (f"@{inst.rid}" if commands.own_rid(inst) else "") + " settings:")
    has_identity = False
    for g in groups:
        print(f"  [{g['name']}]")
        for r in g["rows"]:
            has_identity = has_identity or r["is_identity"]
            mark = " *" if r["is_identity"] else ""
            val = r["value"] if r["value"] != "" else "(empty)"
            # An inheriting identity field is EMPTY locally — say what it inherits instead
            # of presenting the inherited value as though it were stored.
            if r["value"] == "" and r.get("identity_hint"):
                val = f"(empty — {r['identity_hint']})"
            dflt = "" if r["value"] == r["default"] else f"   [default: {r['default'] or '(empty)'}]"
            print(f"    {r['name']}{mark} = {val}{dflt}" + (f"   ({r['note']})" if r["note"] else ""))
    if has_identity:
        print("\n  * identity — required to start (a callsign for licensed stacks; a "
              "local node name for Meshtastic/MeshCore)")
    print(f"  set a value:  lhpc config {stack} <param> <value>")
    return 0


def _ssh_confirm(r: ActionResult, command: str) -> ActionResult:
    """A save its SSH warning stopped names `command` with the confirm as the next one; any other result as it is."""
    from lhpc.core.open_ports import SSH_CLOSE_CONFIRM
    if r.ok or SSH_CLOSE_CONFIRM not in " ".join([r.summary, *r.details]):
        return r
    return ActionResult(False, r.summary, details=r.details, next_commands=[f"{command} --confirm-phrase {SSH_CLOSE_CONFIRM}"])


def _network_status(svc) -> int:
    """`lhpc network`: the Network panel's devices, access point and last change."""
    from lhpc.core import open_network
    from lhpc.core.ap_switch import NOT_POSSIBLE
    view = svc.network_view()
    on = view["mode"] == "ap"
    print("OK    network")
    for d in view["devices"]:
        wifi = d["kind"] == "wifi"
        what = ("used by the access point" if on and d["device"] == view["active"].get("device") else
                " ".join(filter(None, (wifi and d.get("joining") and "joining", wifi and d["network"], d["address"])))
                or ("connected, no address" if not wifi and d["link"] == "1" else "not connected"))
        print(f"  {d['label']:<13} {d['device']:<16} {what}")
    if open_network.counted(svc):
        waits = open_network.why_not(svc) or svc.webserver_apply_pending()
        for n in open_network.networks(svc, view):
            saved = f"closed there: {n['opens']}" if n["closed"] else "allowed"
            print(f"  Web pages in {n['cidr']}: " + (
                f"a saved change is not applied yet, so this can differ now: {saved}. To apply it: lhpc webserver apply" if waits else
                f"{saved}. To open: lhpc network --open {n['cidr']}" if n["closed"] else open_network.kept_out(svc, n["cidr"])[1] or "open"))
    named = f" · name {view['ap_ssid']}" if view["ap_ssid"] else ""
    print("  Access point: " + (
        f"on{named} · {view['active'].get('address') or 'no address yet'}" if on else
        "not known: NetworkManager does not answer" if view["silent"] else
        f"on{named} · waiting: it starts when no network with Auto-join can be joined" if view["ap_auto"] else
        f"on{named}, but its Wi-Fi card is not there" if view["ap_gone"] else
        f"off{named}" if view["ap"] else
        f"not possible: {NOT_POSSIBLE[view['can']]}" if view["can"] in NOT_POSSIBLE else
        "off, not set up yet: the Network panel asks for its name and password"))
    if view["pending"]:
        print("  A change is running; look again in a minute.")
    elif view["outcome"].get("uuid") and view["outcome"].get("ok") is False:
        print(f"  The last change failed: {view['outcome'].get('error', '')}")
    if not view["authorized"] and (view["home"] or view["can"] not in ("none", "unmanaged")):
        print("\nLHPC may not change the network on this box yet. Run this once:\n" + view["install"])
    return 0


def _ssh_device(view: dict) -> str:
    """The network device the SSH session of this command came in on, "" outside a session, "?" when it is not known."""
    at, _, zone = [*os.environ.get("SSH_CONNECTION", "").split(), "", "", ""][2].partition("%")
    if not at or zone:                                      # an IPv6 link-local address names its device
        return zone
    if ":" not in at:
        return next((d["device"] for d in view["devices"] if d["address"].partition("/")[0] == at), "?")
    try:
        with open(_IF_INET6, encoding="ascii") as f:        # address (32 hex digits), index, prefix, scope, flags, device
            own = {line.split()[0]: line.split()[-1] for line in f if line.strip()}
        return own.get(ipaddress.IPv6Address(at).exploded.replace(":", ""), "?")
    except (OSError, ValueError):
        return "?"


def _ends_ssh(view: dict, card: str) -> str:
    """The warning before `card` goes down, "" when it does not carry the SSH session of this command."""
    on = _ssh_device(view)
    return f"this {'may end' if on == '?' else 'ends'} the SSH session you are in" if card and on in (card, "?") else ""


def _new_access_point(name: str):
    """(name, password) of the box's first access point, asked on the terminal; None = refused (said here)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        _render(ActionResult(False, "This box has no access point yet. Switch it on in the Network panel or in a terminal the "
                                    "first time: it asks for the name and the password"))
        return None
    print("This box has no access point yet. Choose its name and its password (8 characters or more).")
    try:
        ssid = input(f"Name [{name}]: ").strip() or name
    except (EOFError, KeyboardInterrupt):
        print("\nAborted; nothing was switched.")
        return None
    psk = _ask_password(True, None, twice=True)
    return None if psk is False else (ssid, psk)            # the service refuses one that no access point can have


def _network_ap(svc, act: str, yes: bool) -> int:
    """`lhpc network --ap on|off|start|remove`: the Network panel's buttons. `on` ends no connection; one that
    ends the SSH session it runs in, or the last way to the box, or meets another network's address range, asks first."""
    from lhpc.core.ap_network import console_open_to, first_host, unread_refusal
    from lhpc.core.ap_switch import NOT_POSSIBLE, SILENT, on_warning
    view = svc.network_view()
    if view["silent"] and not view["authorized"]:
        return _render(ActionResult(False, SILENT))
    on, start, runs = act in ("on", "start"), act == "start", view["mode"] == "ap"
    if on and not view["ap"] and view["can"] in NOT_POSSIBLE:
        return _render(ActionResult(False, f"Cannot switch the access point on: {NOT_POSSIBLE[view['can']]}"))
    if not view["authorized"]:
        return _render(ActionResult(False, "LHPC may not change the network on this box yet", next_commands=[view["install"]]))
    if start and runs and not view["ap_restart"]:
        return _render(ActionResult(True, "The access point runs already"))
    if act == "on" and view["ap_auto"]:
        return _render(ActionResult(True, "The access point is on already" + (
            "" if runs else " and waits; `lhpc network --ap start` starts it now")))
    turn_on = svc.network_ap_now if start else svc.network_ap_on
    asked = turn_on(card=view["card"]) if on else svc.network_ap_off(remove=act == "remove")
    if not asked.ok or asked.data.get("done"):
        return _render(asked)
    new = None
    if asked.data.get("make"):
        if (new := _new_access_point(asked.data["ssid"])) is None:
            return 1
        svc._net_view_invalidate()                          # typing took its time: a Wi-Fi card may be gone by now
        asked = turn_on(card=svc.network_view()["card"])
    view = svc.network_view()                               # what the question went by
    if start and not view["read"]:
        return _render(unread_refusal())
    runs = view["mode"] == "ap"
    warn = on_warning(view) if start else ""
    goes = "" if act == "on" else view["active"].get("device") if runs else view["card"] if start else ""      # its card
    ssh = _ends_ssh(view, goes)
    for line in [*asked.details, *(f"  [warn] {w}" for w in (ssh, warn) if w)]:
        print(line)
    if (warn or ssh or asked.data.get("warns")) and not yes and not _confirm(f"\n{asked.summary} [y/N] "):
        return _render(ActionResult(False, "Nothing was switched. --yes switches without this question"))
    # The console's settings stay: the panel opened it to this access point, or left it closed, when it was set up.
    if not on:
        # With another warning than the one answered, as a cable was pulled meanwhile, the question comes again.
        while (res := svc.network_ap_off(remove=act == "remove", apply=True, warned=None if yes else asked.data["warns"])).data.get("warns"):
            asked = res
            print("\n".join(asked.details))
            if not _confirm(f"\n{asked.summary} [y/N] "):
                return _render(ActionResult(False, "Nothing was switched. --yes switches without this question"))
        return _render(res)
    res = turn_on(apply=True, allow_console=False, card=view["card"], **({"ssid": new[0], "psk": new[1]} if new else {}))
    if new and res.ok and not console_open_to(svc, f"{first_host(svc)}/{ipaddress.ip_network(view['ap_cidr']).prefixlen}"):
        res.details.append(f"  [note] the console stays closed to its devices. To open it, add {view['ap_cidr']} to the Allowed "
                           "CIDRs on the Webserver page and press Apply")
    return _render(res)


def _network_look(svc, yes: bool) -> int:
    """`lhpc network --look`: the Network panel's look for the box's networks. It switches the access point off for a while,
    so it asks first in an SSH session that came in over it."""
    from lhpc.core.ap_network import unread_refusal
    from lhpc.core.ap_switch import SILENT
    view = svc.network_view()
    if view["silent"] and not view["authorized"]:
        return _render(ActionResult(False, SILENT))
    if not view["authorized"]:
        return _render(ActionResult(False, "LHPC may not change the network on this box yet", next_commands=[view["install"]]))
    if not view["read"]:
        return _render(unread_refusal("look for your networks"))
    if view["mode"] == "ap" and (ends := _ends_ssh(view, view["active"].get("device", ""))):
        print(f"  [warn] {ends}")
        if not yes and not _confirm("\nLook for your networks now? [y/N] "):
            return _render(ActionResult(False, "Nothing was switched. --yes looks without this question"))
    return _render(svc.network_look_now())


def _network_open(svc, cidr: str, yes: bool, no_login: bool) -> int:
    """`lhpc network --open [CIDR]`: Home's question in a terminal, for a network the box is in. `no_login`: the yes to what
    has no login, which `yes` alone is not."""
    from lhpc.core import open_network
    if why := open_network.why_not(svc):
        return _render(ActionResult(False, why))
    nets = open_network.networks(svc, svc.network_view())
    try:
        cidr = str(ipaddress.ip_network(cidr, strict=False)) if cidr else ""
    except ValueError:
        return _render(ActionResult(False, f"'{cidr}' is no network; an example: 192.168.7.0/24"))
    hit = [n for n in nets if (n["cidr"] == cidr if cidr else n["closed"] or open_network.kept_out(svc, n["cidr"])[0])]
    if nets and not (hit or cidr) and svc.webserver_apply_pending():    # saved, not let in yet: the Apply says what it waits for
        return _render(svc.webserver_apply())
    if not hit:
        if not nets:
            return _render(ActionResult(False, "This box is in no network by cable or Wi-Fi now"))
        where = ", ".join(n["cidr"] for n in nets)
        return _render(ActionResult(False, f"This box is not in the network {cidr} now, but in: {where}") if cidr else
                       ActionResult(True, f"Already open to every network this box is in: {where}"))
    if len(nets) > 1 and not cidr:
        return _render(ActionResult(False, "This box is in more than one network: name the one to open to. Nothing was changed",
                                    next_commands=[f"lhpc network --open {n['cidr']}" for n in hit]))
    [net] = hit
    if net["closed"]:
        print(f"  {net['name']} ({net['cidr']}): {net['opens']}")
        if net["without_login"]:
            print(f"  [warn] No login: everybody in this network could open {', '.join(net['without_login'].values())}")
            if yes and not no_login:
                return _render(ActionResult(False, "Nothing was opened. Add --without-login to open that too"))
        if not yes and not _confirm("\nOpen to this network? [y/N] "):
            return _render(ActionResult(False, "Nothing was opened"))
        svc._invalidate_config()                            # another window may have changed it while the question stood
        if (now := open_network.here(svc, net["cidr"])) and (now["name"], now["opens"]) != (net["name"], net["opens"]):
            return _render(ActionResult(False, "The network or what opens there changed meanwhile. Nothing was opened: try again"))
    return _render(open_network.open_to(svc, net["cidr"], net["without_login"], only=net["ids"]))


def _cmd_open_port(svc, args) -> int:
    """`lhpc firewall open-port`: the console's Open ports table. A change saves the whole row list through
    `firewall_configure` (row checks, the SSH guard, the scripts), as the console's Save does."""
    from lhpc.core import open_ports as _op
    rows = svc.firewall_settings_view()["open_ports"]
    act, name = args.op_action, (args.op_name or "").strip()
    if act == "list":
        for r in rows:
            print(f"{'on ' if r['on'] else 'off'}  {r['name']:<20} {r['port']}/{r['proto']}  from {r['from']}")
        if not rows:
            print("no open ports")
        return 0
    if not name or (act == "add") != bool(args.op_port):
        print("usage: lhpc firewall open-port add NAME PORT[-PORT] | on|off|remove NAME")
        return 2
    hit = [i for i, r in enumerate(rows) if r["name"].lower() == name.lower()]
    if act == "add":
        rows.append({"name": name, "port": args.op_port, "proto": args.proto, "from": args.source, "on": True})
    elif not hit:
        print(f"ERR   no open port named {name!r} (lhpc firewall open-port list)")
        return 1
    elif act == "remove":
        del rows[hit[0]]
    else:
        rows[hit[0]] = {**rows[hit[0]], "on": act == "on"}
    r = svc.firewall_configure(open_ports=rows, confirm_close_ssh=args.confirm_phrase == _op.SSH_CLOSE_CONFIRM)
    return _render(_ssh_confirm(r, f'lhpc firewall open-port {act} "{name}"'))


def _cmd_pin(svc, args) -> int:
    from lhpc.core import pin_command
    if args.clear and (args.pin is not None or not args.part):
        print("ERR   usage: lhpc pin <part> --clear")
        return 2
    if args.pin is not None and not args.pin.strip():
        print(f"ERR   the pin is empty; to remove it: lhpc pin {args.part} --clear")
        return 2
    if args.clear or args.pin is not None:
        return _render(pin_command.save(svc, args.part, args.pin or ""))
    return _render(pin_command.show(svc, args.part))


def _cmd_config(svc, args) -> int:
    """Dispatch `lhpc config` — operator identity, or per-stack settings/daemon params.
    Enforces: operator is a reserved subcommand; modes are mutually exclusive; no ambiguous set."""
    stack = args.stack
    # Split the trailing positional group (collected as `rest` so flags may precede it — see the parser)
    # into the optional <param> [<value>]. More than two is a usage error. (Tests that construct a
    # Namespace directly set param/value and omit `rest`; honour those unchanged.)
    rest = getattr(args, "rest", None)
    if rest is not None:
        if len(rest) > 2:
            print("ERR   too many arguments — usage: lhpc config <stack> [<param> [<value>]]")
            return 2
        args.param = rest[0] if rest else None
        args.value = rest[1] if len(rest) > 1 else None
    op_flags = args.callsign is not None

    # ----- operator (RESERVED — never a stack id) -----
    if stack == "operator":
        stray = [n for n, v in (("<param>", args.param), ("--reset", args.reset),
                                 ("--daemon-param", args.daemon_param),
                                 ("--apply-daemon", args.apply_daemon),
                                 ("--reset-daemon", args.reset_daemon)) if v]
        if stray:
            print("ERR   'lhpc config operator' takes only --callsign "
                  f"(remove: {', '.join(stray)})")
            return 2
        if not op_flags:
            op = svc.config().operator
            print("OK    operator identity:")
            print(f"  callsign = {op.callsign or '(unset)'}")
            return 0
        return _render(svc.set_operator_identity(callsign=args.callsign))

    # ----- stack config -----
    if op_flags:
        print("ERR   --callsign applies only to 'lhpc config operator'")
        return 2
    from lhpc.core import instances, radios
    target, (stack, inst, _band, why) = stack, instances.resolve(svc, stack)     # `<stack>@<rid>`: its own
    if why:
        print(f"ERR   {why}")
        return 1
    if svc.stack(stack) is None:
        print(f"ERR   unknown stack '{stack}'")
        print("\nNext:\n  lhpc list")
        return 1
    daemon_mode = bool(args.daemon_param or args.apply_daemon or args.reset_daemon)
    if inst is None and not daemon_mode and not svc._is_daemon_target(stack):
        # a bare `lhpc config <stack>` never picks among several radios by band: one radio able to run it is that
        # instance (exact); several are refused by name with the instances
        rids = instances.radios_able(svc, stack)
        if len(rids) > 1:
            print(f"ERR   {stack} can run on {' or '.join(rids)}: use "
                  + " or ".join(f"{stack}@{r}" for r in rids))
            print("\nNext:\n" + "\n".join(f"  lhpc config {stack}@{r}" for r in rids))
            return 2
        if rids:
            inst, why = instances.copy_of(svc, stack, rids[0])
            if inst is None or why:
                print(f"ERR   {why or f'{stack}@{rids[0]} cannot be addressed'}")
                return 1
        elif radios.load(svc.paths).kind != radios.ABSENT:
            # a list on which no radio can run it has no instance whose settings these are; never the global file.
            # Without a list, the save itself refuses (save_config_bundle); show and --reset use the global file.
            print(f"ERR   {stack} can run on no radio of the hardware list: add or enable one on the Hardware page")
            print("\nNext:\n  lhpc hardware")
            return 1
    if daemon_mode and not svc._has_daemon_params(stack):      # never another stack's way into a radio's settings
        print(f"ERR   {stack} has no configurable daemon parameters")
        return 1
    if daemon_mode and inst is None:
        # the bare form (an app stack's or the daemon's) addresses the one radio able to run it; several are named,
        # and a radio the resolver refuses is refused: never the band's store
        rids = instances.radios_able(svc, stack)
        if len(rids) != 1:
            print(f"ERR   {stack} runs on {', '.join(rids) or 'no radio'}: name the instance, "
                  f"lhpc config {stack}@<rid> --daemon-param …")
            return 2
        inst, why = instances.copy_of(svc, stack, rids[0])
        if inst is None or why:
            print(f"ERR   {why or f'{stack}@{rids[0]} cannot be addressed'}")
            return 1
    positional = args.param is not None and args.param != "list"
    active = [m for m, on in (("--reset", args.reset), ("daemon-params", daemon_mode),
                              ("<param>", positional)) if on]
    if len(active) > 1:
        print(f"ERR   conflicting options ({', '.join(active)}) — use one at a time")
        return 2

    if args.reset:
        if not args.yes and not _confirm(f"\nReset {target} settings to defaults? [y/N] "):
            print("Aborted.")
            return 0
        return _render(svc.reset_config(stack, inst=inst))

    if daemon_mode:
        if sum(bool(x) for x in (args.daemon_param, args.apply_daemon, args.reset_daemon)) > 1:
            print("ERR   choose one of --daemon-param / --apply-daemon / --reset-daemon")
            return 2
        # daemon@<rid> = the radio's own settings (its row); <stack>@<rid> = that instance's own set, applied over the
        # row when it starts there; never the band's
        drid = inst.rid                         # every daemon-param form has its instance by now (no rid "": no band)
        if args.apply_daemon:
            return _render(svc.apply_daemon_params(stack, rid=drid))
        if args.reset_daemon:
            return _render(svc.reset_daemon_params(stack, rid=drid))
        from lhpc.core import daemon_params as _dp
        vals = {}
        for kv in args.daemon_param:
            key, sep, val = kv.partition("=")
            key = key.strip()
            if not sep or not key:
                print(f"ERR   bad --daemon-param {kv!r} — expected KEY=VALUE")
                return 2
            if key not in _dp.ALL_PARAMS:
                print(f"ERR   unknown daemon parameter {key!r} — valid: {', '.join(_dp.ALL_PARAMS)}")
                return 2
            vals[key] = val.strip()
        return _render(svc.save_daemon_params(stack, vals, rid=drid))

    if args.param is None or args.param == "list":
        return _config_list(svc, stack, inst)

    # show / set a single parameter — resolve the name to its canonical key (NO first-match).
    fields = svc.config_param_fields(stack, inst)
    matches = [f for f in fields
               if f["name"] == args.param or f"{f['component']}.{f['name']}" == args.param]
    if not matches and svc._panel_owned(stack, inst) and (panel := next(   # on the daemon backend: its daemon panel's
            (p.from_panel for c in svc.stack(stack).components for p in (c.config_file.params if c.config_file else ())
             if p.name == args.param and p.from_panel), "")):
        print(f"ERR   {args.param} of {target} is on its daemon panel: lhpc config {target} --daemon-param {panel}=VALUE")
        return 1
    if not matches:
        hint = svc.hmac_managed_param_hint(stack, args.param)
        if hint:
            print(f"ERR   {hint}")
            return 1
        print(f"ERR   unknown parameter '{args.param}' for '{stack}'")
        print(f"\nNext:\n  lhpc config {target}")
        return 1
    if len(matches) > 1:
        forms = sorted({f"{f['component']}.{f['name']}" for f in matches})
        print(f"ERR   '{args.param}' is declared by multiple components — qualify it:")
        for form in forms:
            print(f"    lhpc config {target} {form} <value>")
        return 1
    fld = matches[0]
    row = next((r for r in _config_rows(svc, stack, inst)
                if r["component"] == fld["component"] and r["name"] == fld["name"]), None)

    if args.value is None:                                  # show
        print(f"OK    {target} · {fld['component']} · {fld['name']}")
        if row is not None:
            print(f"  value   = {row['value'] or '(empty)'}" + (f"   ({row['note']})" if row["note"] else ""))
            print(f"  default = {row['default'] or '(empty)'}")
            if row.get("choices"):
                print(f"  choices = {', '.join(row['choices'])}")
        print(f"\n  set:  lhpc config {target} {args.param} <value>")
        return 0

    from lhpc.core.open_ports import SSH_CLOSE_CONFIRM
    key = f"file_{fld['key']}" if fld["kind"] == "file" else fld["key"]
    # Plain config editing, the CLI counterpart of the Settings page: clearing an identity is
    # allowed and WARNed about below; `lhpc stack start/restart` is what refuses to launch without
    # one, exactly as the web Start/Restart panel does.
    res = svc.save_config_bundle(stack, values={key: args.value}, inst=inst, chosen=True,   # the operator's named value
                                 confirm_ssh_port=args.confirm_phrase == SSH_CLOSE_CONFIRM)
    rc = _render(_ssh_confirm(res, f"lhpc config {target} {args.param} {args.value}"))
    if res.ok and row is not None and row["is_identity"]:
        ok, _fields, msg = svc.enforce_identity(stack, inst=inst)
        if not ok:
            print(f"WARN  {msg}")
    return rc


def _cmd_rflog(svc, args) -> int:
    from lhpc.core import rflog as _rflog
    if args.all or args.clear_all:
        # Every stack at once: the two flags are exclusive and take no stack and no band.
        if args.surface or (args.all and args.clear_all):
            print("usage: lhpc rflog --all on|off | lhpc rflog --clear-all (no stack)",
                  file=sys.stderr)
            return 2
        return _render(svc.set_rflog_all(args.all) if args.all else svc.rflog_clear_all())
    if not args.surface:
        print("usage: lhpc rflog <stack>@<rid> [--lines N] [--clear] [--decrypt [--follow]]"
              " | --all on|off | --clear-all", file=sys.stderr)
        return 2
    args.surface, _, rid = args.surface.partition("@")      # `<stack>@<rid>`: the radio's own file
    if _rflog.entry(args.surface) is None:
        print(f"ERR   '{args.surface}' has no RF log (one of: "
              f"{', '.join(x.surface for x in _rflog.REGISTRY)})")
        return 2
    try:
        e, job = _rflog.resolve_job(args.surface, rid)
    except ValueError as exc:
        print(f"ERR   {exc}")                                   # usage: band required/rejected
        return 2
    if args.clear:
        # Clear is Clear: resolve and clear, never read first — reading the meshtastic trace
        # is an active operation (it rolls an oversized file), and a roll before a Clear
        # would copy 5 MB to `.1` only to delete it.
        return _render(svc.rflog_clear(e.writer, job))
    if args.decrypt:
        if not e.decoder:
            print(f"ERR   '{args.surface}' is plaintext already — see the ascii column / tnc2 field")
            return 2
        return _rflog_decrypt(svc, e, job, args.lines, args.follow)
    try:
        path, lines = svc.rflog_tail(args.surface, rid, args.lines)
    except ValueError as exc:
        print(f"ERR   {exc}")
        return 2
    print(path or "(no log file yet)")
    for line in lines:
        print(line)
    if not lines:
        print("(no output yet)")
    return 0


def _visible(text: str) -> str:
    """Radio-controlled text for a terminal: control characters (ESC/OSC sequences included)
    become visible escapes, never raw bytes the terminal would interpret."""
    out = []
    for ch in str(text):
        o = ord(ch)
        if o < 0x20 or o == 0x7f or 0x80 <= o < 0xa0:
            out.append(f"\\x{o:02x}")
        else:
            out.append(ch)
    return "".join(out)


def _rflog_decrypt(svc, e, job: str, lines: int, follow: bool) -> int:
    """Print the tail (and, with --follow, every new frame) decoded; stdout only."""
    seen = set()

    def batch(window=lines):
        path, records = svc.rflog_records(e.writer, job, window)
        res = svc.rflog_decode(e.writer, job, records)
        if res["error"]:
            print(f"ERR   {_visible(res['error'])}")
            return path, None
        return path, res["records"]

    path, recs = batch()
    if recs is None:
        return 1
    print(path or "(no log file yet)")
    if not recs:
        print("(no output yet)")
    try:
        return _rflog_print_loop(lines, follow, recs, seen, batch)
    except KeyboardInterrupt:
        return 0


def _rflog_print_loop(lines, follow, recs, seen, batch) -> int:
    import time as _t
    while True:
        for r in recs:
            if r["key"] in seen:
                continue
            seen.add(r["key"])
            if not r.get("ts"):                       # not a frame the parser knows: raw, escaped
                print(_visible(r.get("raw", "")))
                continue
            prefix = " ".join(x for x in (r.get("ts", ""), r.get("dir", ""),
                                          f"rssi={r['rssi']:.2f}" if r.get("rssi") is not None else "",
                                          f"snr={r['snr']:.2f}" if r.get("snr") is not None else "",
                                          f"len={r['len']}" if r.get("len") is not None else "",
                                          f"outcome={r['outcome']}" if r.get("outcome") else "") if x)
            status = r.get("status", "")
            body = r.get("decoded", "")
            if status and status != "ok":
                body = f"[{body or status}]"
            elif not status:                          # not decoded (decoder-level error): the payload as logged
                body = r.get("ascii") or r.get("hex") or ""
            peer = f" {r['peer']}" if r.get("peer") else ""
            kind = f" {r['kind']}" if r.get("kind") else ""
            print(f"{prefix}{kind}{peer}: {_visible(body)}")
        sys.stdout.flush()                                # a pipe or a file sees each batch as it happens
        if not follow:
            return 0
        _t.sleep(2.0)
        # Following: re-read the last 300 lines (or --lines, if larger) every poll, not just
        # `--lines` — a burst between two polls must not slip past a small window; dedup by key
        # keeps the output to new frames. More than 300 frames in two seconds is not LoRa.
        _path, recs = batch(max(lines, 300))
        if recs is None:
            return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lhpc",
        description="LoRaHAM Pi Control — install, update, configure and "
        "orchestrate LoRaHAM Pi stacks.",
        epilog="Run 'lhpc help <topic>' for: safety, resources, profiles.",
    )
    parser.add_argument("--version", action="version", version=f"lhpc {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("list", help="List stacks defined in the manifest")

    p_status = sub.add_parser(
        "status", help="Show stack/component status (bounded, read-only)"
    )
    p_status.add_argument("stack", nargs="?", help="Limit to one stack")
    p_status.add_argument(
        "--versions", action="store_true", help="Show source/pin status instead"
    )

    p_explain = sub.add_parser("explain", help="Explain a stack and its components")
    p_explain.add_argument("stack", help="Stack id (e.g. daemon, meshcom, meshcore)")

    sub.add_parser("doctor",
                   help="Bounded health checks (local; contacts a configured gpsd only)")

    p_deps = sub.add_parser("deps", help="Show declared system dependencies (or render a bootstrap script)")
    p_deps.add_argument("--script", action="store_true",
                        help="Print an executable bootstrap-deps.sh (run it yourself with sudo)")

    p_boot = sub.add_parser("bootstrap", help="Create the runtime root and default config")
    p_boot.add_argument("--yes", action="store_true", help="Apply without confirmation")

    p_install = sub.add_parser("install", help="Install or verify managed sources in the runtime root")
    p_install.add_argument("stack", nargs="?", help="Limit to one stack, with --source manual also to one part of a stack")
    p_install.add_argument("--check", action="store_true", help="Dry run (plan only)")
    p_install.add_argument("--yes", action="store_true", help="Apply without confirmation")
    p_install.add_argument("--source", choices=source_registry.CHANNELS,
                           default="",
                           help="Channel: binary (prebuilt, where published — the default for "
                                "those stacks) | pinned | dev | stable | manual (your pins)")
    # Internal (web-job only): record a green/red task-banner result under this run's job-result marker,
    # gated on the parent's identity tracking. STRICTLY bound to install-<stack>.log + attempt id.

    p_install.add_argument("--web-result", default="", help=argparse.SUPPRESS)
    p_install.add_argument("--attempt-id", default="", help=argparse.SUPPRESS)
    p_install.add_argument("--expect-pins", default=None, help=argparse.SUPPRESS)      # the pins the console's page showed

    p_ia = sub.add_parser("auto-install",
                          help="Install/update, build and test ALL stacks in one guided "
                               "run (this can take several minutes)")
    p_ia.add_argument("--yes", action="store_true", help="Apply without confirmation")
    p_ia.add_argument("--source", choices=source_registry.CHANNELS, default="",
                      help="Channel for every stack (default: each stack's own — binary where "
                           "published, else pinned)")
    p_ia.add_argument("--tests", action="store_true",
                      help="Run host tests (off by default)")
    p_ia.add_argument("--tx", action="store_true",
                      help="After the run, start the daemon TEMPORARILY and transmit ONE "
                           "bounded test frame per ready band (REAL RF — dummy loads!); implies --tests")
    p_ia.add_argument("--status", action="store_true",
                      help="Show the auto-install run state and any recovery required, then exit")
    p_ia.add_argument("--recover", action="store_true",
                      help="Acknowledge a crashed/interrupted run and clear its leftover state so a new run "
                           "can start")
    p_ia.add_argument("--confirm-orphan", action="store_true",
                      help="With --recover: confirm a run whose child process may still be running "
                           "(ORPHAN RISK) — find and stop it FIRST")
    p_ia.add_argument("--run-id", default="", help=argparse.SUPPRESS)

    p_pin = sub.add_parser("pin", help="Show, set or clear your own pins, which the lane Manual installs")
    p_pin.add_argument("part", nargs="?", default="", help="A part or a stack; omit to list all")
    p_pin.add_argument("pin", nargs="?", help="A full commit sha (40 characters), or a version number for a part that is "
                                              "downloaded; it is looked up before it is saved")
    p_pin.add_argument("--clear", action="store_true", help="Remove the pin: Known working again")

    p_hmac = sub.add_parser("hmac",
                            help="MeshCom HMAC password: status, or enable/disable/renew "
                                 "(rebuilds the firmware — several minutes)")
    p_hmac.add_argument("action",
                        choices=("status", "enable", "disable", "renew", "abort", "recover"))
    p_hmac.add_argument("stack", nargs="?", default="",
                        help="Target stack (default: the meshcom stack)")
    p_hmac.add_argument("--yes", action="store_true",
                        help="Apply now (rebuilds the firmware + restarts the link)")
    p_hmac.add_argument("--confirm-phrase", default="",
                        help="Required to DISABLE (removes client authentication): "
                             f"--confirm-phrase {_HMAC_DISABLE_CONFIRM}")

    # Internal: the detached Wi-Fi connect/finalize helper spawned by the Network panel's
    # connect flow (activation + lease + console CIDR). Not for direct use.
    p_nf = sub.add_parser("_network-finalize")
    p_nf.add_argument("--uuid", required=True)
    p_nf.add_argument("--op-id", required=True)
    p_nf.add_argument("--delay", type=float, default=1.5)

    # Internal: the detached HMAC-apply driver spawned by the web/CLI apply flow. Not for direct use.
    p_hd = sub.add_parser("_hmac-apply")
    p_hd.add_argument("stack")
    p_hd.add_argument("action", choices=("enable", "disable", "renew"))
    p_hd.add_argument("run_id")

    # Internal: the DETACHED web Start/Restart runner (spawned by `spawn_start_job`). Proves the
    # parent tracked this attempt, then runs the ordinary locked start()/restart() with the admission
    # hook; the result lands in the attempt marker for the task banner. Not for direct use.
    p_ss = sub.add_parser("_stack-start")
    p_ss.add_argument("target")
    p_ss.add_argument("--web-result", default="", help=argparse.SUPPRESS)
    p_ss.add_argument("--attempt-id", default="", help=argparse.SUPPRESS)
    # the instance's radio (the daemon's, or a listed copy's)
    p_ss.add_argument("--radio", default="", help=argparse.SUPPRESS)
    p_ss.add_argument("--stop-owners", action="store_true", help=argparse.SUPPRESS)
    p_ss.add_argument("--cascade", action="store_true", help=argparse.SUPPRESS)
    p_ss.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)
    p_ss.add_argument("--plan-hash", default=None, help=argparse.SUPPRESS)   # the confirmed plan's hash
    p_ss.add_argument("--join", action="store_true", help=argparse.SUPPRESS)  # Connect: the start joins the node

    # Internal: uninstall.sh's quiescence gate — refuses on active jobs / unresolved auto-install|HMAC
    # / UNKNOWN state, then stops managed stacks (clients before the shared daemon) with verified
    # cessation. Exit 0 = safe to remove controller state; nonzero = abort teardown. Not for direct use.
    p_up = sub.add_parser("_controller-uninstall-prep")
    p_up.add_argument("--root", default="", help="target runtime root")

    # Internal: uninstall.sh's ATOMIC guard claim/release (O_EXCL|O_NOFOLLOW). claim exits nonzero if a
    # guard already exists (concurrent/interrupted uninstall) or is unsafe; release removes ONLY the
    # guard owned by --nonce. Not for direct use.
    p_gc = sub.add_parser("_uninstall-guard-claim")
    p_gc.add_argument("--root", default="")
    p_gc.add_argument("--pid", default="")
    p_gc.add_argument("--nonce", required=True)
    p_gc.add_argument("--start", default="")
    p_gr = sub.add_parser("_uninstall-guard-release")
    p_gr.add_argument("--root", default="")
    p_gr.add_argument("--nonce", required=True)

    # Internal: the NEW checkout's re-render of the stack proxies after a self-update, run
    # out of process by the update itself. Not for direct use.
    p_wr = sub.add_parser("_webserver-rerender")
    p_wr.add_argument("--root", required=True, help=argparse.SUPPRESS)

    # Internal: the NEW checkout's repair of the managed units after a self-update. The release BEFORE this one
    # calls it, so its name and its arguments stay as they are.
    p_ur = sub.add_parser("_units-repair")
    p_ur.add_argument("--root", required=True, help=argparse.SUPPRESS)
    p_ur.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)   # the parent's held admission, inherited

    p_help = sub.add_parser("help", help="Detailed help on a topic")
    p_help.add_argument("topic", nargs="?", help="safety | resources | profiles")

    # Start/stop/restart a stack or component.
    p_stack = sub.add_parser("stack", help="Start/stop/restart a stack or component")
    stack_sub = p_stack.add_subparsers(dest="stack_action", metavar="<action>")
    for action, ahelp in (("start", "Start a stack/component"),
                          ("stop", "Stop a stack/component"),
                          ("restart", "Restart a stack/component"),
                          ("poststart", "Re-run post-start steps against a RUNNING stack "
                                        "(no restart — e.g. re-apply the MeshCom callsign)")):
        sp = stack_sub.add_parser(action, help=ahelp)
        # every instance by name, `<stack>@<rid>`; a bare stack is refused with the radios it can run on (a bare stop
        # or restart of a running one: with its running instances). No --band: the band is the radio's.
        sp.add_argument("stack", metavar="stack@rid", help="<stack>@<rid> (or <component>@<rid>)")
        if action in ("start", "stop", "restart"):          # `--radio RID` stays for scripts: daemon@RID
            sp.add_argument("--radio", default="", metavar="RID", help="The daemon of this radio: daemon@RID")
        if action == "start":                               # a further radio of the running Reticulum node
            sp.add_argument("--join", action="store_true",
                            help="Connect this radio to the running Reticulum node (live, no restart)")
        sp.add_argument("--yes", action="store_true", help="Apply without confirmation")

    # The operator's hard stop: SIGTERM, 5 s, SIGKILL over one instance's processes.
    p_kill = sub.add_parser("kill", help="Hard-stop a stack, or one component of it (SIGKILL after 5 s)")
    p_kill.add_argument("target", metavar="stack@rid", help="<stack>@<rid>: the stack's instance on radio rid")
    p_kill.add_argument("component", nargs="?", default="", help="Only this component of the stack")
    p_kill.add_argument("--yes", action="store_true", help="Apply without confirmation")

    # Per-stack settings (callsign/params/daemon params) and the global operator identity.
    p_cfg = sub.add_parser("config", help="View or set stack settings and operator identity")
    p_cfg.add_argument("stack", help="Stack id, or 'operator' for the global callsign")
    # ONE greedy trailing group, not two nargs="?" positionals: on Python 3.12.x argparse cannot
    # backfill split-across-an-optional positionals (`config <stack> --reset <param> <value>` dies with
    # SystemExit(2) before the handler's graceful conflict check). `nargs="*"` collects them uniformly;
    # the handler splits into param/value.
    p_cfg.add_argument("rest", nargs="*", metavar="[param [value]]",
                       help="Parameter name (or 'list'); optionally a new value. Omit to list all. "
                            "Qualify a duplicated name as <component>.<param>.")
    p_cfg.add_argument("--confirm-phrase", default="", help="Type 'close-ssh' to save a port that SSH uses")
    p_cfg.add_argument("--reset", action="store_true", help="Reset this stack's settings to defaults")
    p_cfg.add_argument("--yes", action="store_true", help="Apply --reset without confirmation")
    p_cfg.add_argument("--daemon-param", metavar="KEY=VALUE", action="append", dest="daemon_param",
                       help="Save a daemon parameter of this instance, e.g. TXMODE=DIRECT (repeatable); "
                            "daemon@<rid>: the radio's default, each instance's own overrides it")
    p_cfg.add_argument("--apply-daemon", action="store_true", dest="apply_daemon",
                       help="Apply this instance's saved daemon parameters to its radio's running daemon")
    p_cfg.add_argument("--reset-daemon", action="store_true", dest="reset_daemon",
                       help="Reset this instance's daemon parameters")
    p_cfg.add_argument("--callsign", help="(operator only) set the global operator callsign")

    p_build = sub.add_parser("build", help="Build a stack/component")
    p_build.add_argument("target", help="Stack/component id")
    p_build.add_argument("--yes", action="store_true", help="Apply without confirmation")
    # Internal (console job only, as install's): the web client's Build runs here as a detached job.
    p_build.add_argument("--web-result", default="", help=argparse.SUPPRESS)
    p_build.add_argument("--attempt-id", default="", help=argparse.SUPPRESS)

    p_logs = sub.add_parser("logs", help="Show a bounded tail of a component's log")
    p_logs.add_argument("target", help="Stack/component id")
    p_logs.add_argument("--lines", type=int, default=200, help="Tail length")

    # RF logs read the same registry as the web UI (lhpc/core/rflog.py): graywolf maps to the
    # kiss TNC's file, the daemon has one file per radio (`<rid>/rf-daemon.log`), nothing else is reachable here.
    p_rf = sub.add_parser("rflog", help="Show or clear a stack's RF log (what its radio heard and sent)")
    p_rf.add_argument("surface", nargs="?", default="",
                      help="daemon | graywolf | meshcom | meshtastic | meshcore | reticulum")
    p_rf.add_argument("--all", choices=("on", "off"),
                      help="Switch every stack's RF log on or off (no stack)")
    p_rf.add_argument("--clear-all", action="store_true",
                      help="Clear every stack's RF log (no stack)")
    p_rf.add_argument("--lines", type=int, default=300, help="Tail length")
    p_rf.add_argument("--clear", action="store_true",
                      help="Empty the log in place and remove its previous segment")
    p_rf.add_argument("--decrypt", action="store_true",
                      help="Decode encrypted payloads in memory with the keys on this box "
                           "(meshtastic, meshcore, reticulum); prints, never writes")
    p_rf.add_argument("--follow", action="store_true",
                      help="With --decrypt: keep printing new frames as they arrive (Ctrl-C ends)")

    from lhpc.core.config import GPS_BAUDS as _GPS_BAUDS
    from lhpc.core.config import GPS_SOURCES as _GPS_SOURCES
    from lhpc.core.config import HW_SETUPS as _HW_SETUPS
    p_as = sub.add_parser("autostart",
                          help="Boot auto-restore: restart previously running stacks after a reboot")
    p_as.add_argument("switch", nargs="?", choices=("on", "off"),
                      help="Enable/disable (applies at the NEXT boot); no argument: show the "
                           "switch and the last boot-restore result")
    # PLUMBING, run ONLY by lhpc-boot-restore.service at boot. Exit code contract: 0 whenever the
    # driver completed and durably recorded every terminal result (even with failed stacks — the
    # RemainAfterExit oneshot must stay active); nonzero only for driver/integrity failures.
    p_as.add_argument("--run-service", action="store_true", help=argparse.SUPPRESS)

    p_hw = sub.add_parser("hardware",
                          help="Show or set the radio hardware setup (which board(s) the box has)")
    p_hw.add_argument("setup", nargs="?", choices=(*_HW_SETUPS, "remove", "detect"),
                      help="e.g. loraham | uputronics | waveshare-433 (no arg: show the setup and the radios); "
                           "`remove <rid>` removes one radio of the hardware list; `detect <rid>` asks its chip")
    p_hw.add_argument("rid", nargs="?", help="with remove or detect: the radio id (r1 … r99)")
    p_hw.add_argument("--confirm-phrase", default="", dest="hw_confirm_phrase",
                      help="with remove: remove-<rid>; without it the remove is a dry run that changes nothing")
    # The per-radio +20 dBm permission (daemon 1.2.0 --high-power) and OCP, in the radio's row of the
    # hardware list: `lhpc config daemon` deliberately exposes none of the daemon's run params, so this is the CLI
    # for them. Saves; restarts nothing.
    p_hw.add_argument("--high-power", nargs=2, metavar=("RID", "off|on"),
                      help="Allow POWER=20 on radio RID (an SX127x board; 21-22 on a Meshstick), off|on, from the "
                           "radio's next daemon start. At +20 dBm: duty cycle <= 1 %%, VSWR <= 3:1, "
                           "cooling; nothing enforces it; warranty void if disregarded")
    p_hw.add_argument("--ocp", nargs=2, metavar=("RID", "auto|MA"),
                      help="PA over-current limit of radio RID: auto (140 mA with high power, else 100) "
                           "or mA its chip can represent. Takes effect at the radio's next daemon start")

    # Guarded passthrough to the managed Meshtastic CLI (parsed by _cmd_meshtastic, not here — it
    # forwards arbitrary upstream argv). Registered only so it appears in the command list.
    sub.add_parser("meshtastic", add_help=False,
                   help="Run the managed Meshtastic CLI against the local node "
                        "(forwards upstream args; try `lhpc meshtastic --help`)")

    # GPS is a GLOBAL setting like `hardware`, not a per-stack parameter: every stack that
    # can use a position takes it from here, so two stacks can never disagree about where
    # position comes from. Per-stack settings only turn GPS on or off.
    p_gps = sub.add_parser("gps",
                           help="Show or set the position source shared by all stacks")
    p_gps.add_argument("--source", choices=tuple(_GPS_SOURCES),
                       help="auto (default) | off | gpsd | nmea | fixed")
    p_gps.add_argument("--host", help="gpsd host (default 127.0.0.1; a remote box is fine)")
    p_gps.add_argument("--port", type=int, help="gpsd port (default 2947)")
    p_gps.add_argument("--device", help="NMEA character device, for --source nmea")
    p_gps.add_argument("--baud", type=int, dest="nmea_baud",
                       help=f"NMEA baud ({', '.join(str(b) for b in _GPS_BAUDS)}); default 9600")
    p_gps.add_argument("--lat", dest="fixed_lat", help="fixed latitude (decimal degrees)")
    p_gps.add_argument("--lon", dest="fixed_lon", help="fixed longitude (decimal degrees)")
    p_gps.add_argument("--alt", dest="fixed_alt", help="fixed altitude (metres, optional)")
    # The Monitor: read-only, prints what the running source reports (docs/gps.md, "Monitor").
    # Mutually exclusive with every setting flag above, checked before dispatch reaches set_gps().
    p_gps.add_argument("--monitor", action="store_true",
                       help="Show the live receiver state: fix, coordinates, altitude, satellites "
                            "(read-only; coordinates are printed to this terminal only)")
    p_gps.add_argument("--sats", action="store_true",
                       help="With --monitor: also list the satellites (PRN, elevation, azimuth, SNR, used)")

    # Internal: the per-consumer NMEA bridge, started by the lifecycle. Not operator-facing
    # (same underscore convention as _hmac-apply).
    p_gpsb = sub.add_parser("_gps-bridge")
    p_gpsb.add_argument("consumer", help=argparse.SUPPRESS)
    p_gpsb.add_argument("--state", default="", help=argparse.SUPPRESS)

    # Mirrors config.FIREWALL_MODES exactly, like _WS_MODES below — the CLI never invents policy
    # vocabulary of its own.
    _FW_MODES = ["secure-default", "compatibility"]
    p_fw = sub.add_parser("firewall",
                          help="Managed firewall status, policy settings + the apply/reset scripts")
    p_fw.add_argument("--script", action="store_true",
                      help="Write the apply script and print it to stdout (run it yourself with sudo)")
    p_fw.add_argument("--reset-script", action="store_true",
                      help="Print the reset script to stdout")
    # POLICY settings — the same fields the console's firewall panel writes, so a headless box is
    # not a second-class citizen. This matters most for the AP: without its DHCP/DNS allowance a
    # phone cannot even join, and the console you would need to fix that is only reachable OVER
    # that AP. Every flag omitted = unchanged; a list flag given REPLACES that list ("" clears it).
    p_fw.add_argument("--mode", choices=_FW_MODES,
                      help="Policy mode: secure-default (deny unwanted) | compatibility")
    p_fw.add_argument("--ap", choices=("on", "off"),
                      help="Access-Point DHCP/DNS server rules (needs --ap-interface + --ap-cidr)")
    p_fw.add_argument("--ap-interface", help="AP interface, e.g. wlan0")
    p_fw.add_argument("--ap-cidr", help="AP IPv4 subnet, e.g. 10.42.0.0/24")
    p_fw.add_argument("--allow-endpoints",
                      help="Endpoint ids allowed DIRECT access, comma/space separated; \"\" = none")
    p_fw.add_argument("--recommended", action="store_true",
                      help="Safe preset: firewall on, secure-default, no direct access, AP rules "
                           "only while the box's access point is on (lhpc-ap: always), only switched-on SSH rows kept")
    # Open ports: the ports the box accepts from outside (SSH is a row too), the console's Open ports table.
    from lhpc.core.open_ports import SSH_CLOSE_CONFIRM
    p_fws = p_fw.add_subparsers(dest="fw_cmd")
    p_on = p_fws.add_parser("on", help="Switch the firewall on, with the saved settings")
    ssh_help = f"Type '{SSH_CLOSE_CONFIRM}' for a change that lets less in over SSH"
    p_fw.add_argument("--confirm-phrase", default="", help=ssh_help)
    p_on.add_argument("--confirm-phrase", default=argparse.SUPPRESS, help=ssh_help)     # keeps one given before `on`
    p_fws.add_parser("off", help="Switch it off: LHPC no longer filters incoming connections")
    p_op = p_fws.add_parser(
        "open-port", help="List, add, switch on/off or remove an open port (SSH is one)")
    p_op.add_argument("op_action", choices=("list", "add", "on", "off", "remove"), metavar="list|add|on|off|remove")
    p_op.add_argument("op_name", nargs="?", metavar="NAME", help='the row\'s name, e.g. Waev or "SSH 2222"')
    p_op.add_argument("op_port", nargs="?", metavar="PORT[-PORT]", help="add: a port or a range, e.g. 8000-8010")
    p_op.add_argument("--proto", choices=("tcp", "udp"), default="tcp", help="add: tcp (default) or udp")
    p_op.add_argument("--from", dest="source", default="home", metavar="home|anywhere|CIDR,..",
                      help="add: who may connect; home (default) = private networks")
    p_op.add_argument("--confirm-phrase", default=argparse.SUPPRESS, help=ssh_help)

    # NA: the console's Network panel in a terminal. --ap-cidr stores the setting (network_set_ap_cidr: the phrase
    # first, then the value); the AP takes it at its next start.
    p_net = sub.add_parser("network", help="The box's network devices and its access point: status, on, off, start, remove, "
                                           "look for networks, open LHPC to one, IPv4 subnet",
                           description="The box's network devices and its access point. Joining a network, its password and "
                                       "Auto-join are the system's own Wi-Fi settings: use nmcli or nmtui.")
    net_do = p_net.add_mutually_exclusive_group()
    net_do.add_argument("--ap", choices=("on", "off", "start", "remove"),
                        help="on: the access point starts when no network can be joined; off; start: now; remove. The first "
                             "time, on and start ask for its name and password")
    net_do.add_argument("--look", action="store_true",
                        help="Look now for the networks with Auto-join while the access point has their Wi-Fi card")
    net_do.add_argument("--open", nargs="?", const="", metavar="CIDR",
                        help="Open what you opened to a network before also to CIDR, a network the box is in (default: the one)")
    net_do.add_argument("--ap-cidr", metavar="CIDR|default",
                        help="Private IPv4 subnet, /16 to /28, e.g. 10.43.0.0/24; 'default' = 10.42.0.0/24")
    p_net.add_argument("--yes", action="store_true",
                       help="Switch or open without confirmation, also when that cuts the box's only connection or your SSH session")
    p_net.add_argument("--without-login", action="store_true",
                       help="With --open --yes: open also what has no certificate login")
    from lhpc.core.ap_network import AP_CIDR_CONFIRM
    p_net.add_argument("--confirm-phrase", default="",
                       help=f"Type '{AP_CIDR_CONFIRM}' to confirm a new subnet")

    p_daemon = sub.add_parser("daemon", help="Monitor a radio's daemon, or apply a live setting")
    p_daemon.add_argument("rid", help="the radio id (r1..r99, the Hardware list's)")
    p_daemon.add_argument("--set", metavar="KEY=VALUE", dest="set_kv",
                          help="Apply a live CONF setting (e.g. TXMODE=DIRECT)")
    p_daemon.add_argument("--feed", action="store_true", help="Show recent RX/TX activity")
    p_daemon.add_argument("--yes", action="store_true", help="Apply --set without confirmation")

    for name in ("update", "uninstall"):
        sp = sub.add_parser(name, help=f"{name.capitalize()} a stack/component")
        sp.add_argument("target", nargs="?", default="", help="Stack/component id")
        sp.add_argument("--yes", action="store_true", help="Apply without confirmation")
        if name == "update":
            # "binary" belongs here too: an operator on the source channel must be able to
            # move a stack BACK to the published artifact with `update --source binary`,
            # exactly as install offers it (the service validates it per stack).
            sp.add_argument("--source", choices=source_registry.CHANNELS,
                            default="",
                            help="Version to fetch: prebuilt binary / latest dev / latest stable / pinned / manual = your pins "
                                 "(default: "
                                 "the channel each source was installed from; pinned if unknown)")
            # An alias of `--source stable` for a fetched package (graywolf); accepted, not listed.
            sp.add_argument("--upstream", action="store_true", help=argparse.SUPPRESS)

    p_clean = sub.add_parser("clean", help="DESTRUCTIVE: purge a stack (sources, config, "
                             "logs, history)")
    p_clean.add_argument("target", help="Stack id")
    p_clean.add_argument("--purge", action="store_true",
                         help="Required: confirm the destructive purge")
    p_clean.add_argument("--yes", action="store_true", help="Apply without interactive confirm")

    p_test = sub.add_parser("test", help="Run host tests, or a bounded TX test with --tx")
    p_test.add_argument("target", help="Stack/component id")
    p_test.add_argument("--tx", action="store_true", help="TX-capable test (real RF, dummy loads)")
    p_test.add_argument("--yes", action="store_true", help="Non-interactive confirm")

    p_sc = sub.add_parser("source-check",
                          help="Check managed sources for available upstream updates (read-only)")
    p_sc.add_argument("target", nargs="?", default="", help="Limit to one stack/component")
    p_sc.add_argument("--json", action="store_true", help="Print the result as JSON (incl. the stacks behind)")

    p_bk = sub.add_parser("backup", help="Write one 0600 file (in clear, or with a password) with the box's "
                                          "certificates, secrets, identities, settings and radio logs")
    p_bk.add_argument("file", nargs="?", default=None,
                      help="The file to create (never over an existing one); default: "
                           "$HOME/lhpc-backup-<host>-<UTC time>.tar (.tar.gpg with a password)")
    _bk_pw = p_bk.add_mutually_exclusive_group()
    _bk_pw.add_argument("--password", action="store_true",
                        help="Encrypt the file with a password, asked twice on the terminal (gpg)")
    _bk_pw.add_argument("--password-file", metavar="F", help="Encrypt with the first line of F as the password")
    p_rs = sub.add_parser("restore", help="Check a backup and print what it would change; "
                                          "--yes creates, --overwrite overwrites")
    p_rs.add_argument("file", help="A file written by lhpc backup")
    p_rs.add_argument("--password-file", metavar="F",
                      help="The password of an encrypted file: the first line of F (else asked on the terminal)")
    p_rs.add_argument("--only", choices=("pki",), default="",
                      help="pki: only the two certificate authorities (to share them with another box)")
    _rs_mode = p_rs.add_mutually_exclusive_group()
    _rs_mode.add_argument("--yes", action="store_true", help="Apply when no target exists on this box")
    _rs_mode.add_argument("--overwrite", action="store_true",
                          help="Apply over existing targets (on a terminal you type 'overwrite')")

    p_su = sub.add_parser("self-update", help="Check for / apply lhpc's own update")
    p_su.add_argument("--apply", action="store_true",
                      help="Apply the update (fast-forward); a running console service (lhpc-web) is stopped for it "
                           "and started again")
    p_su.add_argument("--overwrite", action="store_true",
                      help="Reset the checkout to upstream: discard local changes (modified + "
                           "non-ignored untracked files) or a diverged history that can't fast-forward")
    p_su.add_argument("--yes", action="store_true", help="Apply without an interactive confirm")
    p_su.add_argument("--repair-integration", action="store_true",
                      help="Install/restore the managed web console + one-click updater units")
    p_su.add_argument("--recover-request", action="store_true",
                      help="Clear a stuck one-click update request/in-flight record (safe)")
    # PLUMBING, run ONLY by lhpc-selfupdate.service (claims the request; mode comes from it).
    # Operators use --apply; the unit is parameter-free by design.
    p_su.add_argument("--run-service", action="store_true", help=argparse.SUPPRESS)

    p_web = sub.add_parser("web", help="Start the local operator web console")
    p_web.add_argument("--host", default="127.0.0.1", help="Bind host (loopback only)")
    p_web.add_argument("--port", type=int, default=8770, help="Bind port")
    p_web.add_argument("--socket", action="store_true",
                       help="Production mode: serve on the protected Unix socket behind nginx "
                            "(no TCP listener; requires waitress)")

    # Webserver (controller-owned): production Nginx + Waitress + TLS/mTLS control.
    # Vocabulary mirrors the service enums exactly (config.WEBSERVER_ACCESS_MODES / STACKWEB_MODES
    # / WEBSERVER_SCHEMES) so the CLI never diverges from the web UI / service.
    _WS_MODES = ["local-open-remote-auth", "auth-everywhere", "no-auth"]
    _STACKWEB_MODES = ["local", "lan", "public"]
    _WS_SCHEMES = ["https", "http"]
    p_ws = sub.add_parser("webserver", help="Production webserver (HTTPS/mTLS) control")
    # Hidden: the lhpc-nginx-restart.service ExecStart body (mirror of `self-update --run-service`).
    p_ws.add_argument("--run-restart-service", action="store_true", help=argparse.SUPPRESS)
    p_ws.add_argument("--firewall-boot-gate", action="store_true", help=argparse.SUPPRESS)
    ws_sub = p_ws.add_subparsers(dest="ws_cmd")
    ws_sub.add_parser("status", help="Cached webserver status (read-only)")
    ws_sub.add_parser("verify", help="Check webserver settings and status and save the result")
    ws_sub.add_parser("apply", help="Validate + activate (reload) the current config")
    ws_sub.add_parser("start-service", help="Generate the config and enable/start nginx (run from a shell, not a unit)")
    ws_sub.add_parser("disable-remote", help="Close the console to the network (bind loopback); stack pages stay as they are")
    ws_sub.add_parser("reset-defaults", help="Reset desired config to safe defaults")
    p_ws_tls = ws_sub.add_parser("tls-renew", help="Renew the HTTPS server certificate")
    _add_clock_override(p_ws_tls)
    p_ws_logs = ws_sub.add_parser("logs", help="Tail the nginx front-end access/error log")
    p_ws_logs.add_argument("--access", action="store_true", help="Access log (default: error log)")
    p_ws_logs.add_argument("--lines", type=int, default=300, help="Lines to tail (default 300)")
    p_ws_init = ws_sub.add_parser("init", help="Bootstrap PKI (two CAs + server cert + CRL)")
    p_ws_init.add_argument("--dns", action="append", default=[], help="DNS SAN (repeatable)")
    p_ws_init.add_argument("--ip", action="append", default=[], help="IP SAN (repeatable)")
    p_ws_init.add_argument("--confirm-recreate", action="store_true",
                           help="Confirm DESTRUCTIVE re-init when a CA already exists")
    # No clock override on init: it is not clock-gated, and under an unverified clock it
    # uses the fixed provisional window rather than dating from the clock -- the flag would have
    # nothing to override and its help text would describe the opposite of what happens.
    p_ws_cfg = ws_sub.add_parser("configure", help="Set desired webserver config")
    p_ws_cfg.add_argument("--bind", help="Listen address: 127.0.0.1 (loopback) or 0.0.0.0 (remote)")
    p_ws_cfg.add_argument("--port", type=int, help="HTTPS port (default 8443)")
    p_ws_cfg.add_argument("--access-mode", "--auth", choices=_WS_MODES,
                          help="Client-certificate policy: " + " | ".join(_WS_MODES))
    p_ws_cfg.add_argument("--dns", action="append", help="DNS SAN for the server cert (repeatable)")
    p_ws_cfg.add_argument("--ip", action="append", help="IP SAN for the server cert (repeatable)")
    p_ws_cfg.add_argument("--confirm-phrase", default="",
                          help="Type 'enable-remote-danger' for a change that opens the console to the network with "
                               "no-auth")
    p_ws_exp = ws_sub.add_parser("expose", help="Enable remote exposure (opt-in)")
    _add_clock_override(p_ws_exp)
    p_ws_exp.add_argument("--cidr", action="append", default=[], help="Allowed source CIDR (repeatable)")
    p_ws_exp.add_argument("--access-mode", "--auth", choices=_WS_MODES,
                          help="Client-certificate policy: " + " | ".join(_WS_MODES))
    p_ws_exp.add_argument("--confirm-phrase", default="",
                          help="Type 'enable-remote' to confirm; 'enable-remote-danger' for public "
                               "0.0.0.0/0, no-auth or plain HTTP")
    p_ws_exp.add_argument("--replace-certificate", action="store_true",
                          help="Consent, without a prompt, to replacing the installed server "
                               "certificate when this host's LAN address is not among its names")
    # Per-stack web-UI reverse proxy exposure (mirrors `expose`'s two-level confirmation).
    p_ws_proxy = ws_sub.add_parser("proxy",
                                   help="Configure a stack's web-UI reverse proxy (intent; run apply)")
    p_ws_proxy.add_argument("stack", metavar="page",
                            help="The web UI to proxy: <stack>@<rid>, or <stack>-<component>@<rid> for a "
                                 "stack's further web UIs (one per radio it runs on)")
    p_ws_proxy.add_argument("--mode", choices=_STACKWEB_MODES,
                            help="local = loopback only; lan = listen, only --cidr passes; "
                                 "public = like lan; --cidr 0.0.0.0/0 admits everyone (needs "
                                 "enable-remote-danger)")
    p_ws_proxy.add_argument("--port", type=int, help="Public listener port (0 = not proxied)")
    p_ws_proxy.add_argument("--scheme", choices=_WS_SCHEMES, help="Public listener scheme")
    p_ws_proxy.add_argument("--access-mode", "--auth", choices=_WS_MODES,
                            help="Client-certificate policy: " + " | ".join(_WS_MODES))
    p_ws_proxy.add_argument("--cidr", action="append", default=[],
                            help="Allowed source CIDR for lan/public mode (repeatable)")
    p_ws_proxy.add_argument("--confirm-phrase", default="",
                            help="'enable-remote' to confirm lan/public; 'enable-remote-danger' for "
                                 "a public range (e.g. --cidr 0.0.0.0/0), a no-auth mode, or an http "
                                 "listener")
    p_ws_cert = ws_sub.add_parser("cert", help="Client (device) certificate lifecycle")
    cert_sub = p_ws_cert.add_subparsers(dest="cert_cmd")
    cert_sub.add_parser("list", help="List client certificates")
    _CERT_HELP = {
        "issue": "Issue a new client certificate + a one-time .p12 passphrase",
        "reissue": "Rotate a client certificate + a new one-time .p12 passphrase",
        "discard-export": "Delete the stored .p12 export for a label (keeps the certificate)",
    }
    for _n in ("issue", "reissue", "discard-export"):
        _pc = cert_sub.add_parser(_n, help=_CERT_HELP[_n])
        _pc.add_argument("label", help="Client certificate label (device name)")
        if _n != "discard-export":                   # deleting an export dates nothing
            _add_clock_override(_pc)
    p_cert_exp = cert_sub.add_parser("export",
                                     help="Write a device's PKCS#12 (.p12) bundle to a file")
    p_cert_exp.add_argument("label", help="Client certificate label to export")
    p_cert_exp.add_argument("path", help="Destination file (created mode 0600; refuses to overwrite)")
    p_cert_exp.add_argument("--force", action="store_true",
                            help="Overwrite an existing destination file")
    p_ws_rev = cert_sub.add_parser("revoke", help="Revoke a client certificate (updates the CRL)")
    p_ws_rev.add_argument("label", help="Client certificate label to revoke")
    _add_clock_override(p_ws_rev)
    p_ws_rev.add_argument("--confirm-label", default="",
                          help="Must equal <label> to confirm revocation")

    return parser


def _units_repair(svc) -> int:
    """`lhpc _units-repair`: the repair while *units-stale* is recorded; exit 1 when it did not finish or its record
    is unreadable or invalid."""
    state, detail = svc.self_update_incomplete()
    if state == "recovery-required":
        print(f"unit repair: not finished: {' '.join(detail.split())}")
        return 1
    if state != "units-stale":
        print("unit repair: nothing to do")
        return 0
    try:
        res = svc.self_update_repair_integration(restart=False)
    except OSError as exc:                                   # one line for an OSError the shared repair does not answer
        print(f"unit repair: not finished: {exc}")
        return 1
    done = " units-stale is cleared — no command is needed for it." if res.ok else ""
    print(f"unit repair: {' '.join(res.summary.split())}{done}")
    return 0 if res.ok else 1


def _hang_up_as_ctrl_c() -> None:
    """A lost terminal (SIGHUP: the SSH session dropped) takes Ctrl-C's way out, so the running step ends with its
    command: an apply run's own cancel, else KeyboardInterrupt. Where the caller ignores SIGHUP (nohup), it stays
    ignored."""
    def hang_up(signum, frame):
        # The shell and the kernel each send one: the second could break off the clean-up that the first one starts.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        abortflag.leave_lost_terminal()                      # so could a print
        ctrl_c = signal.getsignal(signal.SIGINT)
        (ctrl_c if callable(ctrl_c) else signal.default_int_handler)(signum, frame)

    if (threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGHUP) is signal.SIG_DFL):
        signal.signal(signal.SIGHUP, hang_up)


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Fail-closed boundary: a malformed/unreadable stored configuration surfaces as a
    clean typed failure (rc 1) with the offending file left untouched — never a traceback, and never
    a silent fall-through to defaults. Ctrl-C ends with one line and rc 130."""
    from lhpc.core.config import ConfigError, ConfigLockBusy
    from lhpc.core.source_fs import arm_lease_break_handler
    arm_lease_break_handler()
    _hang_up_as_ctrl_c()
    try:
        return _run(argv)
    except ConfigLockBusy as exc:                            # the config lock was refused: no file is malformed
        sys.stderr.write(f"error: {exc}\n")
        return 1
    except ConfigError as exc:
        sys.stderr.write(
            f"error: a stored configuration file is unreadable or malformed — {exc}\n"
            "The broken file was left untouched for inspection; repair it, then retry. A removed file means its defaults: without "
            "config/local.toml the firewall lets SSH in from every address.\n")
        return 1
    except KeyboardInterrupt as cut:
        # Every `finally` below has run by now; the operator needs where to look, not a traceback.
        sys.stderr.write("interrupted — `lhpc status` shows where it stopped\n")
        for note in getattr(cut, "__notes__", ()):           # what the interrupted step could not finish
            sys.stderr.write(note + "\n")
        return 130


# Reject --band everywhere except the meshtastic[@rN] passthrough.
# The instance's radio determines its band.
GONE_BAND = "--band"


def _cmd_meshtastic(target: str, passthrough: list[str]) -> int:
    """`lhpc meshtastic[@rN] <upstream args>` — a thin guarded passthrough to the managed Meshtastic
    CLI, against that instance's node (bare: the one running instance's). Intercepted before the main parser so
    upstream flags (incl. --help) reach it verbatim."""
    from lhpc.core import instances, meshtastic_tool
    from lhpc.core.commands import CommandError, Instance
    from lhpc.core.paths import resolve_paths
    svc = ControllerService()
    running = instances.running_keys(svc, "meshtastic")
    try:
        key, api = meshtastic_tool.instance_api(target, running, passthrough)
    except (ValueError, CommandError) as exc:
        sys.stderr.write(f"ERR  {exc}\n")
        return 2
    inst = Instance(key.partition("@")[2]) if key else None
    return meshtastic_tool.run(
        passthrough,
        runtime_root=resolve_paths().runtime_root,
        stack_running=lambda _sid: bool(key) and key in running,
        local_api=api, key=key,
        confirm=_confirm,
        # Reassert LHPC-owned region/name/GPS after a broad local mutator by re-running the stack's
        # post-start steps in place (no restart). require_all=True escalates the normally-optional
        # node-identity step to gating, so `.ok` PROVES name/short were reasserted too — the wrapper
        # must never report a false success.
        reconverge=lambda: svc.poststart("meshtastic", apply=True, require_all=True, inst=inst).ok,
    )


def _settle_config() -> None:
    """Every `lhpc` process starts in `_run` — each command, the console (`lhpc web --socket`), the
    boot-restore and self-update units — so a config journal a crashed process left behind is
    finished here, once, before anything writes config, and the example beside the settings is refreshed."""
    from lhpc.core import config as _config
    from lhpc.core.paths import resolve_paths
    paths = resolve_paths()
    note = _config.recover_config_journal_at_startup(paths)
    if note:
        sys.stderr.write(f"note: {note}\n")
    _config.write_example(paths)


def _run(argv: list[str] | None = None) -> int:
    _settle_config()
    # `meshtastic` forwards arbitrary upstream argv (including --help/--version and its own flags),
    # so it is intercepted BEFORE the main parser — which would otherwise claim --help or reject
    # unknown upstream options. Everything after `meshtastic` is passed through untouched.
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw and raw[0].partition("@")[0] == "meshtastic":
        return _cmd_meshtastic(raw[0], raw[1:])
    if any(t == GONE_BAND or t.startswith(GONE_BAND + "=") for t in raw):     # in any position
        print(f"ERR   {GONE_BAND} is gone: name the instance, `<stack>@<rid>` "
              "(e.g. lhpc config kiss@r2 …, lhpc rflog daemon@r1); `lhpc hardware` lists the radios")
        return 2
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if extra:
        # argparse consumes a command's trailing positional chunk ONCE, so positionals split around an
        # optional (e.g. `config <stack> --reset <param> <value>`) cannot be back-filled into an
        # already-consumed nargs="*" `rest`; whether it errors is 3.12.x-point-release-dependent. Fold
        # such trailing POSITIONAL tokens back into config's `rest`; anything else is a genuine
        # unrecognized argument returned as an int (never an uncaught SystemExit — main() promises -> int).
        if getattr(args, "command", "") == "config" and all(not t.startswith("-") for t in extra):
            args.rest = list(getattr(args, "rest", []) or []) + list(extra)
        else:
            sys.stderr.write(f"{parser.prog}: error: unrecognized arguments: {' '.join(extra)}\n")
            return 2

    if not args.command:
        parser.print_help()
        return 0

    svc = ControllerService()
    # Interactive CLI: surface each job's log path LIVE (the moment its file is created) so a long,
    # silent build/host-test can be followed from another terminal instead of guessing which file to
    # tail. Service/web/test callers that never set `_progress` get no stray output.
    svc._progress = lambda s: print(s, flush=True)

    if args.command == "list":
        return _render(svc.list_stacks())
    if args.command == "status":
        if args.versions:
            return _render(svc.status_versions())
        return _render(svc.status(args.stack))
    if args.command == "explain":
        return _render(svc.explain(args.stack))
    if args.command == "doctor":
        return _render(svc.doctor())
    if args.command == "deps":
        if getattr(args, "script", False):
            print(svc.deps_script(), end="")          # raw, redirectable: `lhpc deps --script > bootstrap-deps.sh`
            return 0
        return _render(svc.deps_declared())
    if args.command in ("_controller-uninstall-prep", "_uninstall-guard-claim",
                        "_uninstall-guard-release"):
        if getattr(args, "root", ""):
            from pathlib import Path as _Path

            from lhpc.core.paths import Paths as _Paths
            svc = ControllerService(paths=_Paths(runtime_root=_Path(args.root)))
        if args.command == "_controller-uninstall-prep":
            return _render(svc.controller_uninstall_prep())
        if args.command == "_uninstall-guard-claim":
            return _render(svc.controller_uninstall_guard_claim(args.pid, args.nonce, args.start))
        return _render(svc.controller_uninstall_guard_release(args.nonce))
    if args.command == "_webserver-rerender":
        from pathlib import Path as _Path

        from lhpc.core import proxy_rerender
        from lhpc.core.paths import Paths as _Paths
        ok, detail = proxy_rerender.reconcile(
            ControllerService(paths=_Paths(runtime_root=_Path(args.root))))
        print(f"webserver re-render: {detail}")
        return 0 if ok else 1
    if args.command == "_units-repair":
        from pathlib import Path as _Path

        from lhpc.core.paths import PathContainmentError
        from lhpc.core.paths import Paths as _Paths
        svc = ControllerService(paths=_Paths(runtime_root=_Path(args.root)))
        from lhpc.core import reslock
        from lhpc.core.service_base import AdmissionRefused
        done = None                                           # the repair's exit code once it has run
        try:
            if args.lock_fd is not None and reslock.owns(svc._paths, svc.ADMISSION_KEY, args.lock_fd):
                # The shell update's own child: it holds that update's admission through the inherited descriptor
                # and never unlocks it; this thread counts it as held, and the owner record names this process.
                counts = svc._held_counts()
                counts[svc.ADMISSION_KEY] = 1
                try:
                    with reslock.named_owner(svc._paths, svc.ADMISSION_KEY, "unit-repair"):
                        return _units_repair(svc)
                finally:
                    counts.pop(svc.ADMISSION_KEY, None)
            with svc._admission_guard("unit-repair"):         # from the record check through its clear
                done = _units_repair(svc)
            return done
        except (AdmissionRefused, reslock.ResourceBusy) as exc:
            why = exc.message("a task is starting") if isinstance(exc, reslock.ResourceBusy) else str(exc)
            word = "not finished" if getattr(exc, "tag", "") == "lock-failed" else "busy"
            print(f"unit repair: {word}: {' '.join(why.split())}")
            return 1
        except (OSError, PathContainmentError) as exc:       # the lock or its owner record: a full disk, a file
            if done is not None:                              # the repair ran; only letting go of admission failed
                return done
            print(f"unit repair: not finished: {' '.join(str(exc).split())}")
            return 1
    if args.command == "bootstrap":
        return _apply_flow(lambda apply: svc.bootstrap(apply=apply), yes=args.yes)
    if args.command == "install":
        web = getattr(args, "web_result", "") or ""

        def _do_install() -> int:                          # INTERACTIVE CLI path (keeps "Nothing to do.")
            # CHANNEL FIRST: the source dep gate below checks BUILD dependencies (compiler,
            # cmake, dev headers). A binary install uses none of them — blocking it on a
            # toolchain would defeat the entire point of the channel. Its own runtime_deps are
            # checked inside the transaction.
            # Resolve the effective channel ONCE: an explicit --source wins; otherwise the
            # stack's own: Manual with a part on it, else binary where published, else "pinned".
            # NOTE: the all-stacks form (`lhpc install` with no stack) stays on the source
            # channel — one plan covers many stacks, and the binary channel installs one stack
            # at a time. Name a stack to use it.
            _chan = args.source or (manual_pin.start_lane(svc, args.stack) if args.stack else "pinned")
            if _chan == svc.BINARY_CHANNEL and not args.check:
                # `--check` stays a READ-ONLY preview and must never prompt: it falls through
                # to the plan render below (which prints the binary plan without applying).
                last = {}

                def _binary(apply, shown):
                    res = svc.install(args.stack, apply=apply, source=svc.BINARY_CHANNEL, expect_pins=shown.get("pins"))
                    last.update(res.data)
                    return res
                rc = _apply_flow_pins(_binary, yes=args.yes)
                if rc == 0 or last.get("pins_changed"):        # another plan is no failed binary
                    return rc
                # THE settled fallback: ask explicitly, never switch silently. Only for a named
                # stack (the all-stacks form has no binary channel to fail), only when a human is
                # there to answer, and through the same gates as any source install: the
                # system-dependency gate and the plan's own confirmation.
                if args.stack and not args.yes and _confirm("\nBuild from source instead? [y/N] "):
                    if _print_install_dep_gate(svc, args.stack, check=False, source="pinned"):
                        return 1
                    return _apply_flow_pins(lambda apply, shown: svc.install(
                        args.stack, apply=apply, source="pinned", expect_pins=shown.get("pins")), yes=args.yes)
                return rc
            if args.check:
                # Read-only preview: render the plan FIRST (so the bootstrap precondition and adoptions
                # always show), then REPORT the dep gate — it never preempts the plan. Exit nonzero when
                # the plan itself failed, else when the gate blocks (still "not installable").
                rc = _render(svc.install(args.stack, apply=False, source=_chan))
                if _chan == svc.BINARY_CHANNEL:
                    return rc                      # no BUILD deps are needed for a download
                blocked = _print_install_dep_gate(svc, args.stack, check=True, source=_chan)
                return rc if rc != 0 else (1 if blocked else 0)
            if _print_install_dep_gate(svc, args.stack, check=False, source=_chan):
                return 1
            return _apply_flow_pins(lambda apply, shown: svc.install(args.stack, apply=apply, source=_chan, expect_pins=shown.get("pins"),
                                                                     expect_heads=shown.get("warned_heads")), yes=args.yes)
        if not web:
            return _do_install()
        # WEB install: gate on the parent's identity tracking + clear the startup flag, then enter the service
        # APPLY path DIRECTLY (never `_apply_flow`, whose no-op short-circuit would skip apply): even a
        # zero-change install must acquire the authoritative source guard and record admission (mark_running →
        # admitted) before finishing, so a no-op reports admitted+done, never a false "blocked". One terminal
        # result across all exits.
        from lhpc.core import jobresult
        aid = getattr(args, "attempt_id", "") or ""
        if (_g := _web_job_gate(svc, web, f"install-{args.stack}.log", "install", args.stack or "", aid)) is not None:
            return _g
        _wchan = args.source or (manual_pin.start_lane(svc, args.stack) if args.stack else "pinned")
        # The BUILD dep gate applies to source installs only (see _do_install).
        res = None                                         # the dep gate carries no pin refusal
        if _wchan != svc.BINARY_CHANNEL and _print_install_dep_gate(svc, args.stack, check=False, source=_wchan):
            rc = 1                                         # a blocked dep-gate is a real (never-admitted) failure
        else:
            res = svc.install(args.stack, apply=True, source=_wchan, expect_pins=args.expect_pins,
                              on_admit=lambda: jobresult.mark_running(svc.paths, web, aid))
            rc = _render(res)
        jobresult.terminalize(svc.paths, web, aid, "done" if rc == 0 else "failed",
                              detail="" if rc == 0 else "install failed",
                              refusal=jobresult.refusal_from(res))
        return rc
    if args.command == "auto-install":
        import signal as _signal

        from lhpc.core.service_auto_install import _auto_install_abort

        def _run_apply(**kw):
            # Install the cooperative-abort handlers for the apply run only (foreground CLI OR the
            # web-spawned detached driver); the flag is polled by the driver and threaded into
            # build/test. Handlers are restored afterwards so a library caller/test is unaffected.
            _auto_install_abort.reset()          # reset BEFORE install — never after (a signal
            prev = (_signal.getsignal(_signal.SIGTERM), _signal.getsignal(_signal.SIGINT))
            _signal.signal(_signal.SIGTERM, _auto_install_abort.request)   # in between is not erased)
            _signal.signal(_signal.SIGINT, _auto_install_abort.request)
            try:
                return svc.auto_install(apply=True, **kw)
            finally:
                _signal.signal(_signal.SIGTERM, prev[0])
                _signal.signal(_signal.SIGINT, prev[1])

        # RECOVER: acknowledge a crashed/interrupted run and clear ALL its leftover state in one
        # action (reservation + lease + marker), reusing the web console's auto_install_ack UNCHANGED
        # — including its orphan-risk gate: without --confirm-orphan a run whose child's termination
        # was never proven is REFUSED, so a possibly-live process still requires explicit ack.
        if args.recover:
            return _render(svc.auto_install_ack(confirm_orphan=args.confirm_orphan))
        # STATUS: read-only run state + any recovery-required reason (which names the exact command).
        if args.status:
            st = svc.auto_install_status()
            reason = svc.auto_install_recovery_reason()
            details: list[str] = []
            if st is None:
                summary = "auto-install: no run on record."
            elif st.get("unsafe"):
                summary = f"auto-install run state UNREADABLE: {st.get('reason', '')}"
            else:
                summary = "auto-install run: " + str(st.get("state", "?"))
                if st.get("run_id"):
                    details.append(f"  run id: {st['run_id']}")
                if st.get("error"):
                    details.append(f"  {st['error']}")
            next_cmds: list[str] = []
            if reason:
                details.append(f"  recovery required: {reason}")
                next_cmds.append("lhpc auto-install --recover"
                                 + (" --confirm-orphan" if "ORPHAN RISK" in reason else ""))
            from lhpc.core.service_base import ActionResult
            return _render(ActionResult(not reason, summary,
                                        details=details, next_commands=next_cmds))
        # WEB-SPAWNED child: `--run-id` is present -> the driver loads+validates the per-stack plan
        # file (claim-first); NEVER a fall-back to the global flags. This branch runs unattended.
        if args.run_id:
            return _render(_run_apply(run_id=args.run_id, load_plan=True))
        tests = args.tests or args.tx          # tests OFF by default; --tx implies host tests
        # DIRECT CLI (no plan file): the global flags build a uniform per-stack selection inside
        # the driver (tx only on the TX-capable stack).
        plan = svc.auto_install(source=args.source, tests=tests, tx=args.tx,
                               apply=False)
        rc = _render(plan)
        if not plan.ok or plan.data.get("changes", 0) == 0:
            return rc
        if not args.yes and not _confirm(
                "\nRun the full install/build"
                + ("/test" if tests else "")
                + (" + TX test (REAL RF — dummy loads!)" if args.tx else "")
                + " sequence for ALL stacks? [y/N] "):
            print("Aborted.")
            return 0
        return _render(_run_apply(source=args.source, tests=tests, tx=args.tx))
    if args.command == "backup":
        password = _ask_password(args.password, args.password_file, twice=True)
        if password is False:
            return 1
        return _render(svc.secrets_backup(args.file, password=password))
    if args.command == "restore":
        password = _ask_password(_restore_asks(args.file), args.password_file, twice=False)
        if password is False:
            return 1
        only = args.only == "pki"
        if args.overwrite and sys.stdin.isatty():
            plan = svc.secrets_restore(args.file, only_pki=only, password=password)   # the plan only
            if _render(plan) != 0:
                return 1
            try:
                word = input("\nType overwrite to replace the targets listed above: ")
            except (EOFError, OSError):
                word = ""
            if word.strip() != "overwrite":
                print("Aborted; no target was changed.")
                return 0
            return _render(svc.secrets_restore(args.file, only_pki=only, choice="overwrite",
                                               expected_plan=plan.data["plan"], password=password))
        choice = "overwrite" if args.overwrite else ("yes" if args.yes else "")
        return _render(svc.secrets_restore(args.file, only_pki=only, choice=choice, password=password))
    if args.command == "hmac":
        sid = args.stack or svc.hmac_default_stack()
        if not sid or not svc.hmac_applies(sid):
            print(f"HMAC password does not apply to '{args.stack or sid or 'any stack'}'.")
            return 1
        if args.action == "status":
            print(f"HMAC password: {'enabled' if svc.hmac_status(sid) else 'disabled'} ({sid})")
            return 0
        if args.action in ("abort", "recover"):
            st = svc.hmac_apply_status()
            run_id = st.get("run_id", "") if (st and not st.get("unsafe")) else ""
            r = (svc.hmac_apply_abort(sid, run_id) if args.action == "abort"
                 else svc.hmac_apply_recover(sid, run_id))
            print(r.summary)
            return 0 if r.ok else 1
        # The same refusal the apply gives (hmac_apply_cli), BEFORE the preview: a binary install
        # cannot run any of these, so the preview must not offer a command that will be refused.
        if (_blk := svc.hmac_binary_block(sid)):
            print(_blk + ".")
            return 1
        if not args.yes:
            print(f"'{args.action}' rebuilds the MeshCom firmware and restarts the link "
                  "(several minutes; the link is down until it finishes).")
            if args.action == "disable":
                print("It REMOVES client authentication (anyone in range can inject).")
                print(f"Re-run to apply:  lhpc hmac disable {sid} --yes "
                      f"--confirm-phrase {_HMAC_DISABLE_CONFIRM}")
                return 0
            if args.action == "renew":
                print("It rotates the shared secret — every client must be re-provisioned.")
            print(f"Re-run to apply:  lhpc hmac {args.action} {sid} --yes")
            return 0
        # `disable` needs the typed phrase too; the service refuses without it (bare --yes is not enough).
        confirm = args.confirm_phrase == _HMAC_DISABLE_CONFIRM
        return svc.hmac_apply_cli(sid, args.action, emit=print, confirm=confirm)
    if args.command == "_network-finalize":
        # Detached Wi-Fi connect helper: activation + lease + console CIDR. Its stdout goes
        # to logs/network-connect.log; the outcome lands in state/network-outcome.json.
        rc = svc.network_finalize(uuid=args.uuid, op_id=args.op_id, delay=args.delay)
        print(f"[network-finalize] done rc={rc}")
        return rc
    if args.command == "_stack-start":
        # Detached web Start/Restart runner (stdout/stderr stream to logs/web-<op>-<target>[-<rid>].log).
        # GATE FIRST: the parent must have identity-tracked THIS attempt before this job runs anything; an
        # untracked child exits without touching the box. The start/restart itself is the ordinary
        # locked operation; the hook marks the attempt RUNNING under the operation's locks, before the
        # start (for a restart: before the stop) — a superseded attempt cancels there. A first-start save and,
        # for a Connect, the join intent (a failed start drops it) may come before it.
        from lhpc.core import instances, jobresult, reticulum_members
        from lhpc.core.outcomes import manual_required_only
        from lhpc.core.services import ActionResult as _AR
        op = "restart" if args.restart else "start"
        web, aid = args.web_result or "", args.attempt_id or ""
        _bound = f"web-{op}-{args.target}" + (f"-{args.radio}" if args.radio else "") + ".log"
        if (_g := _web_job_gate(svc, web, _bound, op, args.target, aid)) is not None:
            return _g

        inst = None
        if args.radio:
            from lhpc.core import radio_start
            if (svc.stack_of(args.target) or args.target) == (svc.stack_of(svc.DAEMON_ID) or "daemon"):
                inst, _band, why = radio_start.daemon_radio(svc, args.radio)
            else:                                   # a listed copy's start/restart from its card or marker
                inst, why = instances.copy_of(svc, svc.stack_of(args.target) or args.target, args.radio)
            if why or inst is None:
                print(f"web {op}: {why or 'no such copy'}", flush=True)    # the job log (spawn_start_job), before its end
                jobresult.terminalize(svc.paths, web, aid, "failed", detail=(why or "no such copy")[:400])
                return 1

        if args.join:                               # Connect: the intent first (`lhpc stack start ... --join`)
            saved_before = instances.member_of(svc, args.target, commands.own_rid(inst))
            ok, why = reticulum_members.save_join(svc, args.target, inst)
            if not ok:
                why = f"Cannot connect {args.target}@{args.radio}: {why}"
                print(why, flush=True)
                jobresult.terminalize(svc.paths, web, aid, "failed", detail=why[:400])
                return 1

        def _admitted():
            # the web and this job hash the same instance's plan
            if args.plan_hash is not None and args.plan_hash != instances.plan_hash(svc, op, args.target, inst):
                return _AR(False, f"Cannot {op} '{args.target}': the plan changed since it was confirmed — check it "
                                  "and confirm again (nothing was run).")
            if jobresult.mark_running(svc.paths, web, aid):
                return None
            return _AR(False, f"Cannot {op} '{args.target}': this web attempt was "
                              "superseded — nothing was changed.")
        if op == "start":
            res = svc.start(args.target, apply=True, stop_owners=args.stop_owners,
                            _before_start_locked=_admitted, inst=inst)
        else:
            res = svc.restart(args.target, apply=True, stop_owners=args.stop_owners,
                              cascade=args.cascade,
                              _before_restart_locked=_admitted, inst=inst)
        rc = _render(res)
        ok = res.ok or manual_required_only(res.results)
        if args.join and not ok:
            reticulum_members.drop_join(svc, inst, saved_before)       # clean up a failed Connect
        notes = svc.start_notes(res)
        detail = " ".join([res.summary, *notes]).strip()
        jobresult.terminalize(svc.paths, web, aid, "done" if ok else "failed", detail=detail[:400])
        return 0 if ok else (rc or 1)
    if args.command == "_hmac-apply":
        # Detached driver: stdout/stderr are captured to the run log by spawn_job, so `print`
        # streams into the live log window. Never prints the secret (the step runner redacts).
        # GATE FIRST — prove the parent identity-tracked us BEFORE touching anything. During the gate
        # SIGTERM/SIGINT keep their DEFAULT action, so an untracked (orphan) driver the parent SIGTERMs
        # dies cleanly, having mutated nothing.
        if svc._hmac_verify_tracked(args.stack, args.run_id, emit=print) != 0:
            return 1
        # Verified tracked: only NOW install COOPERATIVE cancellation (the handler does ONLY a plain flag
        # assignment; the runner polls it and terminates the build via its local session token, and THIS
        # driver then writes the truthful terminal marker).
        from lhpc.core.service_hmac import _hmac_abort
        _hmac_abort.reset()                  # reset BEFORE install — a fresh run is never pre-aborted,
        signal.signal(signal.SIGTERM, _hmac_abort.request)   # and a signal after install isn't erased
        signal.signal(signal.SIGINT, _hmac_abort.request)
        return svc._hmac_run_steps(args.stack, args.action, args.run_id, emit=print)
    if args.command == "help":
        if not args.topic:
            print("Topics: " + ", ".join(_TOPICS))
            print("Usage: lhpc help <topic>")
            return 0
        text = _TOPICS.get(args.topic)
        if text is None:
            print(f"Unknown topic '{args.topic}'. Topics: {', '.join(_TOPICS)}")
            return 1
        print(text)
        return 0

    if args.command == "stack":
        if args.stack_action in ("start", "stop", "restart", "poststart"):
            from dataclasses import replace

            from lhpc.core import instances
            from lhpc.core.outcomes import manual_required_only
            if getattr(args, "radio", ""):                # `daemon --radio rN` is daemon@rN
                if args.stack not in (svc.DAEMON_ID, svc.stack_of(svc.DAEMON_ID) or "daemon"):
                    print("ERR   --radio applies to the daemon only: daemon@RID", file=sys.stderr)
                    return 2
                args.stack = f"{args.stack}@{args.radio}"
            # `<stack>@<rid>` by instances.parse_target (as kill's refusal); the instance names its band, the
            # daemon's too.
            sid, inst, _band, why = instances.parse_target(svc, args.stack, args.stack_action)
            if why and not (inst is not None and args.stack_action == "stop"):   # a stop still reaches the instance
                print(f"ERR   {why}", file=sys.stderr)
                return 2 if instances.lacks_rid(svc, args.stack, args.stack_action) else 1

            def _run(a, stop_owners=False):
                res = svc.run_action(args.stack_action, sid, apply=a, stop_owners=stop_owners, inst=inst)
                # An interactive MAIN component (chat) whose command was presented is the
                # expected outcome of a start or restart, not a failure: show it as success, as the
                # web job does. `ok` stays strict in the core (nothing is verified running).
                if (a and args.stack_action in ("start", "restart") and not res.ok
                        and manual_required_only(res.results)):
                    return replace(res, ok=True)
                return res
            if args.stack_action == "start":
                from lhpc.core import reticulum_members
                join = getattr(args, "join", False)
                saved_before = instances.member_of(svc, sid, commands.own_rid(inst)) if join else ""
                try:
                    if join:
                        ok, msg = reticulum_members.save_join(svc, sid, inst)      # the intent, then the start joins
                        if not ok:
                            print(f"ERR   {msg}", file=sys.stderr)
                            return 1
                    return _start_flow(_run, args.stack, yes=args.yes, stop_cmds=svc.owner_stop_commands,
                                       stop_labels=svc.owner_stops, join=join)
                finally:
                    if join:                       # clean up a declined, interrupted or failed Connect
                        reticulum_members.drop_join(svc, inst, saved_before)
            return _apply_flow(_run, yes=args.yes)
        # Not through argparse's --help action: it calls sys.exit(0), so `lhpc stack || handle_error` would pass.
        # Every sibling (config, logs, build, daemon, ...) exits 2 on a missing argument; match them.
        print("usage: lhpc stack <action> <stack>@<rid> [--yes]\n"
              "lhpc stack: an action is required (start|stop|restart|poststart)",
              file=sys.stderr)
        return 2
    if args.command == "kill":
        from lhpc.core import instances
        from lhpc.core import kill as _kill
        if "@" not in args.target:                       # a kill names its instance (parse_target's refusal)
            print(f"ERR   {instances.parse_target(svc, args.target, 'kill')[3]}", file=sys.stderr)
            return 2 if instances.lacks_rid(svc, args.target, "kill") else 1
        return _apply_flow(lambda a: _kill.kill(svc, args.target, args.component, apply=a),
                           yes=args.yes)
    if args.command == "config":
        return _cmd_config(svc, args)
    if args.command == "pin":
        return _cmd_pin(svc, args)
    if args.command == "autostart":
        if args.run_service:
            refused = _unit_plumbing_refusal(
                "autostart --run-service", "lhpc-boot-restore.service",
                "`lhpc autostart` (its state) or `systemctl --user restart lhpc-boot-restore.service`")
            if refused is not None:
                return refused
            if args.switch is not None:
                print("ERR   --run-service takes no arguments (unit plumbing).")
                return 2
            res = svc.boot_restore_run()
            rc = _render(res)
            # Driver-completed runs exit 0 even with failed stacks (unit stays active);
            # only integrity failures propagate nonzero.
            return 0 if res.data.get("driver_completed") else (rc or 1)
        if args.switch is not None:
            return _render(svc.set_boot_restore(args.switch == "on"))
        enabled, reason = svc.boot_restore_enabled()
        state = "ON" if enabled else f"OFF ({reason})" if reason else "OFF"
        print(f"OK    Boot auto-restore: {state}")
        st = svc.boot_restore_status()
        if st is None:
            print("  last result: (none)")
        elif st["state"] == "blocked":
            # LIVE condition, not a stored result — showing an older result here would hide
            # why nothing restored this boot.
            print(f"  restore BLOCKED: {st.get('reason', '')}")
        else:
            when = st.get("finished_at")
            import datetime as _dt
            ts = (_dt.datetime.fromtimestamp(when).strftime(" @ %Y-%m-%d %H:%M:%S")  # noqa: DTZ006
                  if isinstance(when, (int, float)) else "")
            c = st.get("counts", {})
            print(f"  last result: {st['state']}{ts} — "
                  f"{c.get('succeeded', 0)} restored, {c.get('failed', 0)} failed, "
                  f"{c.get('cancelled', 0)} cancelled, {c.get('pending', 0)} pending, "
                  f"{len(st.get('skipped', ()))} skipped")
            for line in st.get("skipped", ()):
                print(f"  {line}")
            if st.get("reason"):
                print(f"  reason: {st['reason']}")
            if st["state"] == "truncated":
                print("  remainder restorable:  systemctl --user restart lhpc-boot-restore")
            if c.get("failed"):
                print("  failed stacks are NOT retried — restart them with:  lhpc stack start <stack>@<rid>")
        return 0
    if args.command == "hardware":
        if args.setup in ("remove", "detect") or args.rid:
            if (args.setup not in ("remove", "detect") or not args.rid or args.high_power or args.ocp
                    or (args.setup == "detect" and args.hw_confirm_phrase)):
                print("ERR   usage: lhpc hardware remove <rid> [--confirm-phrase remove-<rid>] | lhpc hardware detect <rid>")
                return 2
            if args.setup == "detect":                       # the chip of one listed radio
                from lhpc.core.radio_detect import run as detect
                from lhpc.core.services import ActionResult as _AR
                found = detect.detect_radio(svc, args.rid)
                return _render(_AR(found.outcome == "found", found.line))
            from lhpc.core import radio_start
            return _render(radio_start.remove_radio(svc, args.rid, args.hw_confirm_phrase))
        if args.high_power:
            if args.setup:
                print("ERR   --high-power and a hardware setup are separate settings — one at a time")
                return 2
            if args.ocp:
                print("ERR   --high-power and --ocp are separate settings — one at a time")
                return 2
            return _render(svc.set_high_power(args.high_power[0], args.high_power[1]))
        if args.ocp:
            if args.setup:
                print("ERR   --ocp and a hardware setup are separate settings — one at a time")
                return 2
            return _render(svc.set_ocp(args.ocp[0], args.ocp[1]))
        return _render(svc.set_hardware_setup(args.setup))
    if args.command == "gps":
        if args.monitor or args.sats:
            if args.sats and not args.monitor:
                print("ERR   --sats needs --monitor")
                return 2
            stray = [n for n, v in (("--source", args.source), ("--host", args.host),
                                     ("--port", args.port), ("--device", args.device),
                                     ("--baud", args.nmea_baud), ("--lat", args.fixed_lat),
                                     ("--lon", args.fixed_lon), ("--alt", args.fixed_alt))
                     if v is not None]
            if stray:
                print("ERR   --monitor is read-only and takes no setting flags "
                      f"(remove: {', '.join(stray)})")
                return 2
            return _render_gps_monitor(svc.gps_monitor(), args.sats)
        fields = {k: v for k, v in (
            ("source", args.source), ("host", args.host), ("port", args.port),
            ("device", args.device), ("nmea_baud", args.nmea_baud),
            ("fixed_lat", args.fixed_lat), ("fixed_lon", args.fixed_lon),
            ("fixed_alt", args.fixed_alt)) if v is not None}
        return _render(svc.set_gps(**fields))
    if args.command == "_gps-bridge":
        from lhpc.core import gps_bridge as _gpsb
        return _gpsb.run(args.consumer, svc.paths, state=args.state)
    if args.command == "network":
        if args.without_login and args.open is None:
            print("--without-login goes with --open.")
            return 2
        if args.ap_cidr is not None:
            return _render(svc.network_set_ap_cidr(args.ap_cidr, args.confirm_phrase))
        if args.open is not None:
            return _network_open(svc, args.open, args.yes, args.without_login)
        if args.look:
            return _network_look(svc, args.yes)
        return _network_ap(svc, args.ap, args.yes) if args.ap else _network_status(svc)
    if args.command == "firewall":
        import json as _json

        from lhpc.core import firewall as _fw_mod
        from lhpc.core import firewall_auto as _fw_auto
        from lhpc.core import open_ports as _fw_op
        # POLICY settings first: the same fields the console's firewall panel writes, with the
        # SAME semantics — an omitted flag leaves the value alone, a given list REPLACES it, and
        # an empty string clears it (the panel's blank field). `firewall_configure` validates,
        # re-renders the scripts and persists under one lock, then asks the root helper to apply.
        _fw_set = {k: getattr(args, k, None) for k in
                   ("mode", "ap", "ap_interface", "ap_cidr", "allow_endpoints")}
        close_ssh = getattr(args, "confirm_phrase", "") == _fw_op.SSH_CLOSE_CONFIRM
        if args.fw_cmd:
            if args.recommended or args.script or args.reset_script or any(v is not None for v in _fw_set.values()):
                print(f"{args.fw_cmd} takes no other firewall flag — run them one after the other.")
                return 2
            if args.fw_cmd == "open-port":
                return _cmd_open_port(svc, args)
            rc = _render(_ssh_confirm(svc.firewall_configure(
                enabled=args.fw_cmd == "on", confirm_close_ssh=close_ssh), f"lhpc firewall {args.fw_cmd}"))
            if not rc and args.fw_cmd == "off" and svc.firewall_status()["reason"] == "off":
                print(_fw_auto.OFF_NOTE)
            return rc
        if args.recommended or any(v is not None for v in _fw_set.values()):
            if args.recommended and any(v is not None for v in _fw_set.values()):
                print("--recommended resets every firewall setting — do not combine it with the "
                      "individual flags.")
                return 2
            def _split(v):                      # accepts "22,2222" or "22 2222"; "" clears
                return None if v is None else [x for x in v.replace(",", " ").split() if x]
            r = svc.firewall_configure(
                recommended=args.recommended, confirm_close_ssh=close_ssh,
                mode=args.mode,
                allow_endpoints=_split(args.allow_endpoints),
                ap_enabled=(None if args.ap is None else args.ap == "on"),
                ap_interface=args.ap_interface,
                ap_cidr=args.ap_cidr)
            rc = _render(_ssh_confirm(r, f"lhpc {shlex.join(raw)}"))
            if rc or not (args.script or args.reset_script):
                return rc
        if args.script or args.reset_script:
            # An EXPLICIT operator request also WRITES the canonical scripts (firewall_render), so a
            # CLI-only operator can create the firewall-apply.sh that the status output tells them
            # to run.
            _r = svc.firewall_render()
            if args.script:
                print(_fw_mod.render_apply_script(_json.dumps(svc.firewall_candidate(),
                                                              sort_keys=True)), end="")
            else:
                print(_fw_mod.render_reset_script(), end="")
            if not _r.ok:                          # the next command would run the old script
                print(f"ERR {_r.summary}", file=sys.stderr)
                return 1
            return 0
        st = svc.firewall_status()
        print(f"OK    {st['line']}")
        view = svc.firewall_settings_view(st)
        print(f"  mode: {view['mode']}  installed: {st['installed']}")
        print(f"  Config {'ok' if st['config_ok'] else 'pending'} · "
              f"Boot {'ok' if st['boot_ok'] else 'off'} · "
              f"Live {'verified' if st['live_ok'] else 'unverified'}")
        print(f"  {view['auto_line']}")
        for line in view["port_conflicts"]:
            print(f"WARN  {line}")
        if st["foreign"]:
            print(f"  foreign firewall tables present: {', '.join(st['foreign'])} "
                  f"(an lhpc allow does not guarantee reachability — a foreign chain may drop)")
        if not st["live_ok"]:
            paths = svc._fw_script_paths()     # paths only — `status` must not write files
            import os as _os
            if not _os.path.exists(paths["firewall-apply.sh"]):
                print("\nThe apply script has not been rendered yet — create it with:"
                      "\n  lhpc firewall --script | less        # writes it and shows what it does")
            note = svc.firewall_reapply_notice(st)
            if note:
                print(f"\n{note['text']}")
        if view["auto_cmd"]:                    # the command wherever the advice asks for it, Live verified or not
            print("\nApply:\n  " + "\n  ".join(svc._fw_apply_lines()))
        if svc.webserver_apply_pending():
            # The Webserver Apply the firewall gate deferred (the console's Firewall panel shows the
            # same box). Only the RUNNING console's watchdog completes it, so say so — and keep
            # `Next:` to the bare command, as every other `Next:` in this CLI.
            print("\nA Webserver Apply is still waiting for this firewall step — once the firewall "
                  "is verified,\nthe running console completes it automatically. To finish it now:"
                  "\n\nNext:\n  lhpc webserver apply")
        ap_gap = svc.ap_firewall_gap()
        if ap_gap:
            print(f"\nWARN  {ap_gap['line']}")
            if ap_gap["commands"]:
                print(f"\nTo {'keep the AP rules' if ap_gap['live'] else 'make the AP usable'}:\n  "
                      + "\n  ".join(ap_gap["commands"]))
        return 0
    if args.command == "build":
        if not args.web_result:
            return _apply_flow(lambda a: svc.build(args.target, apply=a), yes=args.yes)
        # The console's job: the three gates, then the service APPLY path directly (never `_apply_flow`,
        # so nothing is printed before the build's step), one terminal result across all exits.
        from lhpc.core import jobresult
        web, aid = args.web_result, args.attempt_id or ""
        if (_g := _web_job_gate(svc, web, f"build-{args.target}.log", "build", args.target, aid)) is not None:
            return _g
        res = svc.build(args.target, apply=True, on_admit=lambda: jobresult.mark_running(svc.paths, web, aid))
        rc = _render(res)
        # No detail: a failed build's banner names its log, which holds the cause (service_maintenance).
        jobresult.terminalize(svc.paths, web, aid, "done" if rc == 0 else "failed", refusal=jobresult.refusal_from(res))
        return rc
    if args.command == "logs":
        return _render(svc.logs(args.target, lines=args.lines))
    if args.command == "rflog":
        return _cmd_rflog(svc, args)
    if args.command == "daemon":
        from lhpc.core import radio_start, rflog
        rid = args.rid                          # a radio's daemon, never a band
        _inst, band, why = radio_start.daemon_radio(svc, rid)
        if why:
            print("ERR   lhpc daemon takes a radio id, not a band: lhpc daemon <rid> (lhpc hardware "
                  "lists them)" if known_bands.is_known(rid) else f"ERR   {why}")
            return 2
        if args.set_kv:
            key, _, value = args.set_kv.partition("=")
            return _apply_flow(lambda a: svc.daemon_set(rid, key, value, apply=a), yes=args.yes)
        if args.feed:
            feed = svc.daemon_feed(band, rid=rid)
            print("\n".join(feed) if feed else "(no recent RX/TX activity)")
            return 0
        # An operator ran `lhpc daemon <rid>` by hand, ONCE: a deliberate request to measure the channel, so this
        # runs a real CAD scan when the daemon answers (the CLI's only one).
        _dview = svc.daemon_view(band, rid=rid)
        return _render_daemon(_dview, svc.daemon_channel_scan(band, rid=rid) if _dview.reachable else {},
                              start=f"daemon@{rid}", last_rx=rflog.last_rx(svc, rid, _dview.stats))
    if args.command == "update":
        if getattr(args, "upstream", False):
            return _apply_flow(lambda a: svc.graywolf_upstream_update(args.target, apply=a),
                               yes=args.yes)
        # An unspecified selector follows the installed lane (`stack_lane`: binary while binary-installed, else the
        # selector the sources were installed from).
        _usrc = args.source or svc.stack_lane(args.target or "")
        # A source update builds, so it takes install's BUILD dep gate first, for each stack it updates from source (a
        # bare update: the installed ones); the binary lane downloads and is not gated.
        _gate = [args.target] if args.target else [s.id for s in svc.stacks() if svc.is_installed(s.id)]
        _gate = [s for s in _gate if (args.source or svc.stack_lane(s)) != svc.BINARY_CHANNEL]
        if _gate and _print_install_dep_gate(svc, args.target, action="update", ids=_gate, source=args.source):
            return 1
        return _apply_flow_pins(lambda a, shown: svc.update(args.target, apply=a, source=_usrc, expect_pins=shown.get("pins"),
                                                              expect_heads=shown.get("warned_heads")),
                                yes=args.yes)
    if args.command == "uninstall":
        return _apply_flow(lambda a: svc.uninstall(args.target, apply=a), yes=args.yes)
    if args.command == "clean":
        # DESTRUCTIVE: both --purge AND (--yes or interactive confirm) are required.
        return _apply_flow(lambda a: svc.clean(args.target, apply=a, purge=args.purge),
                           yes=args.yes)
    if args.command == "test":
        return _apply_flow(
            lambda a: svc.test(args.target, tx=args.tx, apply=a),
            yes=args.yes)
    if args.command == "source-check":
        res = svc.source_check(args.target)
        if args.json:
            import json as _json
            print(_json.dumps({"ok": res.ok, "summary": res.summary, "data": res.data}))
            return 0 if res.ok else 1
        return _render(res)
    if args.command == "self-update":
        if args.run_service:
            # Unit plumbing (non-interactive) — mode is read from the claimed request marker.
            refused = _unit_plumbing_refusal("self-update --run-service", "lhpc-selfupdate.service",
                                             "`lhpc self-update --apply`")
            if refused is not None:
                return refused
            from lhpc.core import selfupdate as _su
            with _su.helper_budget():               # every step clipped under the unit's TimeoutStartSec
                return _render(svc.self_update_run_service())
        if args.repair_integration:
            return _render(svc.self_update_repair_integration())
        if args.recover_request:
            return _render(svc.self_update_recover_request())
        if not args.apply and not args.overwrite:
            return _render(svc.self_update_check())          # explicit upstream check + status
        _su_prompt = (
            "This RESETS lhpc to the upstream version and DISCARDS local changes in the checkout. "
            "If the web console is running it will be STOPPED, updated, and STARTED again "
            "automatically. Proceed? [y/N] "
            if args.overwrite else
            "This fast-forwards lhpc to the upstream version. If the web console is running it "
            "will be STOPPED, updated, and STARTED again automatically. Proceed? [y/N] ")
        if not args.yes and not _confirm(_su_prompt):
            print("Aborted.")
            return 0
        return _render(svc.self_update_apply_operator(force=args.overwrite))
    if args.command == "web":
        from lhpc.adapters.web.app import run_server

        return run_server(host=args.host, port=args.port, socket=args.socket)

    if args.command == "webserver":
        import secrets as _secrets
        if getattr(args, "run_restart_service", False):
            refused = _unit_plumbing_refusal("webserver --run-restart-service",
                                             "lhpc-nginx-restart.service", "`lhpc webserver apply`")
            if refused is not None:
                return refused
            return _render(svc.webserver_run_restart_service())
        if getattr(args, "firewall_boot_gate", False):
            refused = _unit_plumbing_refusal("webserver --firewall-boot-gate", "lhpc-nginx.service",
                                             "`systemctl --user restart lhpc-nginx.service`")
            if refused is not None:
                return refused
            # nginx ExecStartPre hook. Exit 0 when nginx may start (firewall verified, or the
            # config was made safely loopback-only); NON-ZERO fails ExecStartPre so nginx does
            # NOT start when the loopback fallback could not be established (never bind the
            # promoted remote config ahead of a verified firewall).
            r = svc.firewall_boot_gate()
            _render(r)
            # After the gate, never deciding its exit code: an update that left units-stale starts the unit repair.
            print(svc.self_update_start_repair())
            return 0 if r.ok else 1
        cmd = getattr(args, "ws_cmd", None)
        if cmd == "status":
            d = svc.webserver_monitor().data
            des = d["desired"]
            print("OK    webserver (cached status; no live probing)")
            print(f"  bind {des['bind']}:{des['port']}  mode {des['access_mode']}  "
                  f"remote_exposed {des['remote_exposed']}")
            print(f"  allowed CIDRs: {', '.join(des['allowed_cidrs']) or '(none)'}")
            eff = d.get("effective", {})
            print(f"  effective: remote_listener={eff.get('remote_listener')}  "
                  f"last_verified={d.get('last_verified')}")
            sc = (d.get("pki") or {}).get("server_cert") or {}
            if sc.get("expiry_text"):
                print(f"  server certificate: {sc['expiry_text']}")
            for dep in d.get("system_deps", []):
                extra = "" if dep["status"] == "present" else f"  -> {dep['install']}"
                print(f"  system dep {dep['name']}: {dep['status']}{extra}")
            for w in d.get("warnings", []):
                print(f"  [{w['level']}] {w['text']}")
            return 0
        if cmd == "verify":
            return _render(svc.webserver_verify())
        if cmd == "apply":
            return _render(svc.webserver_apply())
        if cmd == "start-service":
            return _render(svc.webserver_start_service())
        if cmd == "init":
            # init takes no --accept-unverified-clock: it is not clock-gated, and under an
            # unverified clock it uses the fixed provisional window rather than dating from it.
            return _render(svc.webserver_init(
                dns_sans=args.dns or None, ip_sans=args.ip or None,
                confirm=args.confirm_recreate))
        if cmd == "configure":
            fields = {k: v for k, v in (
                ("bind", args.bind), ("port", args.port), ("access_mode", args.access_mode),
                ("dns_sans", args.dns), ("ip_sans", args.ip)) if v is not None}
            confirmed = args.confirm_phrase.strip() == "enable-remote-danger"
            return _render(svc.webserver_configure(confirm_public=confirmed, **fields))
        if cmd == "expose":
            phrase = (args.confirm_phrase or "").strip()
            kw = {"access_mode": args.access_mode,
                  "confirm": phrase in ("enable-remote", "enable-remote-danger"),
                  "confirm_public": (phrase == "enable-remote-danger"),
                  "accept_unverified": getattr(args, "accept_unverified_clock", False)}
            r = svc.webserver_expose(args.cidr, replace_certificate=args.replace_certificate, **kw)
            if r.data.get("reason") != "certificate-replacement":
                return _render(r)
            # The installed certificate would be REPLACED: nothing was written. The consent is bound
            # to the shown replacement's digest, checked again under the PKI lock. Printed without the
            # OK/ERR label: it is a question, not a failure.
            print(r.summary)
            for line in r.details:
                print(line)
            if not sys.stdin.isatty():
                print("\nNot on a terminal: nothing was written. To replace the certificate, run the "
                      "same command with --replace-certificate.")
                return 2
            if not _confirm("\nReplace the server certificate? [y/N] "):
                print("Aborted.")
                return 0
            return _render(svc.webserver_expose(
                args.cidr, replace_digest=r.data["replacement"]["digest"], **kw))
        if cmd == "proxy":
            phrase = (args.confirm_phrase or "").strip()
            return _render(svc.stack_web_configure(
                args.stack, mode=args.mode, port=args.port, scheme=args.scheme,
                access_mode=args.access_mode, cidrs=(args.cidr or None),
                confirm=phrase in ("enable-remote", "enable-remote-danger"),
                confirm_public=(phrase == "enable-remote-danger")))
        if cmd == "disable-remote":
            return _render(svc.webserver_disable_remote())
        if cmd == "reset-defaults":
            return _render(svc.webserver_reset_defaults())
        if cmd == "tls-renew":
            return _render(svc.webserver_tls_renew(
                getattr(args, "accept_unverified_clock", False)))
        if cmd == "logs":
            path, ls = svc.webserver_log_tail("access" if args.access else "error", args.lines)
            print(path or "(no log file yet)")
            for line in ls:
                print(line)
            if not ls:
                print("(no output yet)")
            return 0
        if cmd == "cert":
            cc = getattr(args, "cert_cmd", None)
            if cc == "list":
                certs = svc.webserver_cert_list().data["certs"]
                if not certs:
                    print("  (no client certificates)")
                for c in certs:
                    mark = f"  {c['expiry_mark']}" if c.get("expiry_mark") else ""
                    print(f"  {c.get('state', '?'):8} {c.get('label', '?'):16} "
                          f"{c.get('serial', '')[:16]}  exp {c.get('not_after', '')}{mark}")
                return 0
            if cc in ("issue", "reissue"):
                pw = _secrets.token_urlsafe(18)   # one-time; shown once, never persisted/logged
                fn = svc.webserver_cert_issue if cc == "issue" else svc.webserver_cert_reissue
                res = fn(args.label, pw,
                         getattr(args, "accept_unverified_clock", False))
                if res.ok or res.data.get("bundle_created"):
                    # A reissue whose proxy reload failed is a partial failure, but its bundle
                    # exists: the one-time passphrase must still be shown.
                    print(f"{'OK ' if res.ok else 'ERR'}   {res.summary}")
                    for line in res.details:
                        print(f"  {line}")
                    print("\n  ONE-TIME bundle passphrase (not stored — record it now):"
                          f"\n    {pw}")
                    for cmd in res.next_commands:
                        print(f"  next: {cmd}")
                    return 0 if res.ok else 1
                return _render(res)
            if cc == "revoke":
                if (args.confirm_label or "").strip() != args.label:
                    print(f"ERR   revocation refused — pass --confirm-label {args.label} "
                          "to confirm revoking this exact certificate")
                    return 1
                return _render(svc.webserver_cert_revoke(
                    args.label, getattr(args, "accept_unverified_clock", False)))
            if cc in ("discard-export", "export"):
                from lhpc.core import validators as _v
                try:
                    _v.path_component(args.label, field="cert label")
                except _v.ValidationError as exc:
                    print(f"ERR   {exc}")
                    return 1
            if cc == "discard-export":
                return _render(svc.webserver_cert_discard_export(args.label))
            if cc == "export":
                import os as _os
                data = svc.webserver_cert_export_bytes(args.label)
                if not data:
                    print(f"ERR   no export bundle for '{args.label}' — issue or reissue it first")
                    return 1
                flags = _os.O_WRONLY | _os.O_CREAT | (_os.O_TRUNC if args.force else _os.O_EXCL)
                try:
                    fd = _os.open(args.path, flags, 0o600)
                except FileExistsError:
                    print(f"ERR   refusing to overwrite existing '{args.path}' — pass --force")
                    return 1
                except OSError as exc:
                    print(f"ERR   could not write '{args.path}': {exc}")
                    return 1
                # Enforce 0600 even when overwriting (O_CREAT mode applies only on creation), and
                # never echo the bundle bytes/passphrase — only the path + size.
                _os.fchmod(fd, 0o600)
                with _os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                print(f"OK    wrote {len(data)} bytes to {args.path} (mode 0600)")
                return 0
        # Lowercase "usage:" and stderr — argparse's shape, so every lhpc usage error
        # reads and redirects the same way.
        print("usage: lhpc webserver {status|verify|init|configure|expose|proxy|"
              "apply|start-service|disable-remote|reset-defaults|tls-renew|logs|cert ...}", file=sys.stderr)
        return 2

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
