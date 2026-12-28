"""ControllerService mixin: the radio daemon a start needs: the bands it serves, who owns a radio, bringing it up."""
from __future__ import annotations

import time

from . import daemon_control, daemon_params, known_bands, radio_start, radios
from . import resources as resources_mod
from .model import UP_STATES, ResourceMode


class DaemonOpsMixin:
    def _daemon_radio_modes(self) -> list:
        """The `--radio` mode of each observed process whose program is `loraham_daemon`; None where its command line
        has none."""
        import posixpath
        modes = []
        for argv in self._system.procfs.cmdlines().values():
            if not argv or posixpath.basename(argv[0]) != "loraham_daemon":
                continue
            radio = None
            for i, tok in enumerate(argv):
                if tok == "--radio" and i + 1 < len(argv):
                    radio = argv[i + 1]
                elif tok.startswith("--radio="):
                    radio = tok.split("=", 1)[1]
            modes.append(radio)
        return modes

    def _daemon_claimed_bands(self) -> set:
        """The bands that the observed daemon processes claim by their `--radio`; a missing or unknown mode claims every
        band. A process holds its radio also while its CONF socket does not answer."""
        bands = set()
        for radio in self._daemon_radio_modes():
            if known_bands.is_known(radio):
                bands.add(radio)
            else:
                bands |= set(known_bands.ALL)
        return bands

    def _daemon_pids_for_band(self, band: str) -> list[int]:
        """The pids of the daemon processes that serve `band`: launched with `--radio <band>` or without a known
        mode."""
        import posixpath
        out = []
        for pid, argv in self._system.procfs.cmdlines().items():
            if not argv or posixpath.basename(argv[0]) != "loraham_daemon":
                continue
            radio = None
            for i, tok in enumerate(argv):
                if tok == "--radio" and i + 1 < len(argv):
                    radio = argv[i + 1]
                elif tok.startswith("--radio="):
                    radio = tok.split("=", 1)[1]
            if radio == band or radio not in known_bands.ALL:
                out.append(pid)
        return out

    def _direct_radio_owners(self, bands) -> dict:
        """{band: component id} of the running components, the daemon excepted, that claim a radio of `bands`
        exclusively and run on that band; one whose band is unknown counts on each band of its stack. A band without
        such an owner is absent."""
        want = {b for b in bands if b in known_bands.ALL}
        if not want:
            return {}
        owners: dict[str, str] = {}
        # fresh: a cached snapshot can show an owner that has stopped since as running.
        for ss in self.build_snapshot(fresh=True).stacks:
            sid = ss.stack.id
            multi = bool(self.stack_bands(sid))
            for c in ss.stack.components:
                if c.id == self.DAEMON_ID:
                    continue                             # the daemon provides the radio: no direct owner
                if ss.components[c.id].run_state not in UP_STATES:
                    continue
                if multi:
                    active = self._live_bands(sid, c.band)
                else:
                    active = {c.band} if c.band else set()
                for r in c.resources:
                    if r.mode == ResourceMode.EXCLUSIVE and r.key.startswith("loraham.radio."):
                        rb = resources_mod.radio_band(r.key)
                        if rb in want and rb in active and rb not in owners:
                            owners[rb] = c.id
        return owners

    def _daemon_arbitrated_bands(self, radio: str = ""):
        """(bands to serve, {band: owner id}) of a daemon start. Without `radio`, the bands whose radio a running
        component owns directly are left out; with an explicit `radio` nothing is."""
        base = self._daemon_bands(radio)
        if radio in known_bands.ALL:
            return list(base), {}
        owners = self._direct_radio_owners(base)
        kept = [b for b in base if b not in owners]
        return kept, owners

    @staticmethod
    def _daemon_failure_reason(lines) -> str:
        """The text of the last `[BLOCKED]` or `[fail]` line of `_ensure_daemon`, so that the start's result names the
        cause."""
        for line in reversed(lines):
            text = line.strip()
            for tag in ("[BLOCKED] ", "[fail] "):
                if text.startswith(tag) and text[len(tag):]:
                    return text[len(tag):]
        return "daemon readiness/TX gating failed"

    def _ensure_daemon(self, life, stack, comp, running, radio, start_sid, *,
                       requested_target: str = "", start_scope: str = "", rid: str = ""):
        """Make the daemon ready on each radio the start needs: `rid` alone, else each enabled radio of its bands.
        Returns (lines, ok, gate); `gate` names a refusal by the stack's own config.

        One process per radio: one that is ready stays up and gets at most the stack's daemon params; a missing one is
        started with `--radio <band> --id <rid>` beside the others."""
        # The start refuses this as well; here for a caller that did not pass that check.
        if not self.hardware_configured():
            st = radios.load(self._paths)
            why = ("the hardware list does not load: " + "; ".join(st.reasons[:3])) if st.kind == radios.INVALID \
                else "no enabled radio in the hardware list"
            return [f"  [BLOCKED] daemon: {why} (lhpc hardware)"], False, ""
        needed, owned = self._daemon_arbitrated_bands(radio)
        units, why = radio_start.daemon_units(self, needed, rid)
        if why:
            return [f"  [BLOCKED] daemon: {why}"], False, ""
        views = {u: daemon_control.read_view(self._system, radio_start.daemon_key(self, u[1] or u[0])) for u in units}
        # A radio whose CONF socket does not answer is not free while a daemon process holds it. Ready: kept. Answering
        # but not ready, or held without an answer: fails, with no relaunch and no SET. Else: started.
        claimed = {u for u in units if radio_start.daemon_claimed(self, *u)}
        not_ready = [u for u in units if views[u].reachable and not views[u].ready]
        claimed_down = [u for u in units if not views[u].reachable and u in claimed]
        absent = [u for u in units if not views[u].reachable and u not in claimed]
        on = {b: [u for u in units if u[0] == b] for b in needed}
        lab = {u: u[0] if len(on[u[0]]) == 1 else f"{u[0]} ({u[1]})" for u in units}
        lines, ok_all, gate = [], True, ""
        # A direct owner and the daemon on its band drive the same radio, so only the free bands are served.
        for b in sorted(owned):
            lines.append(f"  [skip] {b} owned by {owned[b]} — daemon serving "
                         f"{'+'.join(needed) if needed else 'no free band'} only")
        if not needed:
            lines.append("  [BLOCKED] daemon: all active radio bands are owned by a running radio-"
                         "direct stack — stop it, or start the daemon on a free band")
            return lines, False, ""
        # Say when the hardware list narrows an all-bands request; a band with an owner has its own line above.
        if (radio or "") == "" and not owned and set(needed) != set(known_bands.ALL):
            lines.append(f"  [note] the hardware list serves {'+'.join(needed)}")
        for u in not_ready:
            ok_all, b = False, lab[u]
            # RADIO=FAILED alone gives the operator nothing to do, so a hint names the likely cause.
            lines.append(f"  [fail] daemon on {b}: reachable but RADIO="
                         f"{views[u].radio_state or 'unknown'} (not READY) — dependent launch blocked")
            lines.append(f"    | {self._radio_not_ready_hint(u[0])}")
        for u in claimed_down:
            ok_all, b = False, lab[u]
            lines.append(f"  [fail] daemon on {b}: CONF socket unreachable but a daemon process still holds the radio — not "
                         f"relaunched (run 'lhpc stack restart daemon{'@' + u[1] if u[1] else ''}', then start the stack again)")
        failed: set = set()
        if absent:
            # The daemon does not take the generic start path, so the install check is made here too.
            if (_why := self.install_blocker(comp)):
                lines.append(f"  [BLOCKED] daemon: {_why}")
                return lines, False, ""
            # One at a time: each is ready or failed before the next, and a failure does not stop the others.
            for u in absent:
                if not radio_start.ensure_radio(self, life, stack, comp, u, lab[u], lines,
                                                requested_target=requested_target, start_scope=start_scope):
                    failed.add(u)
        # The daemon params, for each radio that is ready now: this start's stack's, or those of the one that runs there.
        for u in units:
            b = u[0]
            if u in not_ready or u in claimed_down or u in failed:
                continue                      # reported above
            sid, (others, own) = start_sid, radio_start.radio_clients(self, u[1], start_sid)
            if u not in absent:               # it ran before this start
                lines.append(f"  [ok] daemon already serving {lab[u]}")
                # Another running stack on this radio keeps the daemon config it needs.
                if others:
                    lines.append(f"  [keep] {b} in use by {', '.join(others)} — daemon config left unchanged")
                    continue
                # The same for this stack's own running components: an app sets its radio params when it connects (the same
                # values again, or its own), so a set here could move the radio off the app's frequency.
                if own:
                    lines.append(f"  [keep] {b} already served for '{start_sid}' — daemon config left unchanged")
                    continue
            elif clients := [d for d in others if daemon_params.is_client(d.partition("@")[0])]:
                sid, keeps = daemon_params.running_client(clients, start_sid)
                lines.append(f"  [keep] {b}{keeps}")
                own = True
            plines, tx_ok, pgate = self._apply_stack_daemon_params(sid, b, u[1], own)
            lines.extend(plines)
            if pgate:
                gate = gate or pgate            # the stack's config refuses, not the daemon: no failure here
            else:
                ok_all = ok_all and tx_ok
        return lines, ok_all and not failed, gate

    def _verify_band_up(self, band: str) -> bool:
        """Wait up to the verify timeout until the daemon reports RADIO=READY. An answering CONF socket alone is not
        enough, as the radio starts asynchronously. With the timeout at 0 (tests) it is one check."""
        if self.DAEMON_VERIFY_TIMEOUT_S <= 0:
            return daemon_control.read_view(self._system, radio_start.daemon_key(self, band)).ready
        waited = 0.0
        while waited < self.DAEMON_VERIFY_TIMEOUT_S:
            time.sleep(self.DAEMON_VERIFY_POLL_S)
            waited += self.DAEMON_VERIFY_POLL_S
            if daemon_control.read_view(self._system, radio_start.daemon_key(self, band)).ready:
                return True
        return False

    def _active_bands_of(self, ss, run_comps) -> set:
        """The bands that the running components of a snapshot stack use: the effective band of a band-switchable stack,
        else the declared bands."""
        if self.stack_bands(ss.stack.id):
            eb = self._effective_band(ss.stack.id)
            return {eb} if eb else set()
        return {c.band for c in run_comps if c.band}

    def _band_used_by_others(self, target: str, band: str) -> list[str]:
        """The running daemon clients on `band`, or on an unknown band, without `target`'s own stack."""
        sid = self._owner_stack_id(target)
        daemon_sid = self.stack_of(self.DAEMON_ID) or "daemon"
        return [d for d in self.stop_dependents(daemon_sid, bands={band}) if d != sid]
