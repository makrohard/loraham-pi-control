"""ControllerService mixin: dashboard and status views, the radio overview, stray daemons, the daemon read-outs.

Adapters import lhpc.core.services only. Split from service_lifecycle_ops.py unchanged."""
from __future__ import annotations

from . import daemon_control, instances, known_bands, radio_start, radios
from . import reticulum_members as _rm
from .model import RunState
from .status import component_note


class OverviewOpsMixin:
    def _radio_competitors(self, entries: list[dict]) -> list[str]:
        """Names of the stacks in `entries` that genuinely compete for one radio's tuning.

        Sharing a band is not the same as competing for it. A stack whose RF path runs THROUGH
        another stack in the same group is that stack's CLIENT — graywolf transmits by handing
        frames to loraham-kiss-tnc, which owns the tuning — so listing both as a conflict is
        simply wrong, and it is the kind of red banner an operator learns to ignore. Drop any
        entry that depends (directly or transitively) on a component of another entry, and a
        group that collapses to one claimant is no conflict at all. K6: one app stack per RADIO (W286/W322):
        instances compete only on the same radio (`rid`); an entry without one (not told by an instance) is on
        every radio of the band (fail-safe), and an instance's stack is its `sid`.
        """
        if len(entries) < 2:
            return []
        stack_of = {c.id: st.id for st in self.stacks() for c in st.components}
        rids = {e.get("rid", "") for e in entries} - {""}
        out = []
        for rid in sorted(rids) or [""]:
            group = [e for e in entries if e.get("rid", "") in (rid, "")]
            ids = {e.get("sid") or e["id"] for e in group}
            competitors = []
            for e in group:
                sid = e.get("sid") or e["id"]
                st = self.stack(sid)
                upstream = {stack_of.get(c.id) for c in self._tx_chain_components(st)} if st else set()
                if ids & (upstream - {sid}):
                    continue                      # reaches the radio through another listed stack
                competitors.append(e["name"])
            out += [n for n in competitors if n not in out] if len(competitors) > 1 else []
        return out

    def stack_running(self, target: str) -> bool:
        """True if the stack's main component is currently running/degraded."""
        s = self.stack(target)
        main = s.main_component if s else None
        if not main:
            return False
        for ss in self.build_snapshot().stacks:
            if ss.stack.id == s.id:
                st = ss.components.get(main.id)
                return bool(st and st.run_state in (RunState.RUNNING, RunState.DEGRADED))
        return False

    def dash_signature(self, restart_required=None) -> str:
        """A compact signature of the dashboard's STRUCTURAL state — which
        components are running, which bands the daemon serves, and which
        interactive apps are marked. The web polls this cheaply and only does a
        full reload when it changes, so live-monitor fields (RSSI/feed/…) update in
        place without the whole page reflowing. Excludes fast-changing telemetry."""
        snap = self.build_snapshot(sources=False)            # run states only: no git per poll
        up = (RunState.RUNNING, RunState.DEGRADED)
        running = sorted(cid for ss in snap.stacks for cid, st in ss.components.items()
                         if st.run_state in up)
        # D: = bands with a USABLE radio (RADIO=READY), NOT merely reachable — a FAILED or
        # UNINITIALIZED daemon must never appear "served".
        usable = [b for b in known_bands.ALL if self.daemon_view(b, stats=False).ready]
        from . import runtime_fs
        from .paths import PathContainmentError
        idir = self._paths.runtime_root / "state" / "interactive"
        marks = []
        # Descriptor-safe enumeration (no Path.exists()/glob): a symlinked/escaping marker
        # dir or a symlinked marker leaf is skipped, never followed.
        try:
            entries = runtime_fs.scandir_nofollow(self._paths, idir)
        except PathContainmentError:
            entries = []
        for name, is_link in sorted(entries):
            if is_link or not name.endswith(".show"):
                continue
            stem = name[:-len(".show")]
            try:
                marks.append(f"{stem}={runtime_fs.read_text(self._paths, idir / name).strip()}")
            except (OSError, ValueError):
                marks.append(stem)
        # dashboard reloads when the yellow flag flips; the route hands in the list it already read
        rr = self.restart_required_stacks() if restart_required is None else list(restart_required)
        # BOOTING components (the post-start runner still applies settings, e.g. MeshCom's callsign push) flip it as they
        # clear, or the dash shows 'booting' after the node serves; N: each running instance (W2: a second copy's start).
        booting = sorted(cid for cid in running if self._component_booting(cid))
        insts = [k for ss in snap.stacks if set(ss.components) & set(running) for k in instances.running_keys(self, ss.stack.id)]
        return ("R:" + ",".join(running) + ";D:" + ",".join(usable) + ";I:" + ",".join(marks) + ";RR:" + ",".join(rr)
                + ";B:" + ",".join(booting) + ";N:" + ",".join(insts) + ";U:" + radio_start.usb_signature(self)  # U: a stick plugged, pulled or moved
                + ";M:" + "+".join(self.radio_bands())   # a band added or removed reflows the columns -> force a reload
                + ";RM:" + _rm.members_signature(self)   # B6: a member connected, disconnected or removed
                + ";S:" + radio_start.shown_signature(self, snap))  # B11: a Home row's shown state flipped

    def _client_interfaces(self, status, stack_id: str = "", rid: str = "") -> list[dict]:
        """User-facing interfaces a client connects to (KISS TCP, web UIs, serial
        PTYs) that are currently present — NOT internal transport sockets.

        Every pin must point at an address that WORKS for the current viewer. A proxied web UI links
        to the PROXY, not its loopback upstream (handing a remote browser `http://127.0.0.1:18083` is
        a dead link); its scope comes from `_stack_listen_scope`. For a NON-proxied listener the host
        is decided from the LIVE socket table per port (`listener_scope`) — the ground truth, NOT the
        saved bind policy: a fixed-loopback service with no bind knob (MeshCom QEMU forwards 127.0.0.1)
        stays loopback, and a pending-restart bind change does not move the link until the RUNNING
        listener actually changes. Only an "exposed" listener sets `remote_ok`, so the template points
        the pin at `req_host` (127.0.0.1 locally, the AP/LAN IP remotely); loopback/absent stay
        loopback-only (no dead remote link). With `rid` (an instance row) the page is exactly `<page>@<rid>`, never a
        sibling's (G1-B1-PLAN N9); without one, the stack's first page of the component (the band entries)."""
        if status is None:
            return []
        from . import fw_card
        from . import webserver as _ws
        # A status is per COMPONENT, so its web endpoint belongs to exactly one proxied page (a
        # stack may have several): that page's saved policy — never a sibling's — decides "proxied".
        pages = self.stack_web_pages(stack_id) if stack_id else ()
        page = next((p for p in pages if p.component_id == status.component_id
                     and (not rid or p.page_id.rpartition("@")[2] == rid)), None)
        swc = self.config().stackweb.get(page.page_id) if page is not None else None
        try:
            # ONE /proc read per REQUEST for every component's pins (the Dashboard asks for each
            # running component).
            snap = self._request_memo(("tcp-listeners",),
                                      self._system.procfs.tcp_listeners)
        except Exception:
            snap = []
        # E3-2: the page's LIVE proxy (the Webserver panel's rule): its listener's port and scope, never the desired
        # `swc.port`; a saved Disable whose proxy still listens stays proxied until Apply (pending)
        lp = (self._page_live_proxy(page.page_id, swc, snap,
                                    self._request_memo(("stackweb-applied",), lambda: _ws.read_applied(self._paths)))
              if swc is not None else None)
        out = []
        for obs in status.endpoints:
            sp = obs.spec
            if not getattr(sp, "client", False) or not obs.present:
                continue
            is_web = sp.scheme in ("http", "https")
            port = sp.address.rsplit(":", 1)[-1] if ":" in sp.address else ""
            link = f"{sp.scheme}://{sp.address}" if is_web else ""   # loopback fallback
            label = sp.description or sp.address
            proxied = bool(is_web and lp is not None and (swc.enabled or lp["live"]))
            # LIVE listener scope for THIS port from /proc/net/tcp (authoritative, per-port). Only a
            # genuinely off-loopback listener earns a request-host link; a loopback/absent one never
            # does (that was the dead-remote-link bug for fixed-loopback services like MeshCom QEMU).
            scope = ""
            if port.isdigit() and not proxied:
                try:
                    scope = _ws.listener_scope(self._system, int(port), snap)
                except Exception:
                    scope = ""
            entry = {"label": label, "address": sp.address, "scheme": sp.scheme or "tcp",
                     "link": link, "port": port, "is_web": is_web, "card_component": getattr(sp, "card_component", ""),
                     "remote_ok": scope == "exposed", "fw_blocked": scope == "exposed" and fw_card.port_blocked(self, port),
                     "proxy_scope": "", "proxy_port": 0, "proxy_scheme": "", "proxy_remote": False,
                     "pending": False}
            if proxied:
                # Truthful link: the reachable path is the nginx proxy on its LIVE port, so key off its
                # EFFECTIVE live scope (/proc/net/tcp), NOT the desired `mode`. Carry the scope so the
                # template links per viewer and NEVER turns a known-absent proxy into an anchor. A
                # stale 0.0.0.0 listener reads "exposed"; a public mode not applied reads "loopback";
                # `pending` marks any such desired-vs-live drift (an Apply reconciles it).
                scope, eff = lp["listen_scope"], lp["eff"]
                pport = lp["live_port"] if lp["live"] else swc.port
                entry.update(proxy_scope=scope, proxy_scheme=eff.scheme, proxy_port=pport, pending=lp["pending"])
                if scope == "exposed":
                    entry["link"] = f"{eff.scheme}://127.0.0.1:{pport}/"   # loopback/no-request fallback
                    entry["proxy_remote"] = True
                elif scope == "loopback":
                    entry["link"] = f"{eff.scheme}://127.0.0.1:{pport}/"   # works for a LOCAL viewer
                    entry["label"] = f"{label} (local only)"
                else:                                # absent: proxy enabled but not listening yet
                    entry["link"] = ""               # NO dead URL — the template shows an Apply link
                    entry["label"] = f"{label} (proxy not active — Apply)"
            out.append(entry)
        return out

    def _component_booting(self, comp_id: str, rid: str | None = None) -> bool:
        """True while a detached post-start runner (e.g. MeshCom's `--setcall` retry) is STILL applying settings to a
        just-launched component: a transient 'booting' badge until the runner finishes; its links follow its listeners
        (his Q-B2-5 rule). `rid` None: any runner (the band entries); a rid: that radio's or one without a radio (an
        older runner, radio unknown; G1-B1-PLAN-RE BLOCKING 2, N1)."""
        life = self._lifecycle()
        return any(not life._original_ceased(rec) for rec in life.owned_records(comp_id, role="post")
                   if rid is None or rec.get("rid", "") in ("", rid))

    def _daemon_installed(self, dstat) -> bool:
        """`dstat` (the daemon's ComponentStatus) is installed: radio_start.stack_installed (source, binary or RUNNING)."""
        return bool(dstat) and radio_start.stack_installed(self, self.stack(self.stack_of(self.DAEMON_ID)), {self.DAEMON_ID: dstat})

    def radio_overview(self, strays: list | None = None) -> list[dict]:
        """DEC-W384bu: the radio dashboard, ONE entry per enabled radio in rid order (radio_start.overview_entry; every
        entry has its rid); `strays` gets stray_daemons()'s rows of the same pass (G1-K8D3 N2). Live RSSI/CAD/feed: /api."""
        all_ = self._band_entries()
        if strays is not None:
            strays.extend(radio_start.strays(all_))
        bands = {e["band"]: e for e in all_}                           # a stray band has no enabled radio to look it up
        rows = sorted((r for r in radios.load(self._paths).radios if r.enabled), key=lambda r: int(r.id[1:]))
        return [radio_start.overview_entry(self, row, bands[row.band]) for row in rows if row.band in bands]

    def stray_daemons(self) -> list[dict]:
        """DEC-W384bv (§6, W290 kept): each band with a live daemon and no enabled radio of the hardware list, in band
        order: {band, daemon, shared_with, rflogs}; its dashboard card keeps its Stop."""
        return radio_start.strays(self._band_entries())

    def _band_entries(self) -> list[dict]:
        """The per-band rows radio_overview and stray_daemons are built from: per band of the list, its stacks
        (`entries` by id, running, startable, interactive), its RF logs and daemon dict; then the stray bands."""
        snap = self.build_snapshot()
        live = {cid: st for ss in snap.stacks for cid, st in ss.components.items()}
        up = (RunState.RUNNING, RunState.DEGRADED)
        dstat = live.get(self.DAEMON_ID)
        daemon_proc = dstat.run_state.value if dstat else "unknown"
        daemon_up = bool(dstat and dstat.run_state in up)
        daemon_installed = self._daemon_installed(dstat)
        dvs = {b: self.daemon_view(b) for b in known_bands.ALL}
        # LIVERSSI only, and this renders on every dashboard load -> the PASSIVE read. A scan here
        # would destroy an arriving frame just to draw a signal bar.
        dch = {b: (self.daemon_channel(b) if dvs[b].reachable else {}) for b in known_bands.ALL}
        # OCCUPIED = reachable (may physically hold SPI, used for conflict reasoning);
        # USABLE = RADIO=READY (a working radio service). User-facing "served" summaries are
        # USABLE — a FAILED/UNINITIALIZED band is never presented as served.
        occupied_bands = [b for b, v in dvs.items() if v.reachable]
        usable_bands = [b for b, v in dvs.items() if v.ready]
        out = []
        _procs = instances.instance_processes(self, self._system.procfs.cmdlines())   # ONE read (G1-C51)
        stacks = radio_start.installed_stacks(self, live)       # the Start dropdowns offer only installed stacks
        for band in self.radio_bands():                  # only the list's bands get a normal column
            dv = dvs[band]
            other_served = [b for b in usable_bands if b != band]
            running, startable, interactive, entries, band_rows = [], [], [], {}, radio_start.band_radios(self, band)
            band_rids = [x["rid"] for x in band_rows]     # the cards of this column: each shows its own command
            for s in stacks:
                sbands = self._declared_bands(s)
                if band not in sbands:
                    continue
                multi = bool(self.stack_bands(s.id))
                running_up = any(c.id in live and live[c.id].run_state in up
                                 for c in s.components if c.band or c.bands)
                # A MULTI-band stack runs on exactly ONE band at a time, so "is a
                # band-carrying component up?" is not enough — that answer is the same
                # in every column and rendered the stack as "Running on 433" while it
                # was actually on 868. Scope it to the band it is really on: the start
                # marker, else the launch band, else its DECLARED primary — never "all
                # bands it could use".
                up_elsewhere = False
                if running_up and multi:
                    running_up = self._runs_on_band(s.id, band)
                    up_elsewhere = not running_up
                comps = []
                for c in s.components:
                    # E3-4: the one row schema; the band's state and note (F2, F3b), each radio's card its command
                    comps.append(radio_start.component_row(
                        self, c, note=component_note(live.get(c.id)), version=radio_start.row_version(self, c, live.get(c.id)),
                        state=radio_start.shown_state(self, c, live[c.id].run_state, live[c.id].endpoints)
                        if c.id in live and live[c.id].run_state in up else (live[c.id].run_state.value if c.id in live else "unknown"),
                        interfaces=self._client_interfaces(live.get(c.id), s.id),
                        commands=radio_start.commands_by_radio(self, c, band_rids) if c.interactive else {}))
                entry = {"id": s.id, "name": s.name, "main": s.main, "license": s.license,    # F32; no F30 ident: no instance
                         "components": radio_start.relocate_card_interfaces(comps), "multi_band": multi}
                entries[s.id] = entry
                main_comp = s.component(s.main)
                # The command-bearing component: the interactive MAIN (chat, nomadnet), or
                # — when the main is a non-interactive GUI app that cannot run here — the
                # stack's interactive sidecar (voice's terminal variant on a Lite box), so
                # the "Interactive apps" flow serves it exactly like chat.
                if main_comp is not None and not main_comp.interactive:
                    _side = next((c for c in s.components if c.interactive), None)
                    _main_unusable = (
                        (main_comp.gui_optional and any(
                            getattr(r, "gui", False)
                            for r in self._lifecycle().missing_requirements(main_comp)))
                        or (self.needs_display(main_comp) and not self.display_available()))
                    if _side is not None and _main_unusable:
                        main_comp = _side

                # Interactive stacks (chat/voice): in the dropdown until the operator
                # "runs" them; after that a dismissable command block is shown in the
                # band column they were started on.
                if main_comp is not None and main_comp.interactive:
                    # K8: the box stays while the app is up, or while a shown instance is live: ITS radio's daemon
                    # is ready (two radios on one band have no band view; a bare marker without a hardware list: its
                    # band usable). Only live instances place it, in their bands' columns (G1-K8A 3: a stale marker of
                    # another radio adds no column); no marker = the dropdown, never a permanent card.
                    shown = self.interactive_shown(s.id)
                    up_shown = {r: b for r, b in shown.items() if (daemon_control.read_view(self._system, r).ready if r
                                                                   else (b or min(sbands)) in usable_bands)}
                    active = running_up or bool(up_shown)
                    cols = {b or min(sbands) for b in up_shown.values()}     # G1-K8A-RE: else the running band's
                    if not active:
                        startable.append(entry)                    # in the dropdown
                        continue
                    if band not in (cols or {self.launch_band(s.id, min(sbands)) if running_up else min(sbands)}):
                        continue                                   # block lives in its own column
                    entry["running"] = running_up
                    # the radios it is live on (a live marker's, a running instance's): radio_overview's card(s)
                    entry["on_rids"] = sorted(set(up_shown) | {k.partition("@")[2] for k in instances.running_keys(self, s.id)})
                    entry["commands"] = radio_start.commands_by_radio(self, main_comp, band_rids)
                    entry["blocker"] = self.install_blocker(main_comp)
                    interactive.append(entry)
                    continue

                # A running multi-band stack belongs to the column of the band it
                # was actually started on (tracked at start time).
                if multi and running_up:                  # G1-K6C N2: in every band it was launched on
                    if band not in (self._launch_bands_of(s.id) or {min(sbands)}):
                        continue
                    is_up = True
                elif up_elsewhere:
                    continue          # running on its other band -> not startable here
                elif multi:
                    is_up = False     # not running -> startable on every allowed band
                else:
                    is_up = any(c.id in live and live[c.id].run_state in up
                                for c in s.components if c.band == band)
                (running if is_up else startable).append(entry)
            out.append({
                "band": band,
                "stray": False, "shared_with": [], "radios": band_rows,   # W6-3
                "installed_any": any(band in self._declared_bands(s) for s in stacks),   # none: "No stacks installed"
                "daemon": {
                    "reachable": dv.reachable,     # CONF socket answered (daemon live)
                    # OCCUPIED: reachable — the daemon may physically hold the radio/SPI even
                    # if RADIO != READY (used for resource-conflict reasoning).
                    "occupied": dv.reachable,
                    "ready": dv.ready,             # ...AND RADIO=READY (serves a usable band)
                    # USABLE: only a READY radio is a usable service for dependents/TX.
                    "usable": dv.ready,
                    "radio_state": dv.radio_state or None,   # READY/FAILED/UNINITIALIZED
                    # A truthful one-word state for the UI: offline / occupied / usable.
                    "state_label": ("usable" if dv.ready else
                                    "occupied" if dv.reachable else "offline"),
                    "process": daemon_proc,        # process run-state (band-independent)
                    "process_up": daemon_up,
                    "installed": daemon_installed,
                    "other_served": other_served,  # other USABLE band(s) (RADIO=READY)
                    "served": usable_bands,        # usable bands (READY) — never FAILED/UNINIT
                    "occupied_bands": occupied_bands,   # reachable (may hold SPI) — conflicts
                    "usable_bands": usable_bands,       # RADIO=READY — dependent-start/TX
                    "radio": dv.status.get("RADIO") if dv.reachable else None,
                    "txmode": dv.status.get("TXMODE") if dv.reachable else None,
                    "cadrssi": dv.status.get("CADRSSI") if dv.reachable else None,
                    "cadwait": dv.status.get("CADWAIT") if dv.reachable else None,
                    "liverssi": dch[band].get("LIVERSSI") if dv.reachable else None,
                    # daemon 1.2.0 witnesses: the RUNNING permission and family, off the
                    # daemon's own STATUS — the SX127x +20 dBm banner keys on these, never on
                    # the saved switch (a stray band after a Hardware change renders it too).
                    "high_power": self.high_power_state(band, dv),
                },
                "running": [e for e in running if e["id"] not in {p[0] for p in _procs}]       # K5: told by instance
                           + radio_start.running_instances(self, band, live, _procs),
                "startable": startable,
                "interactive": interactive,
                "rflogs": self._rflogs_for_band(band, running),
                # Two+ stacks sharing one radio (e.g. a manually-started chat plus a
                # running chat) fight over the daemon's tuning — flag it red. Stacks that
                # reach RF THROUGH another one are filtered out first: they are its client,
                # not its rival (see _radio_competitors).
                "conflict": self._radio_competitors(
                    running + [e for e in interactive if e.get("running")]),
                "entries": entries,
            })
        # Strays (§6): a daemon still live on a band the hardware list has no enabled radio on, kept visible
        # and stoppable (lhpc never auto-kills). M-2: the SAME process as an active band's daemon (a dual-band PID):
        # disclose that stopping it stops the active band too.
        active = list(self.radio_bands())
        active_pids = {b: set(self._daemon_pids_for_band(b)) for b in active}
        for band in known_bands.ALL:
            if band in active:
                continue
            dv, live = dvs[band], [x for x in radio_start.band_radios(self, band) if x["reachable"]]
            if not dv.reachable and not live:
                continue                                   # nothing live on this excluded band (W292: nor a radio's)
            shared_with = sorted(b for b, pids in active_pids.items()
                                 if pids & set(self._daemon_pids_for_band(band)))
            out.append({
                "band": band, "stray": True, "shared_with": shared_with, "radios": live,   # W292: a card per live radio
                "daemon": {
                    "reachable": dv.reachable, "occupied": dv.reachable, "ready": dv.ready,
                    "usable": dv.ready, "radio_state": dv.radio_state or None,
                    "state_label": ("usable" if dv.ready else
                                    "occupied" if dv.reachable else "offline"),
                    "process": daemon_proc, "process_up": daemon_up, "installed": daemon_installed,
                    "other_served": [b for b in usable_bands if b != band], "served": usable_bands,
                    "occupied_bands": occupied_bands, "usable_bands": usable_bands,
                    "radio": dv.status.get("RADIO") if dv.reachable else None,
                    "txmode": dv.status.get("TXMODE") if dv.reachable else None,
                    "cadrssi": dv.status.get("CADRSSI") if dv.reachable else None,
                    "cadwait": dv.status.get("CADWAIT") if dv.reachable else None,
                    "liverssi": dch[band].get("LIVERSSI") if dv.reachable else None,
                    # daemon 1.2.0 witnesses: the RUNNING permission and family, off the
                    # daemon's own STATUS — the SX127x +20 dBm banner keys on these, never on
                    # the saved switch (a stray band after a Hardware change renders it too).
                    "high_power": self.high_power_state(band, dv),
                },
                "running": [], "startable": [], "interactive": [], "conflict": [],
                "rflogs": self._rflogs_for_band(band, []),
            })
        return out

    @staticmethod
    def _declared_bands(s) -> set:
        """Bands a stack's components declare (`bands`, else `band`) — the dashboard's per-band
        membership and the RF-log page's stack row read the same set."""
        out = set()
        for c in s.components:
            out |= set(c.bands) if c.bands else ({c.band} if c.band else set())
        return out

    # ---- daemon monitoring + live settings -------------------------------

    def daemon_view(self, band: str, rid: str = "", *, stats: bool = True) -> daemon_control.DaemonView:
        """Read-only STATUS/STATS for a band — passive, never touches the radio.

        `.channel` is empty by design; ask for channel data explicitly (see below)."""
        return daemon_control.read_view(self._system, radio_start.daemon_key(self, rid or band), stats=stats)

    def daemon_channel(self, band: str, rid: str = "") -> dict[str, str]:
        """CHANNEL fields WITHOUT a CAD scan — safe to call on a timer."""
        return daemon_control.read_channel_passive(self._system, radio_start.daemon_key(self, rid or band))

    def daemon_channel_scan(self, band: str, rid: str = "") -> dict[str, str]:
        """CHANNEL fields WITH a real CAD scan — DESTRUCTIVE to a frame in flight.

        Operator-invoked only (`lhpc daemon <band>`, the console's "Scan now"). Never on a timer."""
        return daemon_control.read_channel_scan(self._system, radio_start.daemon_key(self, rid or band))

    def daemon_socket_line(self, band: str, rid: str = "") -> str:
        """One raw, bounded, sanitised CONF-socket status line for the live 'View Socket' monitor
        ('' when the band is invalid or the socket is unreachable). Read-only, fail-closed."""
        return daemon_control.read_socket_line(self._system, radio_start.daemon_key(self, rid or band))
