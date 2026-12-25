"""The host-listener inventory: the TCP ports this LHPC would listen on, with their owners.

Three kinds of owner:
- each stack component's TCP listener endpoint that is not external, at its configured port (the endpoint's firewall
  `port_param`, saved or default) or its address' port;
- the console's port;
- each stack web page's saved nginx port.

A save that would put two owners on one port, or a port outside 1024..65535, is refused at save: a stack port
param by `param_conflicts`, a stack web page by `webserver.plan_stack_exposure` (with `owner_map`). A `{port:B}`
endpoint listens on its instance's radio port (`commands.Instance.port`).

`port_holder` tells whose process listens on a port now, for Home's port rows."""

from __future__ import annotations

import os
from collections import defaultdict

from . import commands, instances, open_ports, procident
from .probes.endpoints import OWNER_BUDGET_S, parse_endpoint
from .probes.process import matches

PORT_MIN, PORT_MAX = 1024, 65535
PORTS_AHEAD = 20                     # how far `free_port_near` looks


def _owners(svc, st):
    """(label, instance, saved) for each instance stack `st` listens as: each saved instance (its own
    store) and the TEMPLATE instance (at the manifest bases) on each other rid r1..r64; without a hardware list
    its one store (None) on r1 and the template on r2..r64."""
    saved = instances.saved_insts(svc, st.id)
    own = [(st.id, None, True)] if saved == [None] else [(f"{st.id}@{i.rid}", i, True) for i in saved]
    taken = {"r1"} if saved == [None] else {i.rid for i in saved}
    # Reserve default ports for radios added later.
    return own + [(f"{st.id}@r{n} (template)", commands.Instance(f"r{n}"), False)
                  for n in range(1, commands.PORT_RADIOS + 1) if f"r{n}" not in taken]


def _port(svc, st, comp, ep, inst, saved: bool, overrides) -> int | None:
    """The port `inst` listens on at `ep`: a saved instance at its own bases (a save's value for it in `overrides`
    {(component, param, rid): value} first), a template instance at the manifest's; None when it is no port."""
    name = ep.firewall.port_param if ep.firewall is not None else ""
    raw = overrides.get((comp.id, name, commands.own_rid(inst))) if name and saved else None
    try:
        if inst is None:                                 # no hardware list: the stack's own store, r1's port
            raw = raw if raw is not None else (svc._resolved_param_value(comp.id, "run", comp.id, name) if name else None)
            return int(str(raw)) if raw is not None else int(parse_endpoint(ep.address)[1])
        tmpl = getattr(ep, "address_template", "") or ""
        i = instances.with_bases(svc, st.id, inst) if saved else inst
        if raw is not None:
            q = next(q for q in comp.run_params if q.name == name)
            base = int(commands._PORT_RE.fullmatch(getattr(q, "default_template", "") or str(q.default)).group(1))
            i = commands.Instance(i.rid, band=i.band, bases={**i.bases, base: int(str(raw))})
        return int(parse_endpoint(i.subst(tmpl) if "{port" in tmpl else ep.address)[1])
    except (AttributeError, StopIteration, TypeError, ValueError, commands.CommandError):
        return None


def stack_listeners(svc, overrides: dict | None = None) -> dict[int, list[str]]:
    """{port: [owner]} of every stack component's TCP listener, per instance (`_owners`, owners
    "<sid>@<rid>/<component>"); a fixed-port listener (no `{port:B}`: one node) once, as "<sid>/<component>".
    `overrides` {(component id, param, rid): value} stands for values a save is about to write."""
    out: dict[int, list[str]] = defaultdict(list)
    for st in svc.stacks():
        owners = _owners(svc, st)
        for comp in st.components:
            for ep in comp.endpoints:
                if ep.kind != "tcp" or ep.role != "listener" or ep.external:
                    continue
                derived = "{port" in (getattr(ep, "address_template", "") or "")
                for label, inst, saved in (owners if derived else [(st.id, None, True)]):
                    port = _port(svc, st, comp, ep, inst, saved, overrides or {})
                    if port is not None and f"{label}/{comp.id}" not in out[port]:
                        out[port].append(f"{label}/{comp.id}")
    return dict(out)


def nginx_listeners(svc) -> dict[int, list[str]]:
    """{port: [owner]} of the console and every stack web page with a saved port."""
    cfg = svc.config()
    out: dict[int, list[str]] = defaultdict(list)
    out[int(cfg.webserver.port)].append("the console")
    for page, swc in cfg.stackweb.items():
        if getattr(swc, "port", 0):
            out[int(swc.port)].append(f"the {page} web page")
    return dict(out)


def owner_map(svc, overrides: dict | None = None) -> dict[int, list[str]]:
    """The occupied-port map: every stack listener (`stack_listeners`, with a save's `overrides`) and the
    console and every saved web page (`nginx_listeners`), {port: [owner]}."""
    out: dict[int, list[str]] = defaultdict(list)
    for src in (stack_listeners(svc, overrides), nginx_listeners(svc)):
        for port, owners in src.items():
            out[port].extend(owners)
    return dict(out)


def listener_owners(owners: dict, port: int) -> list[str]:
    """The stack listeners among `port`'s owners in an `owner_map`: the console and the web pages (labels "the …",
    `nginx_listeners`) have their own checks, so a page's own saved port never refuses that page."""
    return [o for o in owners.get(port, ()) if not o.startswith("the ")]


def free_port(owners: dict, start: int, also=()) -> int | None:
    """The lowest port >= `start` (and >= 1024) in no `owner_map` entry and not in `also` (ports the same operation
    assigns), or None when none is free up to 65535."""
    taken = set(also)
    return next((p for p in range(max(start, PORT_MIN), PORT_MAX + 1) if p not in owners and p not in taken), None)


def free_port_near(owners: dict, port: int, live) -> tuple:
    """(first, last, free): the next port above `port` that no live listener (`live`, any address) and no `owner_map`
    entry has, looked for in `first`..`last`, at most `PORTS_AHEAD` ports; free None when each of them is taken."""
    first = min(max(port + 1, PORT_MIN), PORT_MAX)
    last = min(first + PORTS_AHEAD - 1, PORT_MAX)
    free = free_port(owners, first, {ln.port for ln in live})
    return first, last, free if free is not None and free <= last else None


def param_conflicts(svc, changes, inst=None) -> list[str]:
    """_param_conflicts, fail-closed: when a config file the inventory reads does not read (ConfigError), no port is
    known, so the save is refused with that error's line (it names the file)."""
    from .config import ConfigError
    try:
        return _param_conflicts(svc, changes, inst)
    except ConfigError as exc:
        return [str(exc)]


def _param_conflicts(svc, changes, inst=None) -> list[str]:
    """The refusals for a stack config save of instance `inst` (the one the save writes; None without a hardware
    list): each changed port param whose base, or whose port on its instance's radio, is outside 1024..65535, or
    whose port is already another owner's (`stack_listeners`, `nginx_listeners`: exact ports).
    `changes` are config_save Changes (kind, component, param, value)."""
    rid = commands.own_rid(inst)
    overrides = {(ch.comp.id, ch.param.name, rid): str(ch.value) for ch in changes if ch.kind == "r"}
    if not overrides:
        return []
    taken = owner_map(svc, overrides)
    problems = []
    for cid, name, _rid in overrides:
        st = svc.stack(svc.stack_of(cid) or "")
        comp = next((c for c in (st.components if st else ()) if c.id == cid), None)
        owner = f"{st.id if inst is None else f'{st.id}@{rid}'}/{cid}" if st else cid
        eps = [e for e in (comp.endpoints if comp else ()) if e.firewall and e.firewall.port_param == name]
        q = next((q for q in (comp.run_params if comp else ()) if q.name == name), None)
        per_radio = q is not None and commands._PORT_RE.fullmatch(q.default_template or str(q.default))
        if not (eps or per_radio) or not overrides[(cid, name, rid)].isdecimal():
            continue
        base = int(overrides[(cid, name, rid)])
        if not PORT_MIN <= base <= PORT_MAX:
            problems.append(f"{owner}: port {base} is outside {PORT_MIN}..{PORT_MAX}")
            continue
        if per_radio:                  # its own radio's port is in range, a client's too (no endpoint of its own)
            try:
                commands.rid_port(base, rid or "r1")
            except commands.CommandError as exc:
                problems.append(f"{owner}: {exc}")
                continue
        for ep in eps:
            port = _port(svc, st, comp, ep, inst, True, overrides)
            others = [o for o in taken.get(port, ()) if o != owner]
            if others:
                problems.append(f"{owner}: port {port} is already {', '.join(others)}'s listener")
    return problems


def ssh_port_warning(svc, changes, inst=None) -> list[str]:
    """The warning a stack config save shows before its confirm when it newly puts a listener on an SSH port, else []."""
    rid = commands.own_rid(inst)
    new = stack_listeners(svc, {(c.comp.id, c.param.name, rid): str(c.value) for c in changes if c.kind == "r"})
    ssh = open_ports.ssh_ports(svc.config().firewall, svc._system.etc_root)
    if not (ports := sorted((set(new) - set(stack_listeners(svc))) & ssh)):
        return []
    return [f"WARNING: port {ports[0]} is this box's SSH port. If the stack listens on the network, LHPC's firewall can "
            "block SSH there, at the latest when the stack leaves the port again: you lock yourself out, and an open login "
            f"ends. Confirm to save it ({open_ports.SSH_CLOSE_CONFIRM})."]


def port_holder(svc, port, listeners, get_argvs=None) -> str:
    """Who listens on `port`: "ours" (one process of a verified launch, or one any LHPC component matches), "other"
    (every socket is another user's, or of processes that are neither), else "unknown": a process, its identity or its
    command line was not read, or a launch record was not."""
    socks = [s for s in listeners or [] if s.port == port]
    mine = [s for s in socks if s.uid in (None, os.getuid())]
    if not mine:
        return "other" if socks else "unknown"
    owners = svc._request_memo(("socket-owners",), lambda: svc._system.procfs.socket_owners(OWNER_BUDGET_S))
    life = svc._lifecycle()
    recs, issues, state = svc._request_memo(("owned-inventory",), life.owned_inventory)
    sids = svc._request_memo(("launched-sids",), lambda: {r["pid"] for r in recs if life.verify_owned(r)[0]})
    argvs = get_argvs() if callable(get_argvs) else (get_argvs or {})
    specs = [c.process for stk in svc.stacks() for c in stk.components if c.process is not None]
    known = not issues and state != "unsafe"

    def lhpcs(pid) -> bool | None:                  # None: its command line or its identity was not read
        argv = argvs.get(pid)
        if pid in sids or (argv and any(matches(spec, argv) for spec in specs)):
            return True
        ident = procident.proc_identity(pid) if sids else {"sid": 0}
        if ident and ident["sid"] in sids:
            return True
        return False if argv and ident else None

    for s in mine:
        found = [lhpcs(pid) for pid in owners.get(s.inode, ())]
        if True in found:
            return "ours"
        known = known and bool(found) and None not in found
    return "other" if known else "unknown"


def held_by_other(level: str, own_bind: str) -> tuple[str, str, bool]:
    """(level, label, in_summary) of a port row whose socket is another process's: yellow where LHPC's own
    would be red, else the colour it has. `own_bind`, the stack's own bind beyond loopback, makes it at least yellow;
    that is desired config, so it does not add the row to the box summary."""
    label, in_summary = "held by another process", level != "ok"
    if level == "bad":
        level, label = "warn", f"{label}, bound publicly"
    if own_bind:
        level, label = "warn", f"{label}; its own bind is {own_bind}"
    return level, label, in_summary


def summary_words(worst: str, reasons: set) -> tuple[str, str]:
    """(label, title) of the box summary at level `worst`; `reasons` are the warn reasons of its yellow rows."""
    if worst == "ok":
        # NOT "nothing is reachable": a port the verified firewall provably denies also reads
        # green, and it is still bound. The claim is about unauthenticated REACHABILITY.
        label, title = "secure", "No unauthenticated port is reachable from outside this box."
    elif worst == "warn":
        # Only claim restricted-source reachability when EVERY yellow says so; a mixed set
        # (or any other cause) is a generic review.
        if reasons == {"restricted_noauth"}:
            label = "lan-exposed"
            title = "A no-auth port is reachable, but restricted to allowed sources."
        elif reasons == {"foreign"}:
            label = "review"
            title = "A stack's port is held by another process and is reachable from outside this box."
        elif reasons == {"unread"}:
            label, title = "unknown", "The state can't be read right now."
        else:
            label = "review"
            title = "Not everything is proven safe: each line below says what and why."
    else:
        label = "exposed"
        title = ("An unauthenticated port is reachable beyond your LAN, or its only "
                 "containment (the managed firewall) is not verified this boot.")
    return label, title
