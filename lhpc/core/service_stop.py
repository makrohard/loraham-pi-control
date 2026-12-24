"""ControllerService mixin: stop and restart, their dependents and optional components, and the band release."""
from __future__ import annotations

import time

from . import commands, instances, known_bands, radio_start, reslock
from . import openhop_store as _ohs
from . import restart_required as _rr
from . import reticulum_interfaces as _ri
from . import reticulum_members as _rm
from .model import UP_STATES, ComponentKind
from .outcomes import CompResult, Outcome, applied_ok
from .paths import PathContainmentError
from .service_base import ActionResult, AdmissionRefused, SourceTxnBlocked
from .service_lifecycle_ops import _daemon_presence
from .snapshot_memo import invalidates_snapshot


class StopOpsMixin:

    def _uncertain_daemon_dependents(self, target: str) -> list[str]:
        """The other running band-switchable stacks that depend on `target` and whose band is unknown: a per-band daemon
        stop must not guess it."""
        tstack = self.stack(target)
        if tstack is None:
            return []
        member_ids = {c.id for c in tstack.components}
        out = []
        for ss in self.build_snapshot().stacks:
            if ss.stack.id == tstack.id:
                continue
            run_comps = [c for c in ss.stack.components if ss.components[c.id].run_state in UP_STATES]
            if not run_comps:
                continue
            if not any(d in member_ids for c in ss.stack.components for d in c.depends_on):
                continue
            if self.stack_bands(ss.stack.id) and not self._effective_band(ss.stack.id):
                out.append(ss.stack.id)
        return out

    def stop_dependents(self, target: str, bands=None) -> list[str]:
        """The running stacks that depend on a component of `target`, which a stop of it would orphan. With `bands`,
        only those on one of these bands or on an unknown one."""
        tstack = self.stack(target)
        if tstack is None:
            return []
        member_ids = {c.id for c in tstack.components}
        want = set(bands) if bands else None
        out = []
        for ss in self.build_snapshot().stacks:
            if ss.stack.id == tstack.id:
                continue
            run_comps = [c for c in ss.stack.components
                         if ss.components[c.id].run_state in UP_STATES]
            if not run_comps:
                continue
            if not any(d in member_ids for c in ss.stack.components for d in c.depends_on):
                continue
            if want is not None:
                dep_bands = self._active_bands_of(ss, run_comps)
                if dep_bands and not (dep_bands & want):
                    continue
            out.append(ss.stack.id)
        return out

    def _daemon_bands_to_release(self, stk, sid, active_bands, inst=None, exclude=()) -> tuple[str, list]:
        """(daemon stack id, bands) that a stopping client stack releases: those of `active_bands` where the daemon
        still runs and no other running dependent needs it. No bands for the daemon stack itself and for a stack that
        does not use the daemon."""
        daemon_sid = next((s.id for s in self.stacks() if s.main == self.DAEMON_ID), None)
        rid = commands.own_rid(inst)      # an instance releases its radio's daemon, judged by its own backend
        stk = instances.stack_as(self, stk, (lambda s, st, c: {instances.backend_of(s, st.id, c, rid)}) if rid
                                 else instances.live)                 # else by the backends it runs with
        if stk is None or not daemon_sid or sid == daemon_sid:
            return daemon_sid or "", []
        if not any(self.DAEMON_ID in (c.depends_on or ()) for c in stk.components):
            return daemon_sid, []
        release = []
        for b in sorted(bb for bb in active_bands if bb in known_bands.ALL):
            others = [d for d in self.stop_dependents(daemon_sid, bands={b}) if d not in exclude and ((d != sid and not rid) or (rid and (
                (ri := instances.running_insts(self, d)) is None or any(commands.own_rid(i) == rid for i in ri if d != sid))))]
            if not others and (self.daemon_view(b, rid).reachable or radio_start.own_daemon_runs(self, rid or b)):
                release.append(b)
        return daemon_sid, release

    def _member_daemons_to_release(self, stk, sid, members, exclude=()) -> list[tuple]:
        """[(rid, daemon stack id, bands)]: the node members' daemons that the owner's Stop releases, each on its
        radio's band by the rule of the member's own Stop."""
        out = []
        for m in members:
            mi = radio_start.daemon_inst(m)
            mb = instances.radio_band(self, sid, mi)[0]
            dsid, rel = self._daemon_bands_to_release(stk, sid, {mb} if mb else set(), mi, exclude=exclude)
            if rel:
                out.append((m, dsid, rel))
        return out

    def _dep_stacks_to_release(self, stk, sid) -> list[str]:
        """The dependency stacks of `stk` that run and that no other running stack needs. The daemon is not among them:
        it is released by band (`_daemon_bands_to_release`)."""
        if stk is None:
            return []
        daemon_sid = next((s.id for s in self.stacks() if s.main == self.DAEMON_ID), None)
        dep_sids: list[str] = []
        for c in stk.components:
            for d in (c.depends_on or ()):
                dsid = self.stack_of(d)
                if (dsid and dsid not in dep_sids and dsid != sid and dsid != daemon_sid
                        and self.stack(dsid) is not None):
                    dep_sids.append(dsid)
        out = []
        for dsid in dep_sids:
            ss = next((s for s in self.build_snapshot().stacks if s.stack.id == dsid), None)
            if ss is None or not any(ss.components[c.id].run_state in UP_STATES
                                     for c in ss.stack.components):
                continue
            if [d for d in self.stop_dependents(dsid) if d != sid]:
                continue
            out.append(dsid)
        return out

    @invalidates_snapshot
    def stop(self, target: str, apply: bool = False, cascade: bool = False,
             band: str = "", release_daemon: bool = True, auto_install_ctx=None,
             *, _operator: bool = True, inst=None, _node_rides: bool = False) -> ActionResult:
        """Stop a target, or plan it with `apply=False`. The apply holds the lifecycle locks, with `cascade` also the
        dependents'. `release_daemon=False` is internal: a dependent's stop in a cascade leaves the daemon to the outer
        stop."""
        band = band or (inst.band if commands.own_rid(inst) and self._is_daemon_target(target) else "")
        if (_r := self._controller_refusal(target) or self.band_refusal(target, band, "stop")) is not None:
            return _r
        if auto_install_ctx is not None:
            ctx_err = self._auto_install_ctx_error(auto_install_ctx, set())
            if ctx_err:
                return ActionResult(False, f"Refusing to stop '{target}': {ctx_err}")
        # A daemon stop always cascades. Set before the locks are taken, so that they cover the dependents.
        _sid0 = self.stack_of(target)
        _stk0 = self.stack(_sid0) if _sid0 else None
        if _stk0 is not None and _stk0.main == self.DAEMON_ID:
            cascade = True
        slot0, _whole = (_app := _stk0 is not None and _stk0.main != self.DAEMON_ID) and inst is None, inst is None or _app   # each app instance has its own intent
        if not apply:
            return self._stop_impl(target, apply=False, cascade=cascade, band=band,
                                   release_daemon=release_daemon, inst=instances.copy_of(self, _sid0, band=band)[0] if slot0 else inst,
                                   _node_rides=_node_rides)
        try:
            with self._lifecycle_guard("stop", target, band, cascade=cascade, inst=inst):
                inst = instances.copy_of(self, _sid0, band=band)[0] if slot0 else inst      # resolved again under the lock
                res = self._stop_impl(target, apply=True, cascade=cascade, band=band,
                                      release_daemon=release_daemon, _operator=_operator and _whole, inst=inst,
                                      _node_rides=_node_rides)
                # The stop intent keeps boot restore from starting the stack again. Only an operator's stop of a whole
                # stack writes it: internal stops pass `_operator=False`, as they stop what the operator did not name. A
                # per-band stop of the daemon writes none; a client's stop with its band, as the console sends it, does.
                # It is written when the stop is verified, found nothing to stop, or left a component of the target
                # itself unverified. A dependent's unverified row does not count: the daemon can still run. A refused
                # stop writes none, so a running stack stays in the restore.
                if (_operator and not (band and self._is_daemon_target(target))
                        and self.stack(target) is not None
                        and (res.ok
                             or any(r.action == "stop" and r.outcome == Outcome.UNVERIFIED
                                    and (self.stack_of(r.component) or r.stack) == target
                                    for r in (res.results or ())))):
                    self._write_stop_intent([instances.key(target, inst)])
                return res
        except (reslock.ResourceBusy, reslock.LockOpenError) as exc:      # held, or not to be opened (a read-only disk)
            return ActionResult(False, f"Cannot stop '{target}': {exc}", next_commands=[f"lhpc status {target}"])

    def _stop_impl(self, target: str, apply: bool = False, cascade: bool = False,
                   band: str = "", release_daemon: bool = True,
                   _operator: bool = False, inst=None, _node_rides: bool = False) -> ActionResult:
        items, err = self._resolve(target)
        if err:
            return ActionResult(False, err, next_commands=["lhpc list"])
        life = self._lifecycle()
        # Stop in reverse start order.
        items = list(reversed(items))
        _sid = self.stack_of(target)
        _stk = self.stack(_sid) if _sid else None
        # Only a whole-stack stop releases what other stacks share: the release helpers leave the target's own stack
        # out, so after a component's stop they would release what its siblings still use.
        _target_is_stack = self.stack(target) is not None
        target_is_daemon = bool(_stk and _stk.main == self.DAEMON_ID)
        # A client cannot work without the daemon, so a daemon stop always cascades.
        if target_is_daemon:
            cascade = True
        # The bands this stop takes down: the process of the requested band can serve another one too.
        _daemon_band_stop = bool(target_is_daemon and band in known_bands.ALL)
        stopped_bands = self._operation_bands(target, band, "", "stop") if _daemon_band_stop else None
        other_bands = sorted((stopped_bands or set()) - {band}) if _daemon_band_stop else []
        # A running dependent whose band is unknown blocks a per-band daemon stop before anything is stopped.
        if _daemon_band_stop:
            uncertain = self._uncertain_daemon_dependents(_sid or target)
            if uncertain:
                results = [CompResult(component=d, stack=d, action="stop", outcome=Outcome.BLOCKED,
                    summary="active radio band unknown — cannot safely stop the daemon "
                            "for one band; stop it explicitly first")
                    for d in uncertain]
                det = [f"  [blocked] dependent '{d}': active radio band unknown — daemon and all "
                       "dependents left untouched" for d in uncertain]
                return ActionResult(False, f"Per-band daemon stop for '{target}' ({band}) blocked — "
                                    f"dependent(s) with unknown active band: {', '.join(uncertain)}",
                                    details=det, results=tuple(results),
                                    next_commands=[f"lhpc status {target}"])
        # For the daemon: the dependents on the radios or bands that stop.
        dependents = radio_start.daemon_dependents(self, _sid or target, (band if _daemon_band_stop else "") if target_is_daemon else None, inst, stopped_bands)
        if _node_rides and target_is_daemon:   # a restart's daemon stop leaves the Reticulum node as it is
            dependents = [d for d in dependents if d.partition("@")[0] != _ri.STACK_ID]
        _rid = commands.own_rid(inst)
        # A node member's stop detaches it: the process is the owner's. A member is one by its settings or its record,
        # or a radio without a node record of its own while the node runs on another. The owner's verified stop removes
        # the node's member records (below).
        _member = bool(_rid) and self.stack_of(target) == _ri.STACK_ID and bool(
            instances.member_of(self, _ri.STACK_ID, _rid) or _rm.member_record(self, _rid)
            or (_rm.owner_record(self) is not None and not [
                r for r in life.owned_records(_ri.NODE_ID, role=None, rid=_rid) if not r.get(instances.MEMBER_OF)]))
        _owner = not _member and self.stack_of(target) == _ri.STACK_ID and (_o := _rm.owner_record(self)) is not None \
            and _o.get("rid") == _rid and any(c.id == _ri.NODE_ID for _, c in items)   # a node stop, not MeshChat's alone
        _mem = _rm.owner_members(self, _rid) if _owner else []        # read before the stop: it removes their records
        # A member's whole-stack stop: the node and what its own records name, not the owner's clients (MeshChat).
        if _member and _target_is_stack:
            items = [(s, c) for s, c in items if c.id == _ri.NODE_ID or life.owned_records(c.id, rid=_rid)]
        # A systemd service that lhpc does not run itself: the operator stops it as root.
        sysd = [f"sudo systemctl stop {c.units[0].name}"
                for _, c in items if c.units and not c.run_argv]
        if not apply:
            details = [f"  [stop] {comp.id}" for _, comp in items]
            for cmd in sysd:
                details.append(f"    {cmd}")
            # Name the dependency stacks and the daemon bands that the stop would release too. The apply decides again
            # under its locks.
            if not target_is_daemon and release_daemon and self.stack_running(target):
                _psid = self.stack_of(target)
                _deps_rel = self._dep_stacks_to_release(_stk, _psid)
                for _dep in _deps_rel:
                    details.append(f"  [also stops] {_dep}: dependency no other stack needs")
                # A dependency released above does not count as a user of the daemon: its own release frees the band.
                _dsid, _rel = self._daemon_bands_to_release(_stk, _psid, set(self._operation_bands(target, band, "", "stop")),
                                                            inst, exclude=_deps_rel)
                for _b in _rel:
                    details.append(f"  [also stops] {_dsid} {_b} MHz: no other stack needs it")
                for _m, _mdsid, _mrel in self._member_daemons_to_release(_stk, _psid, _mem, exclude=_deps_rel):
                    details += [f"  [also stops] {_mdsid}@{_m} {_b} MHz: no other stack needs it" for _b in _mrel]
            details += [f"  [also disconnects] {_ri.STACK_ID}@{m}: a radio of this node" for m in _mem]
            _leaves = _member and any(c.id == _ri.NODE_ID for _, c in items)   # what a member's stop of the node does
            if _leaves:
                details.append(f"  [{'disconnects' if _rm.member_record(self, _rid) else 'removes'}] {_rid} from the "
                               f"Reticulum node (it keeps running)")
            for dep in (d for d in dependents if target_is_daemon and d.partition("@")[0] == _ri.STACK_ID and "@" in d):
                sub = self._stop_impl(_ri.STACK_ID, release_daemon=False, inst=instances.resolve(self, dep)[1]).data
                what = (f"leaves the Reticulum node (it keeps running on {sub['leaves']})" if sub.get("leaves")
                        else "the Reticulum node stops" if sub.get("node_stops") else "")     # from its own stop plan
                details += [f"  [stop dependent] {dep}: {what}"] * bool(what) + [
                    f"  [also disconnects] {_ri.STACK_ID}@{m}" for m in sub.get("members", ())]
            return ActionResult(True, f"Stop plan for '{target}': {len(items)} component(s).", details=details,
                                next_commands=[f"lhpc stack stop {instances.named(self, target, inst)} --yes"],
                                data={"changes": len(items), "dependents": dependents, "members": _mem,
                                      "commands": sysd, "other_bands": other_bands, "node_stops": _owner,
                                      "leaves": (_rm.owner_record(self) or {}).get("rid", "") if _leaves else ""})
        details = []
        results: list[CompResult] = []          # every result: dependents, own, releases
        own_results: list[CompResult] = []       # the target's own components alone

        # Dependents stop first. The daemon is not stopped while one of them is interactive or not verified stopped.
        dep_block = False
        blocked_deps: list[str] = []            # dependents not stopped, for the hints below
        if cascade:
            interactive_deps = [dep for dep in dependents
                                if (self.stack(dep.partition("@")[0]) and self.stack(dep.partition("@")[0]).main_component
                                    and self.stack(dep.partition("@")[0]).main_component.interactive)]
            if interactive_deps:
                for dep in interactive_deps:
                    results.append(CompResult(component=dep, stack=dep, action="stop",
                        outcome=Outcome.MANUAL_REQUIRED,
                        summary="interactive dependent — stop it yourself before this stack"))
                    details.append(f"  [manual_required] dependent '{dep}' is interactive — "
                                   "stop it yourself first (daemon left running)")
                # An interactive dependent is the operator's own process, which lhpc does not signal: the hint gives its
                # pid.
                blocked_deps.extend(interactive_deps)
                dep_block = True                 # no other dependent is stopped either
            else:
                for n, dep in enumerate(dependents):
                    # `release_daemon=False`: the daemon is left to the outer stop. An operator's stop stays one for the
                    # dependents, so boot restore leaves them down too, but not from a per-band daemon stop: that names
                    # no dependent for good.
                    dep_res = self.stop(dep.partition("@")[0], apply=True, release_daemon=False, inst=instances.resolve(self, dep)[1],
                                        _operator=_operator and not (
                                            band and self._is_daemon_target(target)))
                    results.append(CompResult(component=dep, stack=dep, action="stop",
                        outcome=Outcome.STOPPED if dep_res.ok else Outcome.UNVERIFIED,
                        summary=dep_res.summary))
                    details.append(f"  [{'stopped' if dep_res.ok else 'unverified'} dependent] {dep}")
                    if not dep_res.ok:
                        dep_block = True
                        blocked_deps.append(dep)
                        if dep.partition("@")[0] == _ri.STACK_ID:    # the node must not stop after a failed leave
                            for left in dependents[n + 1:]:
                                results.append(CompResult(component=left, stack=left, action="stop", outcome=Outcome.BLOCKED,
                                                          summary=f"not attempted — {dep} did not stop first"))
                                details.append(f"  [not attempted] dependent {left}: {dep} did not stop first")
                            break

        for _, comp in items:
            # No daemon stop while a dependent runs or is not verified stopped.
            if target_is_daemon and comp.id == self.DAEMON_ID and dep_block:
                cr = CompResult(component=comp.id, stack=target, action="stop", outcome=Outcome.BLOCKED,
                    summary="not attempted — a dependent is still running or not verified stopped")
                results.append(cr)
                own_results.append(cr)
                details.append(f"  [blocked] {comp.id}: a dependent is still running — daemon left up")
                for hint in self._still_running_hints(blocked_deps):
                    details.append(f"    {hint}")
                continue
            if comp.units and not comp.run_argv:
                cr = CompResult(component=comp.id, stack=target, action="stop",
                    outcome=Outcome.MANUAL_REQUIRED,
                    summary=f"system service — stop as root: sudo systemctl stop {comp.units[0].name}")
                results.append(cr)
                own_results.append(cr)
                details.append(f"  [manual_required] {comp.id}: stop it as root: "
                               f"sudo systemctl stop {comp.units[0].name}")
                continue
            # A per-band stop signals only the daemon processes recorded for that band, with an instance only its
            # radio's.
            if comp.id == self.DAEMON_ID and band in known_bands.ALL:
                cr = life.stop(comp, band=band, rid=commands.own_rid(inst) or None)
            elif _member and comp.id == _ri.NODE_ID:
                _was = _rm.member_record(self, _rid) is not None
                _why = _rm.teardown(self, _rid, clear_intent=_operator)   # a restart keeps the intent and rejoins
                cr = CompResult(component=comp.id, stack=target, action="stop",
                                outcome=Outcome.BLOCKED if _why else Outcome.STOPPED,
                                summary=_why or (f"{_rid} disconnected from the Reticulum node (it keeps running)" if _was
                                                 else f"{_rid} removed from the Reticulum node (it was not connected)"))
            else:
                cr = life.stop(comp, **instances.stop_scope(self, self.stack_of(target) or target, comp, inst, band))
                if (cr.outcome in (Outcome.ALREADY_STOPPED, Outcome.STOPPED) and commands.own_rid(inst)
                        and comp.process is not None       # reported after its own stop too
                        and (note := instances.orphan_note(self, comp, inst, cr.pid))):
                    cr = CompResult(component=comp.id, stack=cr.stack, action="stop", outcome=Outcome.MANUAL_REQUIRED,
                                    summary=("stopped; " if cr.outcome is Outcome.STOPPED else "") + note)
            results.append(cr)
            own_results.append(cr)
            details.append(f"  [{cr.outcome.value}] {comp.id}: {cr.summary}"
                           + (f" (pid {cr.pid})" if cr.pid else ""))

        # The target's own result, without its dependents' and the releases'.
        own_ok = applied_ok(own_results) if own_results else True
        sid = self.stack_of(target)
        # Read before the interactive marker is cleared below, as that can carry the band.
        active_bands = set()
        if own_ok and _stk is not None and not target_is_daemon:
            active_bands = self._operation_bands(target, "", "", "stop")
        # Also when a release below fails: a stopped stack must not show as running.
        if sid and own_ok:
            self.dismiss_interactive(sid, inst)             # the instance's own; without one, every marker of the stack
            if _owner:                                      # an operator's stop also clears the members' intents,
                _rm.end_node(self, _rid, intents=_operator)  # a restart keeps them for its start
        # Stop the dependency stacks that only this stack used (graywolf's KISS TNC). `_operator=False` writes no stop
        # intent for them, and each releases its own daemon band in turn. Only when this stop stopped something: the
        # stop of a stack that does not run must not take down a dependency the operator started. The daemon release
        # below has no such condition.
        _own_stopped = any(r.outcome is Outcome.STOPPED for r in own_results)
        if own_ok and not target_is_daemon and release_daemon and _own_stopped and _target_is_stack:
            for dep_sid in self._dep_stacks_to_release(_stk, sid):
                dep_stk = self.stack(dep_sid)
                rres = self.stop(dep_sid, apply=True, _operator=False,     # the dependency on the same radio
                                 inst=instances.resolve(self, f"{dep_sid}@{inst.rid}")[1] if commands.own_rid(inst) else None)
                results.append(CompResult(
                    component=(dep_stk.main if dep_stk else dep_sid), stack=dep_sid,
                    action="stop",
                    outcome=Outcome.STOPPED if rres.ok else Outcome.UNVERIFIED,
                    summary=(f"released {dep_sid} (no other stack needs it)" if rres.ok
                             else f"{dep_sid} release NOT verified — {rres.summary}")))
                details.append(f"  [{'stopped' if rres.ok else 'unverified'} dependency] "
                               f"{dep_sid}: no other stack needs it")
        # Release the daemon on the bands that no other running stack needs; a failed release fails the stop.
        if own_ok and not target_is_daemon and release_daemon and _target_is_stack:
            daemon_sid, release = self._daemon_bands_to_release(_stk, sid, active_bands, inst)
            for b in release:
                dres = self.stop(daemon_sid, apply=True, band=b, _operator=False,
                                 inst=radio_start.daemon_inst(inst.rid) if commands.own_rid(inst) else None)
                results.append(CompResult(component=self.DAEMON_ID, stack=daemon_sid, action="stop",
                    outcome=Outcome.STOPPED if dres.ok else Outcome.UNVERIFIED,
                    summary=(f"released {daemon_sid} {b} (no other stack needs it)" if dres.ok
                             else f"{daemon_sid} {b} release NOT verified — {dres.summary}")))
                details.append(f"  [{'stopped' if dres.ok else 'unverified'} daemon] "
                               f"{daemon_sid} {b}: no other stack needs it")
        # An operator's stop of the node's owner ended the memberships, so each member's daemon is released as by its
        # own stop. A restart keeps the members and their daemons.
        if own_ok and _owner and _operator and release_daemon and _target_is_stack:
            for m, mdsid, mrel in self._member_daemons_to_release(_stk, sid, _mem):
                for b in mrel:
                    dres = self.stop(mdsid, apply=True, band=b, _operator=False, inst=radio_start.daemon_inst(m))
                    results.append(CompResult(component=self.DAEMON_ID, stack=mdsid, action="stop",
                        outcome=Outcome.STOPPED if dres.ok else Outcome.UNVERIFIED,
                        summary=(f"released {mdsid}@{m} {b} (no other stack needs it)" if dres.ok
                                 else f"{mdsid}@{m} {b} release NOT verified — {dres.summary}")))
                    details.append(f"  [{'stopped' if dres.ok else 'unverified'} daemon] "
                                   f"{mdsid}@{m} {b}: no other stack needs it")
        if not own_ok and not target_is_daemon and release_daemon and _target_is_stack:     # it released nothing: say so
            details.append("  [kept] daemon band(s) and dependency stacks: not released (this stop did not verify)")
        # A stopped daemon's RX/TX activity window is cleared: after a per-band stop for the bands its process served,
        # else for every radio band.
        if target_is_daemon and own_ok:
            for _b in ({band, *other_bands} if band in known_bands.ALL
                       else set(self.radio_bands())):
                self.clear_daemon_feed(_b, commands.own_rid(inst))       # with a rid that radio's window alone
        ok = applied_ok(results) if results else True
        summary = (f"Stop applied for '{target}'." if ok else
                   f"Stop for '{target}' is NOT fully verified — see details.")
        # A verified stack stop clears the restart-required flag: the next start reads the saved config. After a
        # per-band daemon stop only when the process table shows no daemon: another instance can still run the old
        # config, and an unreadable table proves nothing.
        _whole = not _daemon_band_stop or _daemon_presence(self._system.procfs.cmdlines()) == "none"
        if ok and apply and self.stack(target) is not None and _whole:
            for k in instances.marker_keys(self, target, inst):            # for the whole daemon every radio's too
                _rr.clear_marker(self._paths, k)
        nexts = [f"lhpc status {target}"]
        if apply and not ok and self.stack(target) is not None and any(
                getattr(r, "outcome", None) is Outcome.STILL_RUNNING for r in results):
            # Name the operator's `lhpc kill` for it; lhpc does not run it.
            kill = f"lhpc kill {instances.named(self, target, inst)}"
            summary += f" A process is still running: `{kill}` hard-stops it."
            nexts.append(kill)
        return ActionResult(ok, summary, details=details, results=tuple(results),
                            next_commands=nexts)

    @invalidates_snapshot
    def restart(self, target: str, apply: bool = False, stop_owners: bool = False,
                band: str = "", cascade: bool = False, *,
                _before_restart_locked=None, inst=None) -> ActionResult:
        """Restart with the saved configuration, or plan it with `apply=False`: the start's plan and what the stop takes
        down too. The apply holds one lock bundle over stop and start. `cascade` stops the running dependents too; a
        restart of the daemon cascades without it.

        `_before_restart_locked` is the detached web job's admission hook: called before the stop, with every lock held
        and the identity, saved values and MeshCore position checked. An ActionResult it returns cancels the restart
        with the stack still running; a first-start save stays."""
        band, _why = instances.radio_band(self, target, inst, band)
        if _why or (_r := self._controller_refusal(target)) is not None:
            return ActionResult(False, f"Refusing to restart: {_why}") if _why else _r
        if (_r := self._gui_fallback_refusal(target)) is not None:
            return _r
        if (_r := self._meshcore_mode_refusal(target, inst)) is not None:
            return _r
        if (_bref := self.band_refusal(target, band, "restart")) is not None:
            return _bref
        # The start's first-start save comes first: under the restart's shared config guard it would be refused.
        with instances.first_start(self, self._owner_stack_id(target), inst, apply) as _r:
            return (ActionResult(False, _r.summary.replace("start", "restart", 1), details=_r.details) if _r else
                    self._restart_entry(target, apply, stop_owners, band, cascade, _before_restart_locked, inst))

    def _restart_entry(self, target, apply, stop_owners, band, cascade, _before_restart_locked, inst) -> ActionResult:
        if not apply:
            # The apply's checks, in its order and on its band.
            _rband = self.operation_band(target, band)
            if (_pf_err := self._identity_refusal(target, _rband, "restart", inst)) is not None:
                return _pf_err
            if (_pf_err := self._saved_launch_refusal(target, _rband, "restart", inst)) is not None:
                return _pf_err
            if (_pf_err := self._position_refusal(target, "restart", inst)[0]) is not None:
                return _pf_err
            return self._restart_impl(target, apply=False, stop_owners=stop_owners, band=band,
                                      cascade=cascade, inst=inst)
        # Lock order: admission, the config guard, the lifecycle locks. A restart that a pending self-update or
        # uninstall refuses thus never stops the stack, and the start reads the config that the preflight checked.
        try:
            with self._admission_guard("restart", instances.key(target, inst)):
                # The band is resolved once, under admission: before it, another start could move the stack to another
                # band in between, and identity, stop and launch would not agree. It is concrete for a band-switchable
                # stack.
                _rband = self._restart_ensure_band(target, band, inst)   # before the shared guard
                with self._config_stable():
                    # Before the stop: a refusal must leave the stack running.
                    if (_pf_err := self._identity_refusal(target, _rband, "restart", inst)) is not None:
                        return _pf_err
                    _order, _radio = self._order_radio(target, _rband)
                    if (_pf_err := self._saved_launch_refusal(target, _rband, "restart", inst)) is not None:
                        return _pf_err
                    with self._lifecycle_guard("restart", target, _rband,
                                               stop_owners=stop_owners, cascade=cascade,
                                               radio=_radio, inst=inst):
                        # The MeshCore position, taken before the stop and handed to the start: a refusal leaves the
                        # node running.
                        _pf_err, _position, _pos_note = self._position_refusal(target,
                                                                               "restart", inst)
                        if _pf_err is not None:
                            return _pf_err
                        # Every lock is held and nothing is stopped yet.
                        if _before_restart_locked is not None:
                            _hook_refusal = _before_restart_locked()
                            if _hook_refusal is not None:
                                return _hook_refusal
                        return self._restart_impl(target, apply=True,
                                                  stop_owners=stop_owners, band=_rband,
                                                  cascade=cascade, position=_position,
                                                  position_note=_pos_note, inst=inst)
        except (AdmissionRefused, reslock.ResourceBusy, SourceTxnBlocked, OSError,
                PathContainmentError, _ohs.OneStoreError) as exc:
            return self._guard_refusal("restart", target, exc)

    def owner_stops(self, blockers) -> list[tuple[str, str]]:
        """(label, command) of each stop that the holders of `blockers` need: the app instances first, then the daemon's
        radios. A bare `lhpc stack stop daemon` would stop every client on every band."""
        daemon_sid = self.stack_of(self.DAEMON_ID) or "daemon"
        return [(k, f"lhpc stack stop {k}") for k in instances.holder_stops(self, blockers, daemon_sid)]

    def owner_stop_commands(self, blockers) -> list[str]:
        """The commands of `owner_stops`."""
        return [cmd for _label, cmd in self.owner_stops(blockers)]

    def _restart_impl(self, target: str, apply: bool = False, stop_owners: bool = False,
                      band: str = "", cascade: bool = False, position: dict | None = None,
                      position_note: str = "", inst=None) -> ActionResult:
        """An applied restart holds the configuration stable from the preflight to the start, so that a save cannot
        change its inputs after the stop. A plan takes no guard."""
        if not apply:
            return self._restart_impl_inner(target, apply=False, stop_owners=stop_owners,
                                            band=band, cascade=cascade, inst=inst)
        try:
            with self._config_stable():                          # re-entrant under `restart`
                return self._restart_impl_inner(target, apply=True, stop_owners=stop_owners,
                                                band=band, cascade=cascade, position=position,
                                                position_note=position_note, inst=inst)
        except (AdmissionRefused, SourceTxnBlocked, OSError, PathContainmentError) as exc:
            return self._guard_refusal("restart", target, exc)

    def _restart_impl_inner(self, target: str, apply: bool = False, stop_owners: bool = False,
                            band: str = "", cascade: bool = False,
                            position: dict | None = None,
                            position_note: str = "", inst=None) -> ActionResult:
        """The restart: preflight, `stop`, `start`, then the optional components that ran before (`_restore_optional`).
        A stop that is not verified ends it with nothing started. Without a band the stack stays on the one it runs
        on."""
        # `restart` checks this too; here for a direct call, as its start would be refused only after the stop.
        if (_r := self._gui_fallback_refusal(target)) is not None:
            return _r
        if (_r := self._meshcore_mode_refusal(target, inst)) is not None:
            return _r
        if not band:
            # Not `_effective_band`: there a stale interactive marker counts, and the start would leave the band that
            # the identity was checked on.
            band = self.operation_band(target, band)
        if (_r := self._restart_preflight(target, band, stop_owners, cascade, apply, inst)) is not None:
            return _r
        if not apply:
            return self._restart_preview(target, band, cascade, inst)
        # A stack start raises only its run order: the other optional components that run (`_running_optional_components`,
        # MeshChat beside rns) are read before the stop and started by name after the start.
        _optional_up = self._running_optional_components(target, inst) if self.stack(target) else []
        stopped = self.stop(target, apply=True, cascade=cascade, band=band, _operator=False, inst=inst, _node_rides=True)
        if not stopped.ok:
            # No start after a stop that is not verified; its results are the evidence.
            return ActionResult(False,
                                f"Restart aborted for '{target}': stop was not verified.",
                                details=[*list(stopped.details), "  [aborted] not starting " "after an unverified stop — resolve the stop first"],
                                results=tuple(stopped.results),
                                next_commands=[f"lhpc status {target}"])
        time.sleep(1.0)  # let sockets/locks release before re-starting
        res = self.start(target, apply=True, stop_owners=stop_owners, band=band,
                         position=position, position_note=position_note, _ensured=True, inst=inst)
        return self._restore_optional(target, band, stopped, res, _optional_up, inst)

    def _restart_preflight(self, target: str, band: str, stop_owners: bool, cascade: bool,
                           apply: bool, inst=None):
        """The refusal that the start would give, taken before the stop, for plan and apply alike; None without one.
        MeshCore's position is not checked here but in `restart`."""
        # A plan passes an explicit band as given; an apply's is already resolved.
        _rband = self.operation_band(target, band)
        if (_r := self._start_static_refusal(target, "restart", inst)) is not None:
            return _r
        if (_pf_err := self._identity_refusal(target, _rband, "restart", inst)) is not None:
            return _pf_err
        if (_pf_err := self._saved_launch_refusal(target, _rband, "restart", inst)) is not None:
            return _pf_err
        # A dependency that runs on another band. `stop_owners` does not clear that: a run-order member is no conflict
        # holder.
        _pre_order = self._run_order(target, inst)
        if _pre_order:
            _bb = self._dep_band_block(target, _pre_order,
                                       _rband or self._config_band(target, _rband), inst)
            if _bb is not None:
                return _bb
            # The firewall gate, an ambiguous saved value and, on an apply without `stop_owners`, the running holders of
            # a needed resource, except what this restart's own stop takes down: the target stack and the dependents it
            # cascades to.
            radio = (self._daemon_needs(_pre_order, _rband)[0] or "")
            _check = apply and not stop_owners
            _ex = set()
            if _check:
                _ex = {target} if self.stack(target) else set()
                if self._restart_stops_dependents(target, cascade):
                    _ex |= set(self._stop_impl(target, apply=False, cascade=cascade, band=_rband, inst=inst,
                                               _node_rides=True).data.get("dependents") or [])
            if (_r := self._start_preflight_refusal(target, _pre_order, _rband, radio, "restart",
                                                    check_blockers=_check, render=apply,
                                                    exclude_holders=_ex, inst=inst)) is not None:
                return _r
        return None

    def _restart_preview(self, target: str, band: str, cascade: bool, inst=None) -> ActionResult:
        """The restart's plan, after its preflight: the start's plan and what the stop takes down. The apply decides
        again under its own guards."""
        # The inner planners: `restart` has taken the entry refusals already, and the public `start` and `stop` would
        # drop the snapshot between the two, a second full assessment in a web click.
        res = self._start_impl(target, apply=False, band=band, inst=inst)    # inside `restart`'s first-start step
        if not res.ok:
            return ActionResult(False, res.summary.replace("start", "restart", 1),
                                details=res.details, data=res.data,
                                next_commands=res.next_commands)
        stp = self._stop_impl(target, apply=False, band=band, inst=inst, _node_rides=True)
        data = dict(res.data)
        data["dependents"] = list(stp.data.get("dependents") or [])
        data["other_bands"] = list(stp.data.get("other_bands") or [])
        # Without a cascade the dependents are left running, as by the apply.
        _will_stop = self._restart_stops_dependents(target, cascade)
        _opt = self._running_optional_components(target, inst) if self.stack(target) else []
        data["optional_restarted"] = list(_opt)
        details = [*[(f"  [stop] {d}" if _will_stop else
                      f"  [running dependent] {d}: left running across this restart "
                      "(a cascading restart stops it first)") for d in data["dependents"]],
                   *[f"  [optional] {c}: running — restarted with the stack" for c in _opt],
                   *res.details]
        return ActionResult(res.ok, f"Restart plan for '{target}': stop then run.",
                            details=details, data=data,
                            next_commands=[f"lhpc stack restart {instances.named(self, target, inst)} --yes"])

    def _restore_optional(self, target: str, band: str, stopped: ActionResult,
                          res: ActionResult, optional_up: list[str], inst=None) -> ActionResult:
        """After a successful start, start by name on `inst`'s radio the components of `optional_up` that it did not
        bring back; one that fails fails the restart. The result lists the details and rows of the stop, then those of
        the start."""
        ok, details, results = res.ok, [*stopped.details, *res.details], list(res.results)
        _reraised, _lost = [], []
        if ok and optional_up:
            # One that is up again is left out: a second start would answer "already healthy", and the report would name
            # it as started again.
            _still_up = set(self._running_optional_components(target, inst))
            for cid in [c for c in optional_up if c not in _still_up]:
                r2 = self.start(cid, apply=True, band=band, inst=inst)
                (_reraised if r2.ok else _lost).append(cid)
                details += [f"  [optional] {cid}: was running — "
                            + ("started again" if r2.ok else f"NOT back: {r2.summary}"),
                            *r2.details]
                results += list(r2.results)
            ok = ok and not _lost
        summary = f"Restarted '{target}'. {res.summary}"
        if _reraised:
            summary += f" Optional components restarted: {', '.join(_reraised)}."
        if _lost:
            summary += f" An optional component did not come back: {', '.join(_lost)}."
        # The stop's rows come first, so a job log shows the dependents stopping before the target comes back.
        return ActionResult(ok, summary, details=details,
                            results=tuple(stopped.results) + tuple(results),
                            data=res.data,     # the start's facts (the shared-SPI warning)
                            next_commands=res.next_commands)

    def _restart_stops_dependents(self, target: str, cascade: bool) -> bool:
        """Whether the restart's stop cascades to the running dependents: with `cascade`, and always for the daemon."""
        _sid = self.stack_of(target)
        _daemon = bool(_sid and self.stack(_sid) and self.stack(_sid).main == self.DAEMON_ID)
        return cascade or _daemon

    def _running_optional_components(self, target: str, inst=None) -> list[str]:
        """The running optional services of the stack (with `inst`: as it, or claimed by no radio) that the stack's own
        start does not raise, so that a restart starts them by name. Interactive ones are left out: the operator starts
        them in a terminal."""
        s = self.stack(target)
        if s is None:
            return []
        planned = {c.id for _, c in (self._run_order(s.id, inst) or [])}   # with the parts ticked for its radio
        for ss in self.build_snapshot().stacks:
            if ss.stack.id == s.id:
                return [c.id for c in s.components
                        if c.optional and c.run_argv and not c.interactive
                        and c.kind == ComponentKind.SERVICE and c.id not in planned
                        and (st := ss.components.get(c.id)) is not None and st.run_state in UP_STATES
                        and instances.start_state(self, s.id, c, inst, getattr(inst, "band", ""), st.run_state) in UP_STATES]
        return []

    def _still_running_hints(self, deps) -> list[str]:
        """`kill <pid> to stop <component>` for each process of `deps` still up: `<stack>@<rid>` names that radio's
        own processes, a bare `<stack>` those no radio's instance claims (a component up with no known pid: no kill line).
        A process several radios share (the Reticulum node) gets no line: its end would end them all.

        `deps`: interactive clients, which a stop leaves to the operator, or dependents whose stop did not verify."""
        out: list[str] = []
        try:
            snap = {ss.stack.id: ss for ss in self.build_snapshot().stacks}
            procs = instances.instance_processes(self, self._system.procfs.cmdlines())
        except Exception:
            return out
        users = {p: {r for _, r, _, q in procs if q == p} for *_, p in procs}
        for dep in deps:
            sid, _, rid = dep.partition("@")
            for cid, st in snap[sid].components.items():
                known = [p for p in (getattr(st, "pids", None) or []) if p]
                pids = [p for s, _, c, p in procs if (s, c) == (sid, cid) and users[p] == {rid}] if rid else \
                    [p for p in known if p not in users]
                out.extend(f"kill {pid} to stop {cid}" for pid in pids)
                if not rid and not known and st.run_state in UP_STATES:
                    out.append(f"{cid} is still running — stop it yourself")
        return out
