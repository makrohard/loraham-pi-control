"""The console's lists of stacks in two groups, Running and Stopped, by radio (`split`), and the firewall's rows in
them (`firewall`)."""
from __future__ import annotations

from dataclasses import dataclass

from . import commands, instances, radio_start, radios
from . import firewall as _fw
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
