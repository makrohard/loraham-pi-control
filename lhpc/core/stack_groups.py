"""The console's lists of stacks in two groups, Running and Stopped, by radio (`split`), the firewall's rows in
them (`firewall`) and the rows of Home's Webserver box (`webserver`)."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby

from . import commands, instances, radio_start, radios
from . import firewall as _fw
from .config import ConfigError
from .model import UP_STATES


@dataclass(frozen=True)
class Row:
    """One stack on one radio."""
    stack: object
    inst: commands.Instance
    running: bool
    installed: bool

    @property
    def label(self) -> str:
        return instances.key(self.stack.name + " ", self.inst).rstrip()


def split(svc, snap) -> dict:
    """{"running": [Row], "stopped": [Row]} of every stack on each of its radios: in the hardware list's order, a stack
    without a radio last. A process that names no radio counts for each radio of its stack, unless another process of
    the stack names one."""
    place = {r.id: n for n, r in enumerate(radios.load(svc._paths).radios)}
    live = {(sid, rid) for sid, rid, _c, _p in instances.instance_processes(svc, svc._system.procfs.cmdlines())}
    named, rows = {sid for sid, _rid in live}, []
    for ss in snap.stacks:
        sid = ss.stack.id
        up = sid not in named and any(c.run_state in UP_STATES for c in ss.components.values())
        installed = radio_start.stack_installed(svc, ss.stack, ss.components)
        rows += [Row(ss.stack, inst, up or (sid, inst.rid) in live, installed)
                 for inst in commands.stack_instances(ss.stack, svc._paths)]
    rows.sort(key=lambda r: place.get(r.inst.rid, len(place)))         # stable: the manifest's order on each radio
    return {"running": [r for r in rows if r.running], "stopped": [r for r in rows if not r.running]}


def firewall(svc, view, snap) -> dict:
    """The Firewall page's groups for `view` (`firewall_settings_view`): {"running" | "stopped": {"rows", "risks"}},
    the console's own page, and `other`, the opened page ports that belong to no listed page.

    A row carries its stack's direct ports (`view`'s endpoint rows) and pages. `risks` names what the settings open
    without a password, for the group's headline."""
    ports, cfg = {e["id"]: e for e in view["endpoints"]}, svc.config()
    ingress = {int(p["port"]): p for p in view["proxy_ingress"]}
    allotted = svc._page_ports() if ingress else {}
    listed, out = {int(cfg.webserver.port)}, {}
    for name, rows in split(svc, snap).items():
        shown, risks = [], []
        for row in rows:
            direct = [e for c in row.stack.components for ep in c.endpoints if ep.firewall
                      if (e := ports.get(_fw.instance_eid(c.id, str(ep.address).rpartition(":")[2], row.inst)))]
            pages = [_page(svc, p, allotted.get(p.page_id), ingress) for p in svc.stack_web_pages(row.stack.id)
                     if p.page_id.partition("@")[2] == row.inst.rid]
            if len(pages) == 1 and pages[0]["component"] == row.stack.main:
                pages[0]["name"] = ""                          # the stack's own page: its row names the stack
            listed.update(p["port"] for p in pages)
            if direct or pages:
                shown.append({"label": row.label, "installed": row.installed, "ports": direct, "pages": pages})
                risks += [f"{row.label}: port {port} is open without a password" for port in
                          [e["port"] for e in direct if e["selected"] and e["auth"] == "none"]
                          + [p["port"] for p in pages if p["state"] == "open" and not p["login"]]]
        out[name] = {"rows": shown, "risks": risks}
    return {**out, "console": ingress.get(int(cfg.webserver.port)),
            "console_login": cfg.webserver.access_mode != "no-auth",
            "other": [p for port, p in ingress.items() if port not in listed]}


def _page(svc, page, port, ingress) -> dict:
    """A web page's row entry. `state`: `open` (exposed by its own settings), `ahead` (the firewall lets its port in
    already, the page itself is not exposed) or `closed`."""
    saved = svc._page_settings(page)
    state = "closed" if port not in ingress else "open" if saved and saved.enabled and saved.remote else "ahead"
    return {"name": page.name, "component": page.component_id,
            "port": port, "state": state, "login": not saved or saved.access_mode != "no-auth"}


def webserver(svc, rows, snap) -> dict:
    """The groups of Home's Webserver box from its final `rows` (`dashboard_webservers`), which all stay: {"console": its
    row, "running" | "stopped": {"count": stacks, each radio's counted, "radios": [(heading, rows)], "names", "risks"}}.

    A page or port that still listens although its stack is stopped, or its radio is off, stands under Stopped. An
    installed stopped stack without a row gets a quiet one that says what it would open: its enabled pages and its ports.
    `quiet` is the text of a row in grey. `risks` names what is open without a password, for the group's headline."""
    groups = split(svc, snap)
    place = {(r.stack.id, r.inst.rid): n for n, r in enumerate([*groups["running"], *groups["stopped"]])}
    runs = {(r.stack.id, r.inst.rid) for r in groups["running"]}
    runs |= {(sid, "") for sid, _rid in runs}                          # a row without a radio: any radio's process counts
    listed = {sid for sid, _rid in place}        # a stack that isn't, as while the hardware list can't be read: `stopped` tells
    console = next(w for w in rows if w["kind"] == "console")
    found: dict = {"running": [], "stopped": []}
    for w in rows:
        if w is not console:
            up = ((w["sid"], w["rid"]) in runs or w["sid"] not in listed) and not w.get("stopped") and not w.get("radio_off")
            if up:
                found["running"].append(w)
                continue
            unread = console.get("unread")
            quiet = _stopped_page(w, unread)
            shut = w["kind"] == "stack" and w.get("port") and not (w.get("live") or unread or w.get("radio_off"))
            found["stopped"].append({**w, "quiet": quiet, "listens": "does not listen" if shut else _listens(w)})
    seen = {(w["sid"], w["rid"]) for w in rows if w is not console}
    for r in groups["stopped"]:
        if r.installed and seen.isdisjoint({(r.stack.id, r.inst.rid), (r.stack.id, "")}) \
                and (says := _would_open(svc, r, console.get("unread"))):
            found["stopped"].append({"kind": "quiet", "name": r.label, "sid": r.stack.id, "rid": r.inst.rid, "quiet": says,
                                     "anchor": f"#stackrow-{r.stack.id}"})
    out: dict = {"console": console}
    for name, ws in found.items():
        ws.sort(key=lambda w: (bool(w.get("radio_off")), place.get((w["sid"], w["rid"]), len(place))))
        shown = [w for w in ws if not w.get("merged")]
        several = len({w["rid"] for w in shown} - {""}) > 1
        out[name] = {"count": len({(w["sid"], w["rid"]) for w in shown}),
                     "radios": [(heading, list(of)) for heading, of in groupby(shown, key=lambda w: (
                         f"Radio {w['rid']}" if w["rid"] else "No radio") if several else "")],
                     "names": list(dict.fromkeys(w["name"] for w in shown)),
                     "risks": [f"{w['name']}: port {w['port']} {'is' if name == 'running' else w['listens'] + ','} open without"
                               " a password" for w in ws if _open_without_a_password(w)]}
    return out


def _open_without_a_password(row) -> bool:
    if row["kind"] == "quiet" or not row.get("in_summary", True):
        return False
    if row["kind"] == "port":
        return row["exposure"]["level"] == "bad" and not row.get("foreign")
    return bool(row["posture"]) and (row["posture"]["auth"], row["posture"]["auth_level"]) == ("no-auth", "bad")


def _listens(row) -> str:
    """For a row under Stopped. A page can stand there because the listeners could not be read, a port because its
    process does not show which one it has: then nobody has seen it listen. A page with a proxy (`port`) is the proxy:
    its own port behind it says nothing about that."""
    if row["kind"] == "port":
        seen = row.get("live_scope")
    else:
        seen = "exposed" if row.get("live") else "" if row.get("port") else row.get("direct_scope")
    return "may still listen" if seen in ("absent", "unverified", None, "") else "still listens"


def _stopped_page(row, unread) -> list:
    """What a stopped stack's page that nginx still answers for says in grey: with a login nobody gets further than
    that. Unseen, its login is only the saved one; `unread`: the listeners were not read. [] for each other row, which
    keeps its own pills."""
    asks = (row.get("posture") or {}).get("auth") in ("remote-auth", "auth-everywhere")
    if row["kind"] != "stack" or not asks or row.get("radio_off") or row.get("pending_disable"):
        return []
    return [f"page {row['port']} · " + ("login · stack stopped" if row.get("live") else
                                        "saved with login · " + ("listener unverified" if unread else "not listening"))]


def _would_open(svc, row, unread) -> list:
    """The page and port texts of a stopped stack without a listener. `unread`: the listeners were not read, so none is
    called absent. A stack whose settings can't be read, or whose port can't be used, says that; the box keeps its other
    rows."""
    out = [f"page {saved.port} · {'login' if saved.access_mode != 'no-auth' else 'no password'} · stack stopped"
           for p in svc.stack_web_pages(row.stack.id) if p.page_id.partition("@")[2] == row.inst.rid
           and (saved := svc._page_settings(p)) and saved.enabled]
    for c in row.stack.components:
        for ep in c.endpoints:
            if ep.firewall and ep.client:                      # the ports that have a row while the stack runs
                try:
                    e = svc._fw_resolve_scope(row.stack, c, ep, row.inst.band, row.inst)
                except (ConfigError, OSError):
                    return [*out, "settings can't be read"]
                except commands.CommandError as exc:           # a port no save takes, from a file changed by hand
                    out.append(str(exc))
                    continue
                out.append(f":{e['port']} · {'no password' if e.get('auth', 'none') == 'none' else 'login'} · "
                           + ("stack stopped" if unread else "not listening"))
    return out
