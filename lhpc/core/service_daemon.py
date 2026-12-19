"""ControllerService mixin: the radio daemon a start needs: the bands it serves, who owns a radio, bringing it up.

Adapters import lhpc.core.services only. Split from service_lifecycle_ops.py unchanged."""
from __future__ import annotations

import time

from . import daemon_control, known_bands, radio_start, radios
from . import resources as resources_mod
from .model import UP_STATES, ResourceMode


class DaemonOpsMixin:
    def _daemon_radio_modes(self) -> list:
        """`--radio` mode of every OBSERVED daemon process (by command line). A missing/unknown
        mode is returned as None so callers can treat it conservatively."""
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
        """Radio bands CLAIMED by observed daemon PROCESSES (command-line topology — the authoritative
        ownership signal). `--radio 433` → {433}, `--radio 868` → {868}, any missing/unknown mode →
        conservatively {433, 868}. A CONF socket that is unreachable / UNINITIALIZED / FAILED does NOT
        free the radio — the live process still owns it."""
        bands = set()
        for radio in self._daemon_radio_modes():
            if known_bands.is_known(radio):
                bands.add(radio)
            else:
                bands |= set(known_bands.ALL)       # missing / unknown -> conservative
        return bands

    def _daemon_pids_for_band(self, band: str) -> list[int]:
        """PIDs of daemon instances that serve `band` — those launched with `--radio <band>`. Lets a
        per-band Stop signal only that instance, leaving the other band's daemon running."""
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
                out.append(pid)              # unknown mode -> conservatively serves the band
        return out

    def _direct_radio_owners(self, bands) -> dict:
        """For each band in `bands`, the id of a RUNNING radio-direct owner of that band — a non-daemon
        component holding an EXCLUSIVE `loraham.radio.<band>` claim on the band it is ACTUALLY using.
        Keyed off resource metadata, NOT process names. Bands with no such owner are absent from the
        result. `meshtastic-<band>` and `daemon-<band>` are the same physical radio, so a running
        meshtastic on 868 makes 868 owned; a serve-all daemon start uses this to serve only free bands
        instead of colliding (which would fail-closed and take the working band down too)."""
        want = {b for b in bands if b in known_bands.ALL}
        if not want:
            return {}
        owners: dict[str, str] = {}
        # fresh=True: this runs right AFTER the stop, so a snapshot cached before it
        # would still show the just-stopped owner as running and keep the marker alive.
        for ss in self.build_snapshot(fresh=True).stacks:
            sid = ss.stack.id
            multi = bool(self.stack_bands(sid))
            for c in ss.stack.components:
                if c.id == self.DAEMON_ID:
                    continue                             # the daemon PROVIDES the radio; not a direct owner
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
        """`(kept, skipped)`: the bands a daemon start should actually SERVE, and the bands it SKIPS
        because a running radio-direct stack already owns them (`band -> owner id`). An EXPLICIT
        single-band request (`radio` == '433'/'868') is NEVER arbitrated away — the operator asked for
        that band, so a genuine conflict is surfaced by the normal blocker path, not silently skipped.
        Only a serve-all start (empty `radio`) is arbitrated to the free bands."""
        base = self._daemon_bands(radio)
        if radio in known_bands.ALL:
            return list(base), {}
        owners = self._direct_radio_owners(base)
        kept = [b for b in base if b not in owners]
        return kept, owners

    @staticmethod
    def _daemon_failure_reason(lines) -> str:
        """The typed reason `_ensure_daemon` printed (its last `[BLOCKED]`/`[fail]` line), so the
        start result, and the boot-restore record built from it, name the real cause (e.g. a binary
        artifact behind the manifest) instead of a generic readiness failure."""
        for line in reversed(lines):
            text = line.strip()
            for tag in ("[BLOCKED] ", "[fail] "):
                if text.startswith(tag) and text[len(tag):]:
                    return text[len(tag):]
        return "daemon readiness/TX gating failed"

    def _ensure_daemon(self, life, stack, comp, running, radio, start_sid, *,
                       requested_target: str = "", start_scope: str = "", rid: str = ""):
        """Ensure the daemon is up FOR EACH NEEDED RADIO (`rid`, else each enabled radio of the bands) first.

        "Running" means the radio's CONF socket is reachable, not merely that a
        daemon process exists. The daemon is MULTI-INSTANCE (one independent process
        per radio, with its own sockets), so a daemon serving another radio does not
        block us — we just start a separate instance for each radio we need:
          * serving the radio      -> just SET the needed TX mode (no restart);
          * not serving the radio  -> start its instance with --radio <band> --id <rid>
            (works alongside the instances already serving other radios).
        """
        # Defense-in-depth: never launch the daemon with no hardware configured (the start-path gate
        # already refuses, but a daemon-only/internal caller must fail closed here too).
        if not self.hardware_configured():
            st = radios.load(self._paths)
            why = ("the hardware list does not load: " + "; ".join(st.reasons[:3])) if st.kind == radios.INVALID \
                else "no enabled radio in the hardware list"
            return [f"  [BLOCKED] daemon: {why} (lhpc hardware)"], False, ""
        # Bands this start must make ready — always explicit single band(s) clamped to the active mode
        # (M-1): lhpc never serves an excluded band; it spawns one process per radio of those bands, each
        # an explicit `--radio <band> --id <rid>` process below.
        needed, owned = self._daemon_arbitrated_bands(radio)
        units, why = radio_start.daemon_units(self, needed, rid)      # item 16: `rid` alone, else each radio
        if why:
            return [f"  [BLOCKED] daemon: {why}"], False, ""
        views = {u: daemon_control.read_view(self._system, radio_start.daemon_key(self, u[1] or u[0])) for u in units}
        # Classify each radio from CONF readiness AND process topology. A CONF socket that is
        # unreachable does NOT mean the radio is free: an observed daemon PROCESS may still hold it.
        #   READY (retain) | reachable-not-READY (fail) | CONF-down-but-process-claims-it (fail, do
        #   NOT relaunch/SET) | truly absent (safe to launch).
        claimed = {u for u in units if radio_start.daemon_claimed(self, *u)}
        not_ready = [u for u in units if views[u].reachable and not views[u].ready]
        claimed_down = [u for u in units if not views[u].reachable and u in claimed]
        absent = [u for u in units if not views[u].reachable and u not in claimed]
        on = {b: [u for u in units if u[0] == b] for b in needed}             # a band's own radios name the line
        lab = {u: u[0] if len(on[u[0]]) == 1 else f"{u[0]} ({u[1]})" for u in units}
        lines, ok_all, gate = [], True, ""
        # Band arbitration: skip bands a running radio-direct stack owns (meshtastic-<band> and
        # daemon-<band> are the SAME physical radio) — serve only the free band(s) instead of colliding,
        # which would fail-closed and take the already-working band down too.
        for b in sorted(owned):
            lines.append(f"  [skip] {b} owned by {owned[b]} — daemon serving "
                         f"{'+'.join(needed) if needed else 'no free band'} only")
        if not needed:
            # Every active band is owned by a running radio-direct stack -> clean refusal, no launch.
            lines.append("  [BLOCKED] daemon: all active radio bands are owned by a running radio-"
                         "direct stack — stop it, or start the daemon on a free band")
            return lines, False, ""
        # Note when the hardware list narrows an all-bands request (only when nothing was arbitrated
        # away — the skip line already explains a band-owned narrowing).
        if (radio or "") == "" and not owned and set(needed) != set(known_bands.ALL):
            lines.append(f"  [note] the hardware list serves {'+'.join(needed)}")
        for u in not_ready:
            ok_all, b = False, lab[u]
            # A bare RADIO=FAILED leaves the operator with nothing to do (a MeshCom start
            # blocked on it for an hour). Name the two causes that actually produce it on this
            # hardware: another process clocking the SHARED SPI bus while the daemon probes the chip
            # (the daemon's /run/lock/loraham serialises its own instances, never a foreign binary),
            # and an RF front-end wedged from an earlier run — which only a power cycle clears.
            lines.append(f"  [fail] daemon on {b}: reachable but RADIO="
                         f"{views[u].radio_state or 'unknown'} (not READY) — dependent launch blocked")
            lines.append(f"    | {self._radio_not_ready_hint(u[0])}")
        for u in claimed_down:
            ok_all, b = False, lab[u]
            lines.append(f"  [fail] daemon on {b}: CONF socket unreachable but a daemon process still holds the radio — not "
                         f"relaunched (run 'lhpc stack restart daemon{'@' + u[1] if u[1] else ''}', then start the stack again)")
        failed: set = set()
        if absent:
            # The daemon takes this separate path: the same start readiness as the generic start,
            # whether the daemon itself or a dependent stack asked for it.
            if (_why := self.install_blocker(comp)):
                lines.append(f"  [BLOCKED] daemon: {_why}")
                return lines, False, ""
            # Start ONE instance for EACH missing radio — lhpc NEVER launches `--radio
            # both` (a mode the operator may still start manually); it runs an independent
            # `--radio <band> --id <rid>` per radio. The TX mode is applied LIVE once the socket is up.
            # I5 (A §1): one at a time, each READY or failed before the next; a failure stops no other.
            for u in absent:
                if not radio_start.ensure_radio(self, life, stack, comp, u, lab[u], lines,
                                                requested_target=requested_target, start_scope=start_scope):
                    failed.add(u)
        # Apply, once per radio that is now READY (retained, or started and verified above; the
        # failed radios were reported above and are skipped).
        for u in units:
            b = u[0]
            if u in not_ready or u in claimed_down or u in failed:
                continue                      # failed radios: no retain, no CONF SET
            if u not in absent:               # retained; a started radio was verified above
                lines.append(f"  [ok] daemon already serving {lab[u]}")
                # A band already serving ANOTHER running stack must NOT be reconfigured — a daemon
                # (re)start in a new mode (e.g. FSK) must never disrupt a client already using this
                # band (its config is whatever that client needs). Freshly-started bands still get
                # this start's params applied.
                others, own = radio_start.radio_clients(self, u[1], start_sid)    # G1-C18: on this radio
                if others:
                    lines.append(f"  [keep] {b} in use by {', '.join(others)} — daemon "
                                 f"config left unchanged")
                    continue
                # The SAME rule for THIS stack's own running components. The params below are
                # applied once before a stack's components start, and the app then sets the same
                # values again or its own; when a component is ALREADY running on this band it does
                # not set them again, so re-applying would move the radio off the frequency that app
                # tuned — the band goes silent while every status still reads healthy, and only a
                # restart of the app recovers it. Starting a second component (kiss-serial next to
                # a running kiss-tnc) must therefore leave the band's config alone.
                if own:
                    lines.append(f"  [keep] {b} already served for '{start_sid}' — daemon "
                                 f"config left unchanged")
                    continue
            plines, tx_ok, pgate = self._apply_stack_daemon_params(start_sid, b, u[1])
            lines.extend(plines)
            if pgate:
                gate = gate or pgate            # the stack's config, not the daemon: not a failure here
            else:
                ok_all = ok_all and tx_ok
        return lines, ok_all and not failed, gate

    def _verify_band_up(self, band: str) -> bool:
        """Poll a band's CONF socket until the daemon reports RADIO=READY, up to the
        verify timeout. A reachable daemon that is still UNINITIALIZED or FAILED is NOT
        up: the radio inits asynchronously, so we wait for readiness (not mere socket
        reachability). With the timeout disabled (tests) it is a single bounded check."""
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
        """Radio band(s) the RUNNING components of a snapshot stack actually use: the
        effective band for a band-switchable stack, else the components' declared bands."""
        if self.stack_bands(ss.stack.id):                  # band-switchable -> running band
            eb = self._effective_band(ss.stack.id)
            return {eb} if eb else set()
        return {c.band for c in run_comps if c.band}

    def _band_used_by_others(self, target: str, band: str) -> list[str]:
        """Running daemon-client stacks OTHER than `target`'s own on `band` — the rule `_ensure_daemon`
        keeps a band's config by. A client's daemon-param apply and TX test refuse such a band."""
        sid = self._owner_stack_id(target)
        daemon_sid = self.stack_of(self.DAEMON_ID) or "daemon"
        return [d for d in self.stop_dependents(daemon_sid, bands={band}) if d != sid]
