"""ControllerService mixin: restart markers, which saved config a running instance has not read yet.

Adapters import lhpc.core.services only. Split from service_params.py unchanged."""
from __future__ import annotations

from . import instances as _instances
from . import restart_required as _rr
from .config import REMOVE
from .service_params import _UNREAD


class RestartMarkerMixin:

    def _restart_marker_target(self, target, sid, band, cfg_band, params, modes, live_seen, inst=None):
        """The config-transaction target ("state", marker path, renderer, mode) that keeps the
        DURABLE restart-required marker in step with a config change of `params`
        (`(kind, component, param, post-save value)`), decided INSIDE the transaction — shared by
        a Settings save and a reset. Fills `modes` with the apply-modes of what changes and
        `live_seen["v"]` with the live consumer it probed."""
        mkey = _instances.key(sid, inst if getattr(inst, "rid", "") else _instances.copy_of(self, sid, band=cfg_band)[0])  # K5
        def _render_marker(_paths, tgt=target, _sid=mkey, _band=band, _cfg=cfg_band,
                           _params=tuple(params)):
            id_recs = {(r["kind"], r["comp"], r["name"]): r
                       for r in self._identity_fields(tgt, inst)}

            def _post_effective(kind, c, p, v) -> str:
                """What the stack will ACTUALLY use once this value is stored. A cleared
                identity does not become empty — a licensed one falls back to the global
                callsign (comparing the pre-save EFFECTIVE value against the RAW
                submitted blank marked an identity change where the running process still
                matches the resulting configuration)."""
                raw = str(v)
                rec = id_recs.get(("run" if kind == "r" else "file", c.id, p.name))
                if rec is not None and not raw.strip():
                    return (self.inheritable_global(rec)[0]
                            if rec["enforce"] == "licensed" else "")
                return raw

            def _pre_effective(kind, c, p) -> str:
                """What the stack uses RIGHT NOW — resolved the same way as the post-save
                value, so the two sides of the comparison mean the same thing — otherwise
                the stored side went through `{callsign}` substitution (the RAW global) while
                the submitted side went through inheritance (the VALIDATED global), so with a
                SSID-bearing or lowercase global a save that wrote nothing still flagged the stack
                restart-required and told the operator to restart."""
                rec = id_recs.get(("run" if kind == "r" else "file", c.id, p.name))
                stored = self._stored_param_value(
                    tgt, "run" if kind == "r" else "file", c.id, p.name, _band, inst)
                if rec is not None and not stored.strip():
                    return (self.inheritable_global(rec)[0]
                            if rec["enforce"] == "licensed" else "")
                if rec is not None:
                    return stored
                return self._resolved_param_value(
                    tgt, "run" if kind == "r" else "file", c.id, p.name, _band, inst)
            def _key(c, p) -> str:
                """Which stored value a launch value belongs to: the store's band, the component, the param."""
                return f"{_cfg or ''}|{c.id}|{p.name}"

            # F-M1: the marker claims "saved settings differ from the running stack", so a
            # save that brings a value BACK to its recorded launch value takes that param
            # off the marker, and the marker goes when nothing is left. Only a value the
            # marker recorded itself can be restored (see restart_required.merged_payload).
            cur = self.restart_required(_sid)
            cur = None if cur is not None and cur.get("unsafe") else cur
            tracked = dict((cur or {}).get("launched") or {})
            restored = {_key(c, p) for kind, c, p, v in _params
                        if _key(c, p) in tracked
                        and _post_effective(kind, c, p, v) == tracked[_key(c, p)]}
            changed = [(kind, c, p) for kind, c, p, v in _params
                       if _key(c, p) not in restored
                       and _pre_effective(kind, c, p) != _post_effective(kind, c, p, v)]
            modes.update(p.apply_mode for _k, _c, p in changed)
            live_modes = {p.apply_mode for _k, _c, p in changed} & {"restart", "build"}
            if restored:
                left = {k: v for k, v in tracked.items() if k not in restored}
                gone = {_rr.key_name(k) for k in restored} - {_rr.key_name(k) for k in left}
                cur = {**cur, "params": [n for n in cur["params"] if n not in gone],
                       "launched": left}

            def _unmarked():
                """The answer when this save adds nothing to the marker: leave it as it is,
                or write it reduced by what was restored, or remove it when nothing is left."""
                if not restored:
                    return None
                if not cur["params"]:
                    return REMOVE                 # the stack runs what is saved again
                return self.restart_marker_payload(_sid, [], cur.get("band", ""),
                                                   mode=cur["mode"], current=cur)

            if not live_modes:
                return _unmarked()                # nothing that needs a restart changed
            live, live_band = self.active_config_consumer(sid, fresh=True, inst=inst)    # K6: the instance's consumers
            live_seen["v"] = live          # reused by the apply hints — never probed twice
            if not live:
                return _unmarked()                # nobody is reading this configuration
            marked = [(k, c, p) for k, c, p in changed if p.apply_mode in live_modes]
            marker_band = _cfg or live_band                 # K6: the instance's own band (its consumers, its store)
            if not marked:
                return _unmarked()
            names = sorted(p.name for _k, _c, p in marked)
            return self.restart_marker_payload(
                _sid, names, marker_band,
                mode="build" if any(p.apply_mode == "build" for _k, _c, p in marked)
                else "restart", current=cur,
                launched={_key(c, p): _pre_effective(k, c, p) for k, c, p in marked})
        return ("state", _rr.marker_path(self._paths, mkey), _render_marker, 0o600)

    # ---- durable restart-required state (schema, read, merge, clear: restart_required.py) ------

    def active_config_consumer(self, stack_id: str, *, fresh: bool = False, inst=None) -> tuple[bool, str]:
        """Is this stack a LIVE consumer of its saved configuration, and on which band?

        ONE predicate for every writer that must warn "the running thing no longer matches
        what is saved" — the global identity setter AND ordinary config/identity saves
        (they disagreed, so changing a local callsign while Voice ran as the
        Lite TUI fallback saved silently and left the presented app on the old identity).
        Running main -> its running band. Otherwise a stack whose GUI fallback is what runs
        HERE and whose interactive marker is presented -> that marker's band."""
        if fresh:
            # Authoritative recheck UNDER the transaction lock: drop any snapshot this same
            # operation cached before it acquired the lock (a stack that went live
            # while the save queued for the exclusive lock was committed with no marker).
            self.build_snapshot(fresh=True)
        st = self.stack(stack_id)
        main = st.main_component if st is not None else None
        rid = getattr(inst, "rid", "")
        # K6: an instance's save asks about THAT instance: its own process or record, else (below) the presented
        # command / GUI fallback on its band (the interactive marker is per stack until it is per instance)
        if (_instances.instance_runs(self, main, inst, inst.band)
                or (self.stack_running(stack_id) and _instances.unclaimed(self, main))      # fail-safe: maybe this one
                if rid and main is not None and main.process is not None else self.stack_running(stack_id)):
            return True, (inst.band if rid else self._effective_band(stack_id, ""))
        # An INTERACTIVE main whose command has been prepared and presented is a live consumer too:
        # the operator can still run it, and it carries the identity that was generated FOR it
        # (Chat fell through this gap — its presented command kept the old callsign
        # while the store said something else, with no warning). Voice's GUI fallback is the same
        # situation reached by another route.
        if st is not None and (getattr(main, "interactive", False) or self.gui_fallback_active(st)) \
                and (ib := self.interactive_shown(stack_id, inst)):    # K7: the instance's own marker
            return True, (ib.popitem()[1] if len(set(ib.values())) == 1 else "")   # G1-K8A 8: several bands -> ""
        return False, ""

    def restart_marker_payload(self, sid: str, params, band: str,
                               mode: str = "restart", current=_UNREAD,
                               launched: dict | None = None) -> str:
        """The MERGED restart-marker JSON for `sid` — called from inside the config transaction,
        so it merges with the marker committed RIGHT NOW (or with `current`, when the caller
        already read it inside the same transaction and adjusted it). The one caller that must
        instead leave an unreadable marker untouched (the global identity setter) checks for
        that itself."""
        cur = self.restart_required(sid) if current is _UNREAD else current
        return _rr.merged_payload(cur, sid, params, band, mode, launched=launched)

    def restart_required(self, stack_id: str) -> dict | None:
        """The durable restart-required marker, tri-state (None / dict / safe-side unsafe dict):
        set atomically with a config save that changed restart/build-mode params while the stack
        ran; cleared on a verified stop or a successful start/restart. Never cleared by a read. A bare stack id (K5)
        reads its instances' markers, the first set one (an old bare-key file is ignored, as no start clears it);
        `<stack>@<rid>` and the daemon's keys read their own."""
        if "@" in stack_id or self.stack(stack_id) is None or self._is_daemon_target(stack_id):
            return _rr.read_marker(self._paths, stack_id)
        return next((m for k in _instances.keys(self, stack_id) if (m := _rr.read_marker(self._paths, k)) is not None), None)

    def restart_required_stacks(self) -> list:
        """All stacks currently flagged restart-required — including SAFE-SIDE unsafe markers
        (for the dashboard + CLI status + dash signature)."""
        return [k for s in self.stacks() for k in dict.fromkeys([*_instances.keys(self, s.id), *_instances.marker_keys(self, s.id)])
                if ("@" in k or self._is_daemon_target(k)) and self.restart_required(k) is not None]   # a radio daemon's too
