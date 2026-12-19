"""ControllerService mixin: dashboard and status views, the radio overview, stray daemons, the daemon read-outs."""
from __future__ import annotations

from . import daemon_control, instances, known_bands, radio_start, radios
from . import reticulum_members as _rm
from .model import UP_STATES
from .status import component_note


class OverviewOpsMixin:
    def _radio_competitors(self, entries: list[dict]) -> list[str]:
        """Names of the stacks in `entries` that compete for one radio's tuning. A stack whose RF path runs through
        another listed stack is its client, no competitor (graywolf hands its frames to the KISS TNC), and is left out;
        a group left with one name is no conflict. Instances compete only on the same radio (`rid`); an entry without
        one competes on all of them."""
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
                return bool(st and st.run_state in UP_STATES)
        return False

    def dash_signature(self, restart_required=None) -> str:
        """A compact signature of the dashboard's structural state. The web polls it and reloads the page when it
        changes; live fields (RSSI, feed) are not in it, they update in place."""
        snap = self.build_snapshot(sources=False)            # run states only: no git per poll
        running = sorted(cid for ss in snap.stacks for cid, st in ss.components.items()
                         if st.run_state in UP_STATES)
        # D: the bands with a usable radio (RADIO=READY), not merely a reachable one.
        usable = [b for b in known_bands.ALL if self.daemon_view(b, stats=False).ready]
        from . import runtime_fs
        from .paths import PathContainmentError
        idir = self._paths.runtime_root / "state" / "interactive"
        marks = []
        # A symlinked marker directory or leaf is skipped, not followed.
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
        # RR: the restart-required stacks; the route hands in the list it already read
        rr = self.restart_required_stacks() if restart_required is None else list(restart_required)
        # B: components whose post-start runner still applies settings: the page reloads when it ends. N: the running
        # instances, so a second copy's start shows.
        booting = sorted(cid for cid in running if self._component_booting(cid))
        insts = [k for ss in snap.stacks if set(ss.components) & set(running) for k in instances.running_keys(self, ss.stack.id)]
        return ("R:" + ",".join(running) + ";D:" + ",".join(usable) + ";I:" + ",".join(marks) + ";RR:" + ",".join(rr)
                + ";B:" + ",".join(booting) + ";N:" + ",".join(insts) + ";U:" + radio_start.usb_signature(self)  # U: a stick plugged, pulled or moved
                + ";M:" + "+".join(self.radio_bands())   # a band added or removed reflows the columns -> force a reload
                + ";RM:" + _rm.members_signature(self)   # a member connected, disconnected or removed
                + ";S:" + radio_start.shown_signature(self, snap))  # a Home row's shown state flipped

    def _client_interfaces(self, status, stack_id: str = "", rid: str = "") -> list[dict]:
        """The present endpoints a client connects to (KISS TCP, web UIs, serial PTYs), without the internal transport
        sockets.

        A link must work for the current viewer. A proxied web UI links to its proxy: its loopback upstream is a dead
        link for a remote browser. For any other listener the live socket table decides (`listener_scope`), not the
        saved bind, which a running listener may not have yet: only an "exposed" one sets `remote_ok`, and the template
        then links to `req_host`. With `rid` the page is `<page>@<rid>`, not a sibling's; without one, the component's
        first page of the stack."""
        if status is None:
            return []
        from . import fw_card
        from . import webserver as _ws
        # The status is one component's, so its own page's saved policy decides, not a sibling page's.
        pages = self.stack_web_pages(stack_id) if stack_id else ()
        page = next((p for p in pages if p.component_id == status.component_id
                     and (not rid or p.page_id.rpartition("@")[2] == rid)), None)
        swc = self.config().stackweb.get(page.page_id) if page is not None else None
        try:
            # One /proc read per request, for every component's links.
            snap = self._request_memo(("tcp-listeners",),
                                      self._system.procfs.tcp_listeners)
        except Exception:
            snap = []
        # The page's live proxy, by the Webserver panel's rule: its listener's port and scope, not the saved `swc.port`.
        # A saved Disable whose proxy still listens stays proxied until Apply.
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
            # The live scope of this port: a loopback or absent listener gets no request-host link, a dead one for a
            # remote viewer.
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
                # The link follows the proxy's live port and scope, not the saved `mode`; `pending` marks a difference.
                # The template links by the scope and makes no anchor for an absent proxy.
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
                    entry["link"] = ""               # no dead URL
                    entry["label"] = f"{label} (proxy not active — Apply)"
            out.append(entry)
        return out

    def _component_booting(self, comp_id: str, rid: str | None = None) -> bool:
        """True while a detached post-start runner (e.g. MeshCom's callsign retry) still applies settings to the
        component. `rid` None: any runner; a rid: that radio's or one whose record names no radio."""
        life = self._lifecycle()
        return any(not life._original_ceased(rec) for rec in life.owned_records(comp_id, role="post")
                   if rid is None or rec.get("rid", "") in ("", rid))

    def _daemon_installed(self, dstat) -> bool:
        """`dstat` (the daemon's ComponentStatus) is installed: radio_start.stack_installed (source, binary or RUNNING)."""
        return bool(dstat) and radio_start.stack_installed(self, self.stack(self.stack_of(self.DAEMON_ID)), {self.DAEMON_ID: dstat})

    def radio_overview(self, strays: list | None = None) -> list[dict]:
        """The radio dashboard: one entry per enabled radio, in the hardware list's order (radio_start.overview_entry).
        `strays` gets stray_daemons()'s rows of the same pass."""
        all_ = self._band_entries()
        if strays is not None:
            strays.extend(radio_start.strays(all_))
        bands = {e["band"]: e for e in all_}                           # a stray band has no enabled radio to look it up
        return [radio_start.overview_entry(self, row, bands[row.band]) for row in radios.load(self._paths).radios
                if row.enabled and row.band in bands]

    def stray_daemons(self) -> list[dict]:
        """Each band with a live daemon and no enabled radio in the hardware list, in band order: {band, daemon,
        shared_with, rflogs}."""
        return radio_start.strays(self._band_entries())

    def _band_entries(self) -> list[dict]:
        """The per-band rows radio_overview and stray_daemons are built from: per band of the list, its stacks
        (`entries` by id, running, startable, interactive), its RF logs and daemon dict; then the stray bands."""
        snap = self.build_snapshot()
        live = {cid: st for ss in snap.stacks for cid, st in ss.components.items()}
        dstat = live.get(self.DAEMON_ID)
        daemon_proc = dstat.run_state.value if dstat else "unknown"
        daemon_up = bool(dstat and dstat.run_state in UP_STATES)
        daemon_installed = self._daemon_installed(dstat)
        dvs = {b: self.daemon_view(b) for b in known_bands.ALL}
        # The passive read: a CAD scan on each dashboard load could destroy an arriving frame.
        dch = {b: (self.daemon_channel(b) if dvs[b].reachable else {}) for b in known_bands.ALL}
        # Occupied: reachable, so it may hold the SPI. Usable: RADIO=READY, what the page calls served.
        occupied_bands = [b for b, v in dvs.items() if v.reachable]
        usable_bands = [b for b, v in dvs.items() if v.ready]
        out = []
        _procs = instances.instance_processes(self, self._system.procfs.cmdlines())   # one read for every band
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
                running_up = any(c.id in live and live[c.id].run_state in UP_STATES
                                 for c in s.components if c.band or c.bands)
                # A component that is up says nothing about the band of a multi-band stack: `_runs_on_band` decides for
                # this column.
                up_elsewhere = False
                if running_up and multi:
                    running_up = self._runs_on_band(s.id, band)
                    up_elsewhere = not running_up
                comps = []
                for c in s.components:
                    # the one row schema; the run commands are each radio's card's own
                    comps.append(radio_start.component_row(
                        self, c, note=component_note(live.get(c.id)), version=radio_start.row_version(self, c, live.get(c.id)),
                        state=radio_start.shown_state(self, c, live[c.id].run_state, live[c.id].endpoints)
                        if c.id in live and live[c.id].run_state in UP_STATES else (live[c.id].run_state.value if c.id in live else "unknown"),
                        interfaces=self._client_interfaces(live.get(c.id), s.id),
                        commands=radio_start.commands_by_radio(self, c, band_rids) if c.interactive else {}))
                entry = {"id": s.id, "name": s.name, "main": s.main, "license": s.license,
                         "components": radio_start.relocate_card_interfaces(comps), "multi_band": multi}
                entries[s.id] = entry
                main_comp = s.component(s.main)
                # The component whose command the page shows: the main one, or, when that is a GUI app that cannot run
                # here, the stack's interactive side part (voice's terminal variant on a Lite box).
                if main_comp is not None and not main_comp.interactive:
                    _side = next((c for c in s.components if c.interactive), None)
                    _main_unusable = (
                        (main_comp.gui_optional and any(
                            getattr(r, "gui", False)
                            for r in self._lifecycle().missing_requirements(main_comp)))
                        or (self.needs_display(main_comp) and not self.display_available()))
                    if _side is not None and _main_unusable:
                        main_comp = _side

                # An interactive stack sits in the dropdown until the operator runs it, then as a command block in its
                # band's column.
                if main_comp is not None and main_comp.interactive:
                    # The block stays while the app is up or a shown instance is live: its radio's daemon is ready, or,
                    # for a marker without a radio, its band is usable. Only live instances place it, so a stale marker
                    # adds no column.
                    shown = self.interactive_shown(s.id)
                    up_shown = {r: b for r, b in shown.items() if (daemon_control.read_view(self._system, r).ready if r
                                                                   else (b or min(sbands)) in usable_bands)}
                    active = running_up or bool(up_shown)
                    cols = {b or min(sbands) for b in up_shown.values()}     # empty: the running band's
                    if not active:
                        startable.append(entry)                    # in the dropdown
                        continue
                    if band not in (cols or {self.launch_band(s.id, min(sbands)) if running_up else min(sbands)}):
                        continue                                   # block lives in its own column
                    entry["running"] = running_up
                    # the radios it is live on: radio_overview's cards
                    entry["on_rids"] = sorted(set(up_shown) | {k.partition("@")[2] for k in instances.running_keys(self, s.id)})
                    entry["commands"] = radio_start.commands_by_radio(self, main_comp, band_rids)
                    entry["blocker"] = self.install_blocker(main_comp)
                    interactive.append(entry)
                    continue

                # A running multi-band stack belongs to the columns of the bands it was launched on.
                if multi and running_up:
                    if band not in (self._launch_bands_of(s.id) or {min(sbands)}):
                        continue
                    is_up = True
                elif up_elsewhere:
                    continue          # running on its other band -> not startable here
                elif multi:
                    is_up = False     # not running -> startable on every allowed band
                else:
                    is_up = any(c.id in live and live[c.id].run_state in UP_STATES
                                for c in s.components if c.band == band)
                (running if is_up else startable).append(entry)
            out.append({
                "band": band,
                "stray": False, "shared_with": [], "radios": band_rows,
                "installed_any": any(band in self._declared_bands(s) for s in stacks),   # none: "No stacks installed"
                "daemon": {
                    "reachable": dv.reachable,     # CONF socket answered (daemon live)
                    # Occupied: the daemon may hold the radio's SPI even when RADIO is not READY.
                    "occupied": dv.reachable,
                    "ready": dv.ready,             # ...AND RADIO=READY (serves a usable band)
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
                    # From the daemon's own STATUS, not the saved switch: the +20 dBm banner is about what runs.
                    "high_power": self.high_power_state(band, dv),
                },
                "running": [e for e in running if e["id"] not in {p[0] for p in _procs}]       # told by instance
                           + radio_start.running_instances(self, band, live, _procs),
                "startable": startable,
                "interactive": interactive,
                "rflogs": self._rflogs_for_band(band),
                # Two stacks on one radio fight over the daemon's tuning. One that reaches RF through another is its
                # client, not its rival (_radio_competitors).
                "conflict": self._radio_competitors(
                    running + [e for e in interactive if e.get("running")]),
                "entries": entries,
            })
        # Strays: a daemon live on a band without an enabled radio in the hardware list, kept visible and stoppable.
        # `shared_with`: the active bands the same process serves, which its stop ends too.
        active = list(self.radio_bands())
        active_pids = {b: set(self._daemon_pids_for_band(b)) for b in active}
        for band in known_bands.ALL:
            if band in active:
                continue
            dv, live = dvs[band], [x for x in radio_start.band_radios(self, band) if x["reachable"]]
            if not dv.reachable and not live:
                continue                                   # nothing live on this band
            shared_with = sorted(b for b, pids in active_pids.items()
                                 if pids & set(self._daemon_pids_for_band(band)))
            out.append({
                "band": band, "stray": True, "shared_with": shared_with, "radios": live,   # a card per live radio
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
                    # From the daemon's own STATUS, not the saved switch: the +20 dBm banner is about what runs.
                    "high_power": self.high_power_state(band, dv),
                },
                "running": [], "startable": [], "interactive": [], "conflict": [],
                "rflogs": self._rflogs_for_band(band),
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
