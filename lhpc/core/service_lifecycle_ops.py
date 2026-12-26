"""The start: admission, run order, post-start, roll-back; the interactive-app markers and command; the action dispatcher.

Mixin of ControllerService (state/constants on the facade). Adapters import lhpc.core.services only."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re as _re
import time
from pathlib import Path

from . import (
    commands,
    instances,
    interactive_markers,
    known_bands,
    radio_start,
    radios,
    runtime_fs,
    validators,
)
from . import config as _config
from . import meshcore_mode as _meshcore_mode
from . import openhop_store as _ohs
from . import resources as resources_mod
from . import restart_required as _rr
from . import reticulum_interfaces as _ri
from . import reticulum_members as _rm
from .model import UP_STATES, ComponentKind, ResourceMode, RunState
from .outcomes import CompResult, Outcome
from .paths import PathContainmentError
from .service_base import (
    ActionResult,
    AdmissionRefused,
    SourceTxnBlocked,
    admission_refusal,
)
from .snapshot_memo import invalidates_snapshot
from .start_plan import (
    StartRun,
    prepare_start,
    residual_reason,
    rollback_ids,
    verify_start,
)

# docs/architecture.md, SPI policy: the maintainer's wording, shown where the pair is admitted.
SPI_SHARED_WARNING = ("daemon 433 and meshtastic 868 share one SPI bus; transmitting at the same "
                      "moment can crash meshtasticd (measured) — avoid simultaneous transmission")


def _daemon_presence(cmdlines) -> str:
    """Whether a process table shows a daemon: "none", "some" or "indeterminate". An empty table is indeterminate: it is
    the answer when /proc cannot be listed. Any argument counts whose basename is `loraham_daemon`, as a wrapper can
    stand before it."""
    import posixpath
    if not cmdlines:
        return "indeterminate"
    if any(posixpath.basename(tok) == "loraham_daemon"
           for argv in cmdlines.values() for tok in argv):
        return "some"
    return "none"


class LifecycleOpsMixin:

    def _band_limited_running(self, snap, conservative: bool = False):
        """(limited_fn, running_components, running_ids): the running components with their radio claims limited to the
        bands they use, so a daemon on 433 and meshtastic on 868 do not share a radio.

        `conservative` says what a multi-band component claims whose band is unknown. False, for the display: its
        declared band, as claiming both would show conflicts that do not exist. True, for the admission of a start: each
        band it can be on, as a second exclusive owner on a radio in use is a real collision."""
        # The daemon holds its radio as a process, also with a dead CONF socket.
        served = self._daemon_claimed_bands()

        def limited(c, eff_bands):
            if c.id != self.DAEMON_ID and not c.bands:
                return c                                  # single-fixed-band: unchanged
            # Only the band(s) this component actually uses; an unknown band strips every radio claim.
            return resources_mod.limit_radio_claims(c, eff_bands)

        running, running_ids, as_running = [], set(), instances.as_running(self)
        for ss in snap.stacks:
            for c in ss.stack.components:
                if ss.components[c.id].run_state not in UP_STATES:
                    continue
                if c.id == self.DAEMON_ID:
                    eff = served
                elif c.bands:
                    # Actual running band; with none, per `conservative` above.
                    if conservative:
                        eff = self._live_bands(ss.stack.id, c.band)
                    else:
                        eb = self._effective_band(ss.stack.id, c.band)
                        eff = {eb} if eb in known_bands.ALL else set()
                else:
                    eff = {c.band} if c.band else set()
                running.append(as_running(ss.stack.id, limited(c, eff)))
                running_ids.add(c.id)
        return limited, running, running_ids

    def _observed_conflicts(self, snap=None):
        """The conflicts between running components, per band and per radio."""
        snap = snap if snap is not None else self.build_snapshot()
        _, running, running_ids = self._band_limited_running(snap)
        return [c for c in resources_mod.interpret_conflicts(self._keyed(running), running_ids, lambda b: radio_start.radio_name(self._paths, b)) if c.observed and not instances.apart(self, c)]

    def _keyed(self, running, inst=None) -> list:
        """`running` with each templated claim under the keys of its running instances. A claim that no instance tells
        keeps its declared key and also holds the key of `inst`, so it blocks that start."""
        def keys(c, r):
            ks = instances.running_claim_keys(self, self.stack_of(c.id), c, r) if r.key_template else {r.key}
            return ks | {instances.claim_key(r, instances.with_bases(self, self.stack_of(c.id), inst))} \
                if r.key_template and ks == {r.key} else ks
        return [dataclasses.replace(c, resources=tuple(dataclasses.replace(r, key=k) for r in c.resources for k in keys(c, r))) for c in running]

    def observed_conflicts(self, snap=None):
        """The conflicts between running components for the web pages, per band and per radio."""
        return self._observed_conflicts(snap)

    def _running_conflicts(self, comp, band: str = "", inst=None) -> list[str]:
        """The conflicts that block a start of `comp` as `inst` now: radio claims by the band each side uses and by
        radio, a templated claim by instance."""
        limited, running, running_ids = self._band_limited_running(self.build_snapshot(), conservative=True)  # blocks: every band
        target = limited(comp, {band} if band else set())
        based = instances.with_bases(self, self.stack_of(comp.id), inst)          # its saved ports
        target = dataclasses.replace(target, resources=tuple(dataclasses.replace(r, key=instances.claim_key(r, based)) for r in target.resources))
        conflicts = resources_mod.interpret_conflicts([*self._keyed(instances.off_radio(self, running, inst), inst), target], running_ids | {comp.id}, lambda b: radio_start.radio_name(self._paths, b))
        # An advisory conflict (the Companion client slot) does not block a start: the two sides arbitrate at run time.
        return [f"{c.message}; {instances.way_out(self, next(h for h in c.holders if h != comp.id), c.resource_key, band, commands.own_rid(inst))}"
                for c in conflicts if comp.id in c.holders and c.observed and not c.advisory]

    def _meshcore_node_live(self) -> bool:
        """Is the MeshCore node process up (RUNNING/DEGRADED in the current snapshot)?"""
        from . import meshcore_mode as _mm
        snap = self._snapshot_or_none()
        for ss in (snap.stacks if snap is not None else ()):
            if ss.stack.id == _mm.STACK_ID:
                st = ss.components.get(_mm.NODE_ID)
                return getattr(st, "run_state", None) in UP_STATES
        return False

    def _meshcore_mode_refusal(self, target: str, inst=None):
        return _meshcore_mode.start_refusal(self, target, inst)      # the rules: meshcore_mode.py

    def _ready_endpoints_present(self, comp, inst=None) -> tuple[bool, list[str]]:
        """(all present, evidence lines) of the component's `ready = true` endpoints, probed until they are up or its
        time is over."""
        from . import meshcore_mode as _mm
        from .probes.endpoints import tcp_endpoint_present
        from .probes.unixsock import probe_socket
        # The MeshCore node's ready endpoints depend on its mode.
        ready = [e for e in instances.endpoints_for(_mm.expected_endpoints(comp, self.meshcore_mode(inst)),
                                                    instances.with_bases(self, self.stack_of(comp.id), inst)) if e.ready]
        if not ready:
            return True, []
        def snapshot() -> tuple[bool, list[str]]:
            ev, ok_all = [], True
            for e in ready:
                if e.kind == "tcp":
                    # A listener on the same port with another host or address family is not this endpoint.
                    present, line = tcp_endpoint_present(self._system, e.address)
                    ev.append(line)
                elif getattr(e, "external", False):
                    # An external socket or path is only observed.
                    continue
                else:
                    # A relative address is below the runtime folder.
                    addr = e.address
                    if not Path(addr).is_absolute():
                        try:
                            addr = str(self._paths.under(*Path(addr).parts))
                        except PathContainmentError:
                            addr = ""
                    if not addr or not self._paths.contains(Path(addr)):
                        # Outside the runtime folder it never counts as present.
                        present = False
                        ev.append(f"{e.address}: rejected (outside the lhpc runtime folder)")
                    elif e.kind == "unix":
                        present = probe_socket(self._system, addr).is_socket
                        ev.append(f"{addr}: {'present' if present else 'absent'}")
                    else:
                        present = self._system.fs.exists(addr)
                        ev.append(f"{addr}: {'present' if present else 'absent'}")
                ok_all = ok_all and present
            return ok_all, ev
        # A component that boots slowly sets its own `readiness_timeout`.
        budget = getattr(comp, "readiness_timeout", 0.0) or self.ENDPOINT_VERIFY_TIMEOUT_S
        waited = 0.0
        while True:
            ok_all, ev = snapshot()
            if ok_all or budget <= 0 or waited >= budget:
                return ok_all, ev
            time.sleep(self.ENDPOINT_VERIFY_POLL_S)
            waited += self.ENDPOINT_VERIFY_POLL_S

    def _radio_not_ready_hint(self, band: str) -> str:
        """Why a reachable daemon can report RADIO=FAILED: the other running components on the radio hardware, else the
        module itself."""
        from .model import ResourceKind
        try:
            snap = self.build_snapshot()
            # What runs and claims the SPI bus or a band, except the daemon. DEGRADED counts: the process still holds
            # the hardware.
            hw = (ResourceKind.SPI_BUS, ResourceKind.RADIO_BAND)
            spi_users = sorted({
                c.id for s in snap.stacks for c in s.stack.components
                if c.id != "loraham-daemon"
                and (st := s.components.get(c.id)) is not None
                and st.run_state in UP_STATES
                and any(r.kind in hw for r in (getattr(c, "resources", ()) or ()))})
        except Exception:
            spi_users = []
        if spi_users:
            return ("another process is on the shared SPI bus (" + ", ".join(spi_users) +
                    ") — its transfers can corrupt the daemon's chip probe; stop it, start this "
                    "stack, then start it again")
        return (f"the {band} module did not answer its probe: check the board is seated and, if it "
                "worked before, POWER-CYCLE the Pi — a wedged RF front-end survives a warm reboot")

    def _conflicting_service_hint(self, comp) -> str:
        """The likely cause of a failed readiness, for its message: a systemd unit that must be absent (`absent_file`)
        is active; else "". A unit can be active without being enabled, which the requirements check does not see."""
        for req in comp.requires:
            if not req.absent_file:
                continue
            unit = req.absent_file.rstrip("/").rsplit("/", 1)[-1]   # .../meshtasticd.service -> unit name
            res = self._system.runner.run(["systemctl", "is-active", "--quiet", unit], timeout=3.0)
            if res.returncode == 0 and not res.not_found and not res.timed_out:
                cmd = f" ({req.install})" if req.install else ""
                return (f"; likely cause: the {unit} system service is ACTIVE — "
                        f"{req.note or 'disable it'}{cmd}")
        return ""

    def run_blockers(self, target: str, band: str = "", radio: str = "", inst=None) -> list[dict]:
        """The resource conflicts that block a start of `target`: what its run order claims and a running component
        outside it holds. Radio bands count as each side uses them: a stack on 868 does not block one on 433."""
        order = self._run_order(target, inst)
        if not order:
            return []
        order_ids = {c.id for _, c in order}
        target_stack = self.stack_of(target)
        target_is_daemon = bool(target_stack and self.stack(target_stack)
                                and self.stack(target_stack).main == self.DAEMON_ID)
        needed_bands = self._operation_bands(target, band, radio, "start")
        # The claimed keys with their modes; the radio bands follow below. An advisory claim does not block: the
        # conflict is shown, and the two sides arbitrate at run time.
        claims: dict[str, set] = {resources_mod.radio_claim(b): {ResourceMode.EXCLUSIVE} for b in needed_bands}
        for _, c in order:
            for r in c.resources:
                if not r.advisory and not r.key.startswith("loraham.radio."):
                    claims.setdefault(instances.claim_key(r, instances.with_bases(self, self.stack_of(c.id), inst)), set()).add(r.mode)
        # The GPS receiver is in no manifest claim: the resolved plan names the device. The lock alone does not protect
        # it: it ends with the start, and a second stack would then open the same receiver.
        _gps_key = self._gps_device_claim(target, inst)
        if _gps_key:
            claims.setdefault(_gps_key, {ResourceMode.EXCLUSIVE})

        snap = self.build_snapshot()
        # The daemon holds its radio as a process, also with a dead CONF socket.
        served = self._daemon_claimed_bands()
        blockers, seen = [], set()
        elsewhere, as_running = instances.elsewhere(self, commands.own_rid(inst)), instances.as_running(self)   # one app stack per radio

        def add(stack_id, holder, resource, rid=""):
            key = (stack_id, resource)
            if key not in seen:
                seen.add(key)
                # The band of a radio claim, so that a daemon holder can be stopped per band; "" for another resource.
                rband = resources_mod.radio_band(resource) if resource.startswith("loraham.radio.") else ""
                name = resources_mod.claim_name(resource, lambda b: radio_start.radio_name(self._paths, b))   # the radio by its id
                blockers.append({"resource": name, "holder": holder, "holder_stack": stack_id, "band": rband,
                                 **({"rid": rid} if rid else {})})     # a same-radio holder: the radio it shares

        for ss in snap.stacks:
            sid = ss.stack.id
            multi = bool(self.stack_bands(sid))
            for c in ss.stack.components:
                if c.id in order_ids:
                    continue
                if ss.components[c.id].run_state not in UP_STATES:
                    continue
                on_other_radio = elsewhere(sid, c)
                # Which radio band(s) is THIS running component actually using?
                if c.id == self.DAEMON_ID:
                    active = served
                elif multi:
                    active = self._live_bands(sid, c.band)   # its running band, else each one it can be on
                else:
                    active = {c.band} if c.band else set()
                # A running GPS consumer holds its receiver, which no manifest claim tells. The component is asked, not
                # its stack: a stack's claim follows the run order of its next start, which can lack a component that
                # was started by name (Sideband).
                if sid != target_stack:
                    _owner_gps = (self._gps_device_claim(c.id, on=True) if (ri := instances.running_insts(self, sid)) is None
                                  else next((k for i in ri if (k := self._gps_device_claim(c.id, i))), ""))   # unknown: a GPS user
                    if _owner_gps and _owner_gps in claims:
                        add(sid, c.id, _owner_gps)
                for r in as_running(sid, c).resources:
                    if r.advisory:
                        continue
                    if r.key.startswith("loraham.radio."):
                        if r.mode not in (ResourceMode.EXCLUSIVE, ResourceMode.PROVIDER):
                            continue
                        rb = resources_mod.radio_band(r.key)
                        if rb in active and resources_mod.radio_claim(rb) in claims and not on_other_radio:
                            add(sid, c.id, resources_mod.radio_claim(rb))
                    else:                              # a running instance's derived key too
                        [add(sid, c.id, k) for k in sorted(instances.running_claim_keys(self, sid, c, r) & claims.keys())
                         if any(resources_mod.conflicting(r.mode, m) for m in claims[k])]
                # Another app stack on a band this start needs, the daemon's aside, as it provides the radio. Not for a
                # start of the daemon: its clients use the radio it provides, and a stack that drives the radio itself
                # is caught by its claim above.
                comp_bands = (self._live_bands(sid, c.band) if multi
                              else ({c.band} if c.band else set()))
                if (not target_is_daemon and sid != target_stack
                        and sid != self.stack_of(self.DAEMON_ID)
                        and comp_bands & needed_bands and not on_other_radio):
                    add(sid, c.id,
                        f"radio {'/'.join(sorted(comp_bands & needed_bands))} MHz", commands.own_rid(inst))
        return blockers

    def _spi_shared_warning(self, target: str, band: str = "", radio: str = "", inst=None) -> str | None:
        """SPI_SHARED_WARNING for the one shared-SPI pair LHPC admits (docs/architecture.md, SPI policy), else None: the
        daemon on 433 beside a component that drives the bus without the daemon's spi0.lock (meshtasticd) on 868. Either
        side can be the one that starts."""
        def unlocked(c):
            keys = {r.key for r in c.resources}
            return "spi.bus.0.unlocked" in keys and "spi.bus.0" not in keys
        order = self._run_order(target, inst) or []
        if any(unlocked(c) for _, c in order) and self._config_band(target, band) == "868" \
                and "433" in self._daemon_claimed_bands():
            return SPI_SHARED_WARNING
        if any(c.id == self.DAEMON_ID for _, c in order) and "433" in self._daemon_bands(radio):
            for ss in self.build_snapshot().stacks:
                for c in ss.stack.components:
                    if unlocked(c) and ss.components[c.id].run_state in UP_STATES and "868" in (
                            self._live_bands(ss.stack.id, c.band)
                            if self.stack_bands(ss.stack.id) else {c.band}):
                        return SPI_SHARED_WARNING
        return None

    def hardware_block(self, target: str, inst=None) -> str:
        """Why `target` cannot start without a radio in the hardware list: it has no enabled one, or does not load. ""
        when it has one or the target needs none."""
        if self.hardware_configured():
            return ""
        order = self._run_order(target, inst)
        if order is None:
            return ""
        needs_radio = self._is_daemon_target(target) or any((c.band or c.bands) for _, c in order)
        if not needs_radio:
            return ""
        st = radios.load(self._paths)
        why = ("the hardware list does not load: " + "; ".join(st.reasons[:3])) if st.kind == radios.INVALID \
            else "no enabled radio in the hardware list"
        return f"{why} — add a radio on the Hardware page before starting a radio stack"

    def radio_mode_block(self, target: str, inst=None) -> str:
        """Why no radio of the hardware list is on a band this stack can use, else "". It reads the declared bands, as
        `stack_bands` keeps only those of the list."""
        order = self._run_order(target, inst)
        if not order:
            return ""
        needed = {b for _, c in order
                  for b in (([c.band] if c.band else []) + list(c.bands)) if b}
        active = set(self.radio_bands())
        if needed and not (needed & active):
            missing = "/".join(sorted(needed))
            have = f"has radios on {'+'.join(sorted(active))} only" if active else "has no enabled radio"
            return f"requires the {missing} MHz radio — the hardware list {have}; add one on the Hardware page"
        return ""

    def _start_static_refusal(self, target: str, op: str, inst):
        """The start refusals that do not depend on whether the target runs, or None: a restart takes them before its
        stop."""
        if not self._paths.runtime_root_exists:
            return ActionResult(False, "Runtime root not bootstrapped.",
                                next_commands=["lhpc bootstrap"])
        if (_r := self._radio_refusal(target, op, inst)) is not None:
            return _r
        # Two readers on one receiver fail only now and then, so a GPS source the stack cannot use is refused here.
        gps_block, gps_next = self.gps_block(target, inst)
        if gps_block:
            return ActionResult(False, f"Cannot {op} '{target}': {gps_block}",
                                next_commands=gps_next or ["lhpc gps"])
        return radio_start.power_refusal(self, target, op, inst)

    def _radio_refusal(self, target: str, op: str, inst):
        """The refusal of a target that the hardware list has no radio for, or None."""
        why = self.hardware_block(target, inst) or self.radio_mode_block(target, inst)
        return ActionResult(False, f"Cannot {op} '{target}': {why}", next_commands=["lhpc hardware"]) if why else None

    @invalidates_snapshot
    def start(self, target: str, apply: bool = False, stop_owners: bool = False,
              band: str = "", auto_install_ctx=None, *,
              _before_start_locked=None, _operator: bool = True, _ensured: bool = False,
              position: dict | None = None, position_note: str = "", inst=None) -> ActionResult:
        """Start `target` with its saved configuration, or plan it with `apply=False`. The apply holds the lifecycle
        locks, with `stop_owners` also those of the stacks it stops. The plan takes the apply's identity and MeshCore
        position decisions.

        `_before_start_locked` is the hook of boot restore and of the detached web job: called on an apply with every
        lock held, before the launch. An ActionResult it returns cancels the start; a first-start save stays. It is an
        argument, not state on this service, as threads share the service."""
        band, _why = instances.radio_band(self, target, inst, band)
        if _why or (_r := self._controller_refusal(target)) is not None:
            return ActionResult(False, f"Refusing to start: {_why}") if _why else _r
        if (_r := self._gui_fallback_refusal(target, inst)) is not None:
            return _r
        if (_r := self._meshcore_mode_refusal(target, inst)) is not None:
            return _r
        with (instances.first_start(self, self._owner_stack_id(target), inst, apply) if not _ensured
              else contextlib.nullcontext()) as _r:                     # (a restart's start: taken at its entry)
            return _r or self._start_entry(target, apply, stop_owners, band, auto_install_ctx, _before_start_locked,
                                           _operator, _ensured, position, position_note, inst)

    def _start_entry(self, target, apply, stop_owners, band, auto_install_ctx, _before_start_locked, _operator,
                     _ensured, position, position_note, inst) -> ActionResult:
        """start() after its first-start step (instances.first_start): the plan or the guarded apply."""
        from . import reslock
        if auto_install_ctx is not None:
            order = self._run_order(target, inst) or []
            ctx_err = self._auto_install_ctx_error(
                auto_install_ctx, {c.source.path for _, c in order if c.source})
            if ctx_err:
                return ActionResult(False, f"Refusing to start '{target}': {ctx_err}")
        if (_bref := self.band_refusal(target, band, "start")) is not None:
            return _bref            # plan and apply take the SAME decision on an explicit band
        slot0 = inst is None and self._owner_stack(target) is not None and not self._is_daemon_target(target)
        if not apply:
            inst = instances.copy_of(self, self._owner_stack_id(target), band=band)[0] if slot0 else inst   # advisory
            # The apply's identity and MeshCore position decisions, in its order.
            _ob = self.operation_band(target, band)
            _order, _radio = self._order_radio(target, _ob, inst)
            if (_r := self._start_outer_refusal(target, _order, _ob, _radio, position,
                                                position_note, inst)[0]) is not None:
                return _r
            return self._start_impl(target, apply=False, stop_owners=stop_owners, band=band, inst=inst)
        # The lock order: admission, config stability, the lifecycle locks.
        try:
            with self._admit_and_acquire_guards("start", target, band, stop_owners,
                                                _ensured, inst=inst) as (_op_band, _order, _radio):
                inst = instances.copy_of(self, self._owner_stack_id(target), band=_op_band)[0] if slot0 else inst
                # The identity, then the MeshCore position, under every lock and before the launch. The position is
                # passed down, so it is decided once.
                _r, position, _pos_note = self._start_outer_refusal(
                    target, _order, _op_band, _radio, position, position_note, inst)
                if _r is not None:
                    return _r
                # Every lock is held and nothing is launched yet.
                if _before_start_locked is not None:
                    _hook_refusal = _before_start_locked()
                    if _hook_refusal is not None:
                        return _hook_refusal
                # On the resolved band: the argument as given could resolve to another one after a marker change.
                _res = self._start_impl(target, apply=True, stop_owners=stop_owners,
                                        band=_op_band, position=position, position_note=_pos_note, inst=inst)
                # The operator's stop intent, from the launch's result.
                if _operator and self._start_supersedes_stop_intent(target, _res):
                    self._clear_stop_intent(instances.key(target, inst))
                return _res
        except (AdmissionRefused, reslock.ResourceBusy, SourceTxnBlocked, OSError,
                PathContainmentError, _ohs.OneStoreError) as exc:
            return self._guard_refusal("start", target, exc)

    def _restart_ensure_band(self, target: str, band: str, inst=None) -> str:
        """A restart's band, resolved under admission. The openHop file step comes first: it must run before the
        restart's shared config guard."""
        _ohs.restart_ensure(self, target, inst)
        return self.operation_band(target, band)

    @contextlib.contextmanager
    def _admit_and_acquire_guards(self, op: str, target: str, band: str, stop_owners: bool, ensured: bool = False, inst=None):
        """The guards of an applied start, in lock order: admission, config stability, the lifecycle locks. Yields
        `(op_band, order, radio)`. The band is resolved once, under admission: the dismissal of an interactive marker
        cannot move it. The daemon's `radio`, read under config stability, decides which bands the locks cover."""
        with self._admission_guard(op, instances.key(target, inst)):
            op_band = self.operation_band(target, band)
            if not ensured:                              # under admission, before the shared guard
                _ohs.start_ensure(self, target, nested=bool(getattr(self._cfg_stable_state, "depth", 0)), inst=inst)
            with self._config_stable():
                order, radio = self._order_radio(target, op_band, inst)
                with self._lifecycle_guard(op, target, op_band, stop_owners=stop_owners,
                                           radio=radio, inst=inst):
                    yield op_band, order, radio

    def _start_supersedes_stop_intent(self, target: str, res: ActionResult) -> bool:
        """Whether an operator's start of a stack ends its standing stop intent: it succeeded, or it left a component of
        the stack itself up. A partial start counts, as boot restore would else leave out a stack that runs. The
        daemon's row does not, and a component that a failed start stopped again has its stop outcome."""
        return self.stack(target) is not None and (
            res.ok or any(r.action == "start" and r.outcome in
                          (Outcome.STARTED, Outcome.VERIFIED, Outcome.ALREADY_HEALTHY)
                          and (self.stack_of(r.component) or r.stack) == target
                          for r in (res.results or ())))

    @staticmethod
    def _guard_refusal(op: str, target: str, exc: BaseException) -> ActionResult:
        """The refusal for a guard that was not taken, and for an OSError or PathContainmentError from the guarded
        body."""
        if isinstance(exc, AdmissionRefused):
            return admission_refusal(exc)
        if isinstance(exc, (OSError, PathContainmentError)):
            return ActionResult(False, f"Cannot {op} '{target}': configuration guard unavailable "
                                f"({exc})", next_commands=[f"lhpc status {target}"])
        return ActionResult(False, f"Cannot {op} '{target}': {exc}",
                            next_commands=[f"lhpc status {target}"])

    def _start_impl(self, target: str, apply: bool = False, stop_owners: bool = False,
                    band: str = "", position: dict | None = None,
                    position_note: str = "", inst=None) -> ActionResult:
        """The start below the public entry. The apply holds the config guard here too, so a direct call cannot skip it;
        a plan takes none."""
        if not apply:
            prep = self._prepare_from_fresh_evidence(target, band, stop_owners, position,
                                                     position_note, apply=False, inst=inst)
            return prep if isinstance(prep, ActionResult) else self._start_preview(prep)
        try:
            return self._start_coordinator(target, stop_owners, band, position, position_note, inst)
        except (AdmissionRefused, SourceTxnBlocked, OSError, PathContainmentError) as exc:
            # The config guard is busy (an auto-install holds it exclusively), or a read failed.
            return self._guard_refusal("start", target, exc)

    def band_refusal(self, target: str, band: str, op: str):
        """The refusal of an explicit band that this box does not serve or the stack cannot run on, else None: it is not
        replaced by another one."""
        if op == "stop":
            return None    # a stop is never refused by its band
        if not band:
            return None
        active = self.radio_bands()
        if active and band not in active:
            return ActionResult(
                False, f"Cannot {op} '{target}' on {band} MHz: this box serves "
                f"{' and '.join(active)}.",
                details=[f"  [blocked] {band} MHz is not served by the configured hardware"],
                next_commands=["lhpc hardware"])
        allowed = self.stack_bands(target)
        if allowed and band not in allowed:
            return ActionResult(
                False, f"Cannot {op} '{target}' on {band} MHz: it runs on "
                f"{' or '.join(allowed)}.", next_commands=[f"lhpc status {target}"])
        return None

    def _launch_band_hint(self, target: str, band: str) -> str:
        """The band that an operation on `target` applies to: `band`, else the one the stack runs on, else the one its
        interactive marker names, else "" (the caller falls back to the declared primary). The marker is read only while
        the terminal fallback of a GUI app is what runs here: a stale one must not override a usable desktop app."""
        sid = self.stack_of(target) or target
        got = band or self.launch_band(sid, "")
        if got:
            return got
        st = self.stack(sid)
        if st is not None and self.gui_fallback_active(st):
            return interactive_markers.one_band(self.interactive_shown(sid))
        return ""

    def _gui_fallback_refusal(self, target: str, inst=None):
        """The refusal of a direct start of a terminal fallback (an interactive component beside a `gui_optional` main),
        else None: only a stack start writes the configuration it shares. The prepare takes it too, for the internal
        callers."""
        if self.stack(target) is not None:
            return None
        for stack in self.stacks():
            for c in stack.components:
                if c.id != target:
                    continue
                main = next((m for m in stack.components if m.id == stack.main), None)
                if (c.interactive and c.id != stack.main
                        and main is not None and main.gui_optional):
                    return ActionResult(
                        False,
                        f"Cannot start '{target}': it shares {stack.main}'s configuration "
                        f"(callsign, audio device and radio params), which only a stack "
                        f"start generates — run: lhpc stack start {instances.named(self, stack.id, inst)}",
                        next_commands=[f"lhpc stack start {instances.named(self, stack.id, inst)}"])
                return None
        return None

    def _start_coordinator(self, target: str, stop_owners: bool, band: str,
                           position: dict | None, position_note: str, inst=None) -> ActionResult:
        """An applied start in its phases: prepare, execute, verify, the roll-back of a failed one, finalize. The config
        guard is re-entrant: the public `start` holds it already, a direct `_start_impl` apply takes it here."""
        with self._config_stable():
            prep = self._prepare_from_fresh_evidence(target, band, stop_owners, position,
                                                     position_note, apply=True, inst=inst)
            if isinstance(prep, ActionResult):
                return prep                 # a refusal, or the already-healthy no-op
            run = StartRun(out=[], results=[], presented=set(), daemon_launched=set(),
                           life=self._lifecycle(), pre_marker=None)
            try:
                stopped = self._execute_start(prep, run)
            except (OSError, PathContainmentError) as exc:
                # The error is the failed row, so what was launched before it is rolled back below.
                run.results.append(CompResult(
                    component=prep.target, stack=prep.start_sid, action="start",
                    outcome=Outcome.FAILED, summary=f"the start stopped on an error: {exc}"))
                run.out.append(f"  [failed] {prep.target}: the start stopped on an error ({exc})")
                stopped = run
            if isinstance(stopped, ActionResult):
                return stopped              # refused: not every conflicting owner is proven stopped
            failed, required_manual = verify_start(prep, run.results,
                                                   run.presented)
            if failed:
                # A failed start stops what it launched, or a row names what stayed up. A start that only waits for a
                # manual step (chat's TUI) is not failed and keeps its daemon.
                run.out += self._roll_back_start(run.life, prep.order, run.results,
                                                 prep.cfg_band, run.daemon_launched, run.joined, inst=prep.inst)
            return self._finalize_start(prep, run, failed, required_manual)

    def _prepare_from_fresh_evidence(self, target: str, band: str, stop_owners: bool,
                                     position: dict | None, position_note: str, *,
                                     apply: bool, inst=None):
        """Every input of the start, resolved once from the saved configuration, and the refusals before the first stop
        or spawn: the PreparedStart, or the ActionResult that ends the start here. The apply adds the already-healthy
        shortcut and the preflight; a plan takes them in `_start_preview`."""
        order = self._run_order(target, inst)
        if order is None:
            return ActionResult(False, f"Unknown stack or component '{target}'.",
                                next_commands=["lhpc list"])
        if (_r := self._gui_fallback_refusal(target, inst)) is not None:
            return _r
        if (_r := self._meshcore_mode_refusal(target, inst)) is not None:
            return _r
        if (_r := self._start_static_refusal(target, "start", inst)) is not None:
            return _r
        # An explicit band, else the one `_launch_band_hint` finds (the running one first), else the declared primary.
        # An optional client (sideband) started in a stack that runs on 433 must not resolve to the primary.
        cfg_band = self._config_band(target, self._launch_band_hint(target, band))
        # Not `cfg_band`: the daemon has no per-band config, so that is "" for it, and a daemon start on 433 would ask
        # for all bands.
        op_band = self.operation_band(target, band)
        _sid = self.stack_of(target) or target
        # A stack with fixed ports only (Reticulum's one node) runs one instance at a time.
        _rid = commands.own_rid(inst)             # on the owner's own radio its live members are the same node
        _mine = {instances.key(_sid, commands.Instance(m)) for m in _rm.owner_members(self, _rid)} if _sid == _ri.STACK_ID else set()
        if (not self._is_daemon_target(_sid) and instances.fixed_ports_only(self.stack(_sid))
                and (_run := [k for k in sorted(f"{_sid}@{r}" for r in instances.recorded(self, _sid)) if k != instances.key(_sid, inst) and k not in _mine])
                and not _rm.joining(self, inst)):                       # a member joins the running node
            if _sid == _ri.STACK_ID and (_own := _rm.owner_record(self)) is not None and _rid:
                return ActionResult(False, f"Reticulum runs on {_own['rid']}. Connect {_rid} to that node? (live, no restart) Restart "
                                           f"MeshChat afterwards to see {_rid} in its interfaces.", data={"connect": {"node": _own["rid"], "radio": _rid}},
                                    next_commands=[f"lhpc stack start {_sid}@{_rid} --join --yes"])
            return ActionResult(False, f"'{_sid}' runs one instance at a time (one node, fixed ports): {_run[0]} runs",
                                next_commands=[f"lhpc stack stop {_run[0]} --yes"])
        # On the band this start will use, not only on an explicit one: a start without a band can resolve to the
        # primary, which the running chain need not be on.
        _dep_block = self._dep_band_block(target, order, band or cfg_band, inst)
        if _dep_block is not None:
            return _dep_block
        radio, tx = self._daemon_needs(order, op_band)
        # The stack whose daemon params to apply once the daemon is up (a direct component target
        # resolves to its owning stack).
        start_sid = self._owner_stack_id(target)
        _id_band = self._launch_band_hint(target, band)
        # An inherited operator callsign is a launch value and is not saved: the config files and the post-start get
        # what the identity check approved.
        params, file_over = self._materialize_inherited_identity(target, _id_band, inst)   # an instance's own
        # Saved values that the launch would reject refuse here, before an owner is stopped or a config file is written.
        if (_cfg_err := self._saved_launch_refusal(target, band, "start", inst)) is not None:
            return _cfg_err
        prep = prepare_start(
            target=target, band=band, cfg_band=cfg_band, op_band=op_band, order=order,
            radio=radio, tx=tx, start_sid=start_sid, target_is_stack=self.stack(target) is not None,
            params=params, file_over=file_over, position=position, position_note=position_note,
            stop_owners=stop_owners, inst=instances.with_bases(self, {s.id for s, _c in order}, inst))
        if not apply:
            return prep
        # Before the owners: a target that is healthy already stops nothing and launches nothing, also with
        # `stop_owners`.
        if instances.already_healthy(self, target, order, radio, inst, cfg_band):  # this instance's own
            # Reported as running is only what the health check judged: an interactive component other than the main
            # counts by its marker, and a GUI component that cannot run here is skipped.
            def _judged(stack, comp):
                if comp.kind in (ComponentKind.LIBRARY, ComponentKind.FIRMWARE):
                    return False
                if comp.interactive and comp.id != stack.main:
                    return False
                return not (comp.gui_optional and (
                    comp.id in self.gui_unavailable_components(stack)
                    or (self.needs_display(comp) and not self.display_available())))
            _hres = [CompResult(component=comp.id, stack=stack.id, action="start",
                                outcome=Outcome.ALREADY_HEALTHY, summary="already running")
                     for stack, comp in order if _judged(stack, comp)]
            return ActionResult(True, f"'{target}' already healthy — nothing to start.",
                details=[f"  [already_healthy] {r.component}: already running" for r in _hres]
                + self._lifecycle().spi_running_warnings(order),
                results=tuple(_hres), next_commands=[f"lhpc status {target}"])

        # The preflight, before an owner is stopped, a config file is written or anything is launched: the firewall
        # gate, an ambiguous saved value and, without `stop_owners`, the running holders of a needed resource.
        if (_r := self._start_preflight_refusal(target, order, band, radio, "start",
                                                check_blockers=not stop_owners,
                                                render=True, inst=inst)) is not None:
            return _r
        return prep

    def _start_preview(self, prep) -> ActionResult:
        """The start's plan: what the apply would do per component, its firewall gate and ambiguity refusal, and the
        running holders as `[conflict]` details. The apply decides again under its own guards."""
        target, band, order, radio, tx, cfg_band = (prep.target, prep.band, prep.order,
                                                    prep.radio, prep.tx, prep.cfg_band)
        details = []
        cmds = []   # copyable commands the operator must run themselves
        for _stack, comp in order:
            if comp.id == self.DAEMON_ID:
                kept, owned = self._daemon_arbitrated_bands(radio)
                if owned:
                    served = "+".join(kept) if kept else "none"
                    skips = ", ".join(f"{b} owned by {owned[b]}" for b in sorted(owned))
                    details.append(f"  [daemon] start/ensure --radio {served} ({skips} — skipped)"
                                   + (f", TXMODE={tx}" if tx else ""))
                else:
                    _r = commands.own_rid(prep.inst) if self._is_daemon_target(target) else ""   # one radio's daemon
                    _on = f"{radio_start.daemon_radio(self, _r)[1]} --id {_r}" if _r else (radio or "all bands")
                    details.append(f"  [daemon] start/ensure --radio {_on}" + (f", TXMODE={tx}" if tx else ""))
            elif comp.interactive:
                # As on the apply: the terminal variant is offered only where the GUI main cannot run.
                _st = self.stack_of(comp.id)
                _stk = self.stack(_st) if _st else None
                _m = (next((c for c in _stk.components if c.id == _stk.main), None)
                      if _stk else None)
                if (comp.id != getattr(_stk, "main", None)
                        and _m is not None and _m.gui_optional
                        and not self.gui_fallback_active(_stk)):
                    details.append(f"  [skip] {comp.id}: {_stk.main} runs on this box — "
                                   "the terminal variant is the fallback for boxes "
                                   "without a graphical environment")
                    continue
                cmd = self.manual_start_command(comp, prep.inst)
                details.append(f"  [manual] {comp.id} is interactive — the daemon is "
                               "ensured, then run it yourself in a terminal:")
                details.append(f"    {cmd}")
                cmds.append(cmd)
            elif comp.units and not comp.run_argv:
                cmd = f"sudo systemctl start {comp.units[0].name}"
                details.append(f"  [manual] {comp.id} is a system service — start it with:")
                details.append(f"    {cmd}")
                cmds.append(cmd)
            elif comp.gui_optional and (
                    comp.id in self.gui_unavailable_components(_stack)
                    or (self.needs_display(comp) and not self.display_available())):
                # The apply skips it too: no GUI toolkit or no display.
                details.append(f"  [skip] {comp.id}: GUI component — not applicable on this "
                               "box (no graphical toolkit or display)")
            else:
                details.append(f"  [start] {comp.id} (band {cfg_band or comp.band or '-'})")
        # Behind the apply's healthy shortcut. The holders stay plan details: the web's confirm step reads them.
        if not instances.already_healthy(self, target, order, radio, prep.inst, cfg_band) and (
                _r := self._start_preflight_refusal(target, order, band, radio, "start",
                                                    check_blockers=False,
                                                    render=False, inst=prep.inst)) is not None:
            return _r
        blockers = self.run_blockers(target, band, radio, prep.inst)
        for bl in blockers:
            details.append(f"  [conflict] {bl['resource']} is held by running stack "
                           f"'{bl['holder_stack']}' ({bl['holder']})")
        if not blockers and (_spi := self._spi_shared_warning(target, band, radio, prep.inst)):
            details.append(f"  [warning] {_spi}")
        details += [f"  [warning] {w}" for w in (*_ohs.start_warnings(self, target, prep.inst), *instances.support_warnings(self, target, prep.inst))]
        return ActionResult(True, f"Run plan for '{instances.key(target, prep.inst)}': {len(order)} component(s) in order.",
                            details=details,
                            next_commands=[f"lhpc stack start {instances.named(self, target, prep.inst, band)} --yes"],
                            data={"changes": len(order), "blockers": blockers,
                                  "commands": cmds})

    def _execute_start(self, prep, run):
        """Stop the conflicting owners (`stop_owners`), clear the activity window of the start's bands, then start the
        components in run order, each with its gates, config files, spawn and checks. A launch that fails a check is
        stopped again. Fills `run` as it goes, so that a launch is rolled back also when an error cuts the start short,
        and returns it, or the refusal when an owner was not stopped."""
        target, band, order, radio = prep.target, prep.band, prep.order, prep.radio
        cfg_band, position, start_sid = prep.cfg_band, prep.position, prep.start_sid
        params, file_over = prep.params, prep.file_over
        # Recorded with every launch of this start, so that boot restore does not widen a component's start to its
        # stack.
        _req_target, _req_scope = target, prep.scope
        life = run.life
        blockers = self.run_blockers(target, band, radio, prep.inst) if prep.stop_owners else []
        if blockers:
            prelude = []
            unstopped = []

            def stop_owner(o, b=""):                  # a holder `<sid>@<rid>` is stopped as that instance
                sid_o, _, rid_o = o.partition("@")
                o = sid_o if rid_o == "<rid>" else o   # a holder no record tells: its stack
                ores = self.stop(sid_o, apply=True, _operator=False, band=b,
                                 inst=instances.resolve(self, o)[1] if "@" in o else None)
                name = f"'{o}'" + (f" on {b}" if b else "")
                if ores.ok:
                    prelude.append(f"  [stopped] conflicting stack {name}")
                else:
                    unstopped.append(o)
                    prelude.append(f"  [blocked] conflicting stack {name} did not stop "
                                   f"(verified): {ores.summary}")
                    prelude.extend(ores.details)
            # The app stacks first: a whole stop of the daemon takes down its clients on every band. Then the daemon,
            # only on the bands still held: a stopped app often released its band already.
            daemon_sid = self.stack_of(self.DAEMON_ID) or "daemon"
            for o in instances.holder_stops(self, [bl for bl in blockers if bl["holder_stack"] != daemon_sid], daemon_sid):
                stop_owner(o)
            if not unstopped and any(bl["holder_stack"] == daemon_sid for bl in blockers):
                left = [bl for bl in self.run_blockers(target, band, radio, prep.inst)
                        if bl["holder_stack"] == daemon_sid]
                bands = sorted({bl.get("band", "") for bl in left})
                # A daemon process that serves more bands stops on all of them: refuse rather than stop the clients of a
                # band this start does not need.
                needed = set(self._operation_bands(target, band, radio, "start"))
                for b in [b for b in bands if b]:
                    extra = set(self._operation_bands(daemon_sid, b, "", "stop")) - needed - {b}
                    hit = self.stop_dependents(daemon_sid, bands=extra) if extra else []
                    if hit:
                        apps = sorted({bl["holder_stack"] for bl in blockers} - {daemon_sid})
                        return ActionResult(
                            False,
                            f"Cannot run '{target}': the daemon on {b} also serves "
                            f"{', '.join(sorted(extra))} (one process); stopping it would stop "
                            f"{', '.join(hit)} too. "
                            + (f"{', '.join(apps)} {'was' if len(apps) == 1 else 'were'} stopped; "
                               if apps else "") + "the daemon was not.",
                            details=[*prelude, f"  [blocked] daemon {b}: one process with "
                                     f"{', '.join(sorted(extra))} — {', '.join(hit)} left running"],
                            next_commands=[*(f"lhpc stack stop {k}" for h in hit for k in instances.stop_keys(self, h)),
                                           f"lhpc stack start {instances.named(self, target, prep.inst, band)} --yes"])
                for b in ([""] if "" in bands else bands):
                    stop_owner(daemon_sid, b)
            if unstopped:
                # Do not launch the target while a conflicting owner is still up.
                return ActionResult(
                    False,
                    f"Cannot run '{target}': conflicting stack(s) {', '.join(unstopped)} "
                    "could not be verified stopped.",
                    details=prelude,
                    next_commands=[f"lhpc status {o}" for o in unstopped])
            time.sleep(1.0)  # let sockets/locks release
            # `self.stop` drops the snapshot memo, so the snapshot below is fresh.
        else:
            prelude = []
        # After the owner stops and before the first spawn: the RX/TX window, for the bands of this start alone.
        for _b in sorted(self._operation_bands(target, band, radio, "start")):
            self.clear_daemon_feed(_b, commands.own_rid(prep.inst))    # its radio's window; none named: the band's radios

        snap = self.build_snapshot()
        st_index = snap.component_states()
        out = run.out
        out.extend(prelude)
        results = run.results            # TYPED per-component outcomes (source of truth)
        daemon_ok = True                # gate dependents on verified daemon readiness
        daemon_gate = ""                # a refusal of THIS stack's daemon config (not a daemon failure)
        daemon_launched = run.daemon_launched   # daemon bands this start launched (roll-back scope)

        presented = run.presented        # components whose copy-paste start command was shown
        def record(comp, stack, outcome, summary, command="", note=""):
            # The command has a line of its own and the `note` the next one: the operator pastes that line into a shell.
            if command:
                presented.add(comp.id)
            results.append(CompResult(component=comp.id, stack=stack.id, action="start",
                                      outcome=outcome,
                                      summary=f"{summary} {command}" if command else summary))
            out.append(f"  [{outcome.value}] {comp.id}: {summary}")
            if command:
                out.append(f"    {command}")
            if note:
                out.append(f"    ({note})")

        skipped = run.skipped            # optional components left out
        def _refuse(comp, stack, why):   # a stack start skips an optional part; a direct start or a required part blocks
            if not (_target_is_stack and stack.skippable(comp.id)):
                return record(comp, stack, Outcome.BLOCKED, why)
            skipped.append(f"{comp.id}: {why} — not started; the rest of {stack.id} starts")
            record(comp, stack, Outcome.SKIPPED, skipped[-1].split(": ", 1)[1])

        # Per component: a direct start writes no sibling's config and passes its run values to no dependency.
        _target_is_stack = prep.target_is_stack
        # The restart-required markers, read while the configuration is stable. A save during the post-start, which
        # releases the guard, must keep its warning: the end clears only a marker that is still this one.
        _pre_marker = {k: self.restart_required(k) for k in instances.marker_keys(self, target, prep.inst)} if _target_is_stack else {}
        def _comp_overrides(comp_id):
            if not (_target_is_stack or comp_id == target):
                return None
            return self._overrides_for_comp(target, "file", file_over, comp_id)

        run.joined = _rm.joining(self, prep.inst)
        for stack, comp in order:
            if run.joined and comp.id == _ri.NODE_ID:     # a member's rns step attaches (its order holds no client:
                why = _rm.attach(self, instances.member_of(self, stack.id, run.joined), run.joined)   # _run_order)
                record(comp, stack, Outcome.BLOCKED if why else Outcome.VERIFIED,
                       f"{_rm.failed_state(self, run.joined)}: {why}" if why else "connected to the Reticulum node (live, no restart)")
                continue
            state = instances.start_state(self, stack.id, comp, prep.inst, cfg_band, st_index[comp.id].run_state, st_index[comp.id])
            running = state == RunState.RUNNING        # DEGRADED is NOT healthy
            # Not healthy, and no second launch. A GPS feed is judged by the rule of a fresh start
            # (`_gps_feed_admission`): under `auto` one whose source is missing counts as running.
            if state == RunState.DEGRADED and comp.id != self.DAEMON_ID:
                if str(getattr(comp, "readiness", "")) == "gps-feed":
                    feed_ok, ev = self._gps_feed_admission(comp, prep.inst)
                    if feed_ok:
                        record(comp, stack, Outcome.ALREADY_HEALTHY, f"already running ({ev})")
                        continue
                record(comp, stack, Outcome.BLOCKED, "running but DEGRADED (a ready "
                       "endpoint is missing) — stop it and re-run")
                continue
            if comp.id == self.DAEMON_ID:
                # The daemon bands this start launched, by the records the ensure added: its VERIFIED row reads the same
                # for a band that was served already.
                _known = {r["launch_id"] for r in life.owned_records(comp.id)}
                dlines, dok, dgate = self._ensure_daemon(life, stack, comp, running, radio,
                                                         start_sid, requested_target=_req_target,
                                                         start_scope=_req_scope,
                                                         rid=commands.own_rid(prep.inst))   # its radio; none: each radio of the band
                daemon_launched |= {r["band"] for r in life.owned_records(comp.id)
                                    if r["launch_id"] not in _known}
                out.extend(dlines)
                results.append(CompResult(component=comp.id, stack=stack.id, action="start",
                    outcome=(Outcome.VERIFIED if dok else Outcome.FAILED),
                    summary="daemon ready" if dok else self._daemon_failure_reason(dlines)))
                daemon_ok = dok and not dgate
                daemon_gate = dgate
                continue
            # Without a ready daemon, or with this stack's daemon config refused (`daemon_gate`), a dependent does not
            # start and names the reason.
            if not daemon_ok and self.DAEMON_ID in comp.depends_on:
                record(comp, stack, Outcome.BLOCKED,
                       f"not started: {daemon_gate}" if daemon_gate
                       else "daemon not ready — not started")
                continue
            # The same for every other dependency. lxmd, nomadnet and sideband use the config dir of `rns`: one that
            # starts without it can become the shared-instance owner and take the LoRa radio itself.
            unmet = self._unmet_dependencies(comp, order, results)
            if unmet:
                record(comp, stack, Outcome.BLOCKED,
                       f"depends on {', '.join(unmet)}, which did not start — not started")
                continue
            if running:
                # A foreign process of the same name reads as RUNNING too, so the endpoints must be present (an
                # instance's at its own address).
                if str(getattr(comp, "readiness", "")) == "endpoint" and not all(
                        e.present for e in instances.endpoint_statuses(self, st_index[comp.id], prep.inst)):
                    record(comp, stack, Outcome.BLOCKED,
                           "a process is running but not ready "
                           "(foreign or half-started) — stop it and re-run")
                    continue
                record(comp, stack, Outcome.ALREADY_HEALTHY, "already running")
                continue
            # Its sources changed since the last build, so the venv still holds the old driver. Only for a build from
            # source: on an installed binary the receipt decides (`_binary_ready`).
            if comp.build_marker and comp.build_requires and self._binary_ready(comp) is None \
                    and not self._build_complete(comp):
                record(comp, stack, Outcome.BLOCKED,
                       "its sources changed since the last build — rebuild first "
                       f"({self.build_remedy(stack.id, comp.id, st_index[comp.id].source_state)})")
                continue
            # A GUI component that cannot run here is skipped, not failed: its toolkit is missing, or no graphical
            # session runs. A box can have the toolkit and no session (a desktop image used over SSH).
            _toolkit_missing = comp.gui_optional and any(
                getattr(r, "gui", False) for r in life.missing_requirements(comp))
            if _toolkit_missing or (self.needs_display(comp) and not self.display_available()):
                # Its config file is written all the same, as another component can read it (voice's terminal variant
                # runs on the GTK component's).
                if comp.config_file:
                    cw = self.write_config_files(comp.id, cfg_band, _comp_overrides(comp.id),
                                                 position=position, inst=prep.inst)
                    mine = [w for w in cw if w.component == comp.id]
                    bad = next((w for w in mine if w.status in ("failed", "no-base")), None)
                    if bad:
                        record(comp, stack, Outcome.BLOCKED,
                               f"config generation failed ({bad.path}: {bad.detail})")
                        continue
                record(comp, stack, Outcome.SKIPPED,
                       "GUI toolkit not installed — headless-safe default (--with-gui "
                       "installs it on a machine with a display)" if _toolkit_missing else
                       "needs a graphical session; none is running on this box "
                       "(start it from the desktop, not over SSH)")
                continue
            if comp.source and not self._source_present(comp) and (_why := self.install_blocker(comp)):
                _refuse(comp, stack, _why)
                continue
            if comp.interactive:
                # The operator starts an interactive component in a terminal. The terminal variant of a GUI app (a
                # component beside a `gui_optional` main) shares the main's config and audio device, so it has gates of
                # its own.
                _main = next((c for c in stack.components if c.id == stack.main), None)
                _fallback = (comp.id != stack.main
                             and _main is not None and _main.gui_optional)
                if _fallback:
                    # First: where the GUI main can run the variant is not offered, so no gate below may turn the skip
                    # into a failure.
                    if not self.gui_fallback_active(stack):
                        record(comp, stack, Outcome.SKIPPED,
                               f"{stack.main} runs on this box and owns the shared "
                               "configuration and audio device — the terminal variant is the "
                               "fallback for boxes without a graphical environment")
                        continue
                    # The gates come before the pre-steps, the marker and the command.
                    blocker = self.install_blocker(comp)
                    if blocker:
                        record(comp, stack, Outcome.BLOCKED, f"interactive but {blocker}")
                        continue
                    miss = self.start_blocking_requirements(comp)
                    if miss:
                        from .lifecycle import req_remediation
                        record(comp, stack, Outcome.BLOCKED, "; ".join(
                            req_remediation(r, bool(r.groups) and life.group_grant_pending(r)) for r in miss))
                        continue
                    # A conflict blocks the terminal variant too, judged for its instance.
                    if (_held := self._running_conflicts(comp, cfg_band, prep.inst)):
                        record(comp, stack, Outcome.BLOCKED, "resource conflict: " + "; ".join(_held))
                        continue
                    # The main owns the shared config and must have completed in this run: no command over an absent or
                    # stale config.
                    owner = next((r for r in results if r.component == stack.main), None)
                    if owner is None or owner.outcome not in (
                            Outcome.SKIPPED, Outcome.ALREADY_HEALTHY,
                            Outcome.STARTED, Outcome.VERIFIED):
                        _why = owner.outcome.value if owner is not None else "was not visited"
                        record(comp, stack, Outcome.BLOCKED,
                               f"{stack.main} owns the shared configuration and did not "
                               f"complete ({_why}) — resolve that first")
                        continue
                # Its own config file. When that fails, neither the marker is written nor the command shown.
                if comp.config_file:
                    cw = self.write_config_files(comp.id, cfg_band, _comp_overrides(comp.id),
                                                 position=position, inst=prep.inst)
                    mine = [w for w in cw if w.component == comp.id]
                    bad = next((w for w in mine if w.status in ("failed", "no-base")), None)
                    if bad:
                        record(comp, stack, Outcome.BLOCKED,
                               f"interactive start blocked — required config could not be "
                               f"generated ({bad.path}: {bad.detail})")
                        continue
                # The launch runs the pre-steps of the other components. Here they must run before the command is shown:
                # voice's terminal variant finds its config through a link that one of them makes.
                if comp.pre_steps:
                    try:
                        commands.run_pre_steps(comp.pre_steps, str(self._paths.runtime_root),     # its instance's
                                               str(life.source_dir(comp)), cfg_band, inst=prep.inst or commands.TEMPLATE)
                    except commands.CommandError as exc:
                        record(comp, stack, Outcome.BLOCKED,
                               f"interactive start blocked — pre-start setup failed: {exc}")
                        continue
                marked = self.mark_shown(stack.id, prep.inst, cfg_band)
                blocker = self.install_blocker(comp)
                marker_note = ("" if marked else
                               " (note: Home may not show the start command)")
                if blocker:
                    _refuse(comp, stack, f"interactive but {blocker}")
                else:
                    # In a terminal there is no dashboard card, so the result carries the command, for the interactive
                    # main (chat) too. lhpc cannot restart an app that the operator runs: the note says that it keeps
                    # its config.
                    record(comp, stack, Outcome.MANUAL_REQUIRED,
                           f"interactive — run it yourself in a terminal{marker_note}:",
                           command=self.manual_start_command(comp, prep.inst),
                           note="an already-running instance keeps its previous config "
                                "until you restart it")
                continue
            if comp.units and not comp.run_argv:
                # Run by systemd as root: lhpc observes it and does not start it.
                record(comp, stack, Outcome.MANUAL_REQUIRED,
                       f"system service — start with: sudo systemctl start {comp.units[0].name}")
                continue
            miss = self.start_blocking_requirements(comp)
            if miss:
                # `req_remediation` words each requirement: a group grant that is configured but not yet effective needs
                # a restart, not a second `usermod`.
                from .lifecycle import req_remediation
                record(comp, stack, Outcome.BLOCKED,
                       "; ".join(req_remediation(r, bool(r.groups) and life.group_grant_pending(r))
                                 for r in miss))
                continue
            if (_held := self._running_conflicts(comp, cfg_band, prep.inst)):
                record(comp, stack, Outcome.BLOCKED, "resource conflict: " + "; ".join(_held))
                continue
            if (_why := self.install_blocker(comp)):
                _refuse(comp, stack, _why)
                continue
            # The component's config file, for the chosen band. A failure blocks the launch: no start on a stale or
            # absent one.
            if comp.config_file:
                cw = self.write_config_files(comp.id, cfg_band, _comp_overrides(comp.id),
                                             position=position, inst=prep.inst)
                mine = [w for w in cw if w.component == comp.id]
                bad = next((w for w in mine if w.status in ("failed", "no-base")), None)
                if bad:
                    record(comp, stack, Outcome.BLOCKED,
                           f"config generation failed ({bad.path}: {bad.detail})")
                    continue
            self._rflog_roll_at_start(comp.id)
            # The component's own run values, so that another one's value of the same name cannot reach its argv. An
            # inherited identity (`_materialize_inherited_identity`) comes on top.
            comp_cfg = dict(self.stack_config(comp.id, cfg_band, prep.inst))      # an instance's own
            if _target_is_stack or comp.id == target:
                comp_cfg.update(self._overrides_for_comp(target, "run", params, comp.id))
            # One announcer per component, which names each of its logs once: the start's and the post-start's.
            announcer = self._log_announcer(comp.id, out)
            inst, why = radio_start.client_instance(self, comp, cfg_band or comp.band, prep.inst)   # the instance
            if why:
                record(comp, stack, Outcome.BLOCKED, why)
                continue
            res = life.start(stack, comp, comp_cfg, band=cfg_band,
                             requested_target=_req_target, start_scope=_req_scope, inst=inst, daemon=radio_start.daemon_values(self, stack.id, inst))
            if res.log_path:
                announcer(f"start-{comp.id}", res.log_path)
            if not res.ok:
                # A launch that is neither owned nor proven ended is UNVERIFIED, not a plain failure.
                record(comp, stack,
                       Outcome.UNVERIFIED if res.unverified else Outcome.FAILED,
                       f"start failed: {res.detail} (log {res.log_path})")
                continue
            # Before the readiness poll, so that the operator sees the expected wait as it begins, in the component's
            # start log too.
            if comp.start_note and comp.readiness == "endpoint":
                note_line = f"  [note] {comp.id}: {comp.start_note}"
                out.append(note_line)
                if res.log_path:
                    try:
                        with runtime_fs.open_log_append(self._paths, Path(res.log_path)) as fh:
                            fh.write((note_line.strip() + "\n").encode("utf-8"))
                            fh.flush()
                    except (OSError, PathContainmentError):
                        pass        # best-effort live line; the result detail above already has it
            # A launch that does not get ready is stopped again, and its post-start does not run.
            if comp.readiness == "gps-feed":
                # A feed without its source delivers no position to the app that reads it. It is judged by the marker it
                # writes from its source, not by its endpoint.
                ready_ok, ev = self._gps_feed_admission(comp, prep.inst)
                if not ready_ok:
                    cleanup = instances.stop_instance(self, life, stack.id, comp, inst, cfg_band)
                    record(comp, stack, Outcome.UNVERIFIED,
                           f"GPS feed never reached its source ({ev}); cleanup: "
                           + ("stopped" if cleanup.outcome == Outcome.STOPPED
                              else "stop NOT confirmed — it may still be running"))
                    continue
                summary = f"started; {ev}"
            elif comp.readiness == "endpoint":
                ready_ok, ev = self._ready_endpoints_present(comp, inst)
                if not ready_ok:
                    cleanup = instances.stop_instance(self, life, stack.id, comp, inst, cfg_band)
                    record(comp, stack, Outcome.UNVERIFIED,
                           f"ready endpoint(s) never came up ({'; '.join(ev)})"
                           + self._conflicting_service_hint(comp)
                           + "; cleanup: "
                           + ("stopped" if cleanup.outcome == Outcome.STOPPED
                              else "stop NOT confirmed — it may still be running"))
                    continue
                summary = f"started; ready endpoint(s) up ({'; '.join(ev)})"
            else:
                summary = f"started (log {res.log_path})"
            # False blocks VERIFIED: a required step failed, or a detached runner is neither owned nor proven stopped.
            required_ok, post_summary = self._run_post_start(life, stack, comp, comp_cfg, cfg_band,
                                                             announce=announcer, inst=prep.inst)
            if required_ok is False:
                cleanup = instances.stop_instance(self, life, stack.id, comp, inst, cfg_band)
                record(comp, stack, Outcome.UNVERIFIED,
                       f"required post-start failed: {post_summary}; cleanup: "
                       + ("stopped" if cleanup.outcome == Outcome.STOPPED
                          else "stop NOT confirmed — it may still be running"))
                continue
            if post_summary:
                summary += f"; {post_summary}"
            record(comp, stack, Outcome.VERIFIED, summary)
        self.clear_stale_interactive(keep=instances.key(self.stack_of(target) or target, prep.inst))   # its own marker
        if (not run.joined and commands.own_rid(prep.inst) and any(
                r.component == _ri.NODE_ID and r.outcome == Outcome.VERIFIED for r in results)):
            # After a start of the node: each intended member is attached, or named with the reason.
            for rid, why in _rm.reconcile(self, prep.inst.rid, time.monotonic() + _rm.RPC_DEADLINE_S):
                out.append(f"  [member] {rid}: " + (f"{_rm.failed_state(self, rid)} — {why}" if why else "connected to the node"))
        run.pre_marker = _pre_marker
        return run

    def _finalize_start(self, prep, run, failed, required_manual) -> ActionResult:
        """The start's result from its verdict: the summary, the position note and the warnings. A successful stack
        start clears the restart-required markers it satisfied."""
        target, band, radio, out, results = (prep.target, prep.band, prep.radio, run.out,
                                             run.results)
        ok = not failed and not required_manual
        if failed:
            summary = f"Run FAILED for '{target}': {', '.join(failed)} did not start/verify."
        elif required_manual:
            summary = (f"Run for '{target}': manual start required for "
                       f"{', '.join(required_manual)} — see the console's Home page.")
        else:
            summary = f"Run applied for '{target}'."
        if ok and prep.target_is_stack:
            # Clear only what this launch satisfied. A marker that changed during the post-start is about values the
            # launch did not apply, and a component of this stack that was left running still has the old ones. A
            # dependency left running (the daemon) does not count.
            _kept_old = any(r.outcome == Outcome.ALREADY_HEALTHY
                            and (self.stack_of(r.component) or r.stack) == target
                            for r in results)
            for k in [k for k, pre in ({} if _kept_old else run.pre_marker or {}).items() if self.restart_required(k) == pre]:
                _rr.clear_marker(self._paths, k)                             # its own, each unchanged since launch
        # What this start left running as it was gets the SPI warning of the already-healthy answer.
        _kept = {r.component for r in results if r.outcome == Outcome.ALREADY_HEALTHY or (r.component
                 == self.DAEMON_ID and r.outcome == Outcome.VERIFIED and not run.daemon_launched)}
        out = [*out, *run.life.spi_running_warnings([(s, c) for s, c in prep.order if c.id in _kept])]
        if prep.position_note:
            # `auto` got no fix. That does not gate the start, but the operator must see that the node has no position.
            out = [*out, f"  [gps] {prep.position_note}"]
        warned = {"optional_skipped": run.skipped} if run.skipped else {}   # for the start note
        if ok and (_spi := self._spi_shared_warning(target, band, radio, prep.inst)):
            out = [*out, f"  [warning] {_spi}"]   # only once the new side came up
            warned = {**warned, "spi_warning": _spi}   # the console's start banner shows it too
        if ok and (_ohw := _ohs.start_warnings(self, target, prep.inst)):
            out = [*out, *(f"  [warning] {w}" for w in _ohw)]
            warned = {**warned, "openhop_warnings": _ohw}   # the stack page's start note too
        return ActionResult(ok, summary, details=[*out, *(f"  [warning] {w}" for w in instances.support_warnings(self, target, prep.inst))], results=tuple(results), data=warned,
                            next_commands=[f"lhpc status {target}", f"lhpc logs {target}",
                                           f"lhpc stack stop {instances.named(self, target, prep.inst, prep.cfg_band)}"])

    def _roll_back_start(self, life, order, results, band: str, daemon_launched, joined: str = "", inst=None) -> list[str]:
        """The roll-back of a failed start: stop what this start launched, last started first, and return the detail
        lines.

        A component it launched (`rollback_ids`) gets the stop of its instance, and its `start` row in `results` takes
        the stop's outcome in place of the launch's. A daemon band it launched (`daemon_launched`) is stopped only
        when no other component of the run order holds an ownership record: not beneath a client that can still run.
        Each band adds a `stop` row. What ran before this start is left as it is."""
        by_id = {c.id: (s.id, c) for s, c in order}            # each component with its stack id
        lines: list[str] = []

        def note(cr):
            lines.append(f"  [rollback] [{cr.outcome.value}] {cr.component}: {cr.summary}")
        rolled = rollback_ids(results, keep={self.DAEMON_ID})
        for cid in rolled:
            i = next(i for i, r in enumerate(results)
                     if r.component == cid and r.action == "start")
            cr = instances.stop_instance(self, life, *by_id[cid], inst, band)  # a joined rns step is never rolled back: its order's last
            results[i] = dataclasses.replace(
                results[i], outcome=cr.outcome,
                summary=f"{results[i].summary}; rolled back: {cr.summary}")
            note(cr)
        if daemon_launched and self.DAEMON_ID in by_id:
            rid = joined or commands.own_rid(inst) or None    # a joined member or the start's radio: its records only
            residual = sorted(c.id for _, c in order
                              if c.id != self.DAEMON_ID and life.owned_records(c.id, rid=rid))
            why = residual_reason(residual, rolled, results)
            for b in sorted(daemon_launched):
                if residual:
                    cr = CompResult(component=self.DAEMON_ID, action="stop",
                                    outcome=Outcome.BLOCKED,
                                    summary=f"{b} MHz instance this start launched left running: "
                                            f"{why}")
                else:
                    cr = instances.stop_instance(self, life, *by_id[self.DAEMON_ID], inst, b)   # the start's radio only
                results.append(cr)
                note(cr)
        return lines

    def _run_post_start(self, life, stack, comp, comp_cfg, band,
                        announce=None, strict=False, require_all=False, inst=None) -> tuple[bool | None, str]:
        """Run the post-start steps: `(required_ok, summary)`. None: there are none, or optional ones were scheduled
        detached. True: the required steps passed, or one ended in its `on_exhausted = "warn"`, which the summary names.
        False: a required step failed, or a detached runner is neither owned nor proven stopped. `announce` (a
        `_log_announcer` callback) gets the path of the log.

        With `strict` (the `poststart` verb) a failed scheduling of optional steps is False too; a start does not fail
        on it."""
        if not comp.post_steps:
            return None, ""
        daemon = radio_start.daemon_values(self, stack.id, inst)
        if life.has_required_post_start(comp):
            # The retry window can run for minutes (MeshCom waits for a guest console). Its inputs are read under the
            # config guard before the run, so the guard is released meanwhile: a save in that time raises
            # restart-required.
            jr = life.run_required_post_start(stack, comp, comp_cfg, band=band, inst=inst, daemon=daemon,
                                              on_log_open=announce, require_all=require_all, while_running=self._config_unstable())
            if jr.ok:
                warn = [ln for ln in self._required_post_outcomes(comp.id, inst, life) if " NOT applied " in ln or " UNVERIFIED " in ln]
                return True, f"{'; '.join(warn)} (log {jr.log_path})" if warn else "required post-start completed"
            return False, f"required post-start failed (rc {jr.returncode})"
        # A failed scheduling of optional steps is named in the summary.
        sched = life.spawn_post_start(stack, comp, comp_cfg, band=band, inst=inst, daemon=daemon)
        if sched.ok:
            if announce is not None and sched.log_path:
                announce(f"post-{comp.id}", sched.log_path)
            return None, "optional post-start scheduled"
        if getattr(sched, "unverified", False):
            # A spawned runner that is neither owned nor proven stopped blocks VERIFIED.
            return False, f"post-start failed: {sched.detail}"
        return (False if strict else None), \
            f"optional post-start could NOT be scheduled: {sched.detail}"

    @invalidates_snapshot
    def poststart(self, target: str, apply: bool = False, band: str = "",
                  require_all: bool = False, inst=None) -> ActionResult:
        """Run a running stack's post-start steps again without a restart, for example the MeshCom callsign after its
        retry window ended. Required steps run here, optional ones are scheduled detached. A live post runner is
        cancelled first: the guest console must not see two senders.

        `require_all=True` makes the optional steps (the `--set-owner` of Meshtastic) required for this run."""
        if (_r := self._controller_refusal(target)) is not None:
            return _r
        inst = inst or instances.copy_of(self, self.stack_of(target) or target, band=band)[0]
        order = self._run_order(target, inst)
        if not order:
            return ActionResult(False, f"Unknown stack or component '{target}'.",
                                next_commands=["lhpc status"])
        if not any(comp.post_steps for _stack, comp in order):
            return ActionResult(False, f"'{target}' declares no post-start steps.",
                                next_commands=[f"lhpc status {target}"])
        if not apply:
            lines = [f"  re-run post-start: {comp.id} ({len(comp.post_steps)} step(s))"
                     for _stack, comp in order if comp.post_steps]
            return ActionResult(True, f"Would re-run post-start for '{target}'.", details=lines,
                                data={"changes": len(lines)})
        # A post-start step can apply an identity (MeshCom --setcall, Meshtastic --set-owner), so the identity is
        # checked before a runner is cancelled or a step runs, on the band `operation_band` gives a start too.
        _pid_band = self.operation_band(target, band)
        id_ok, id_fields, id_msg = self.enforce_identity(target, _pid_band, inst)
        if not id_ok:
            return ActionResult(False, f"Cannot re-run post-start for '{target}': {id_msg}",
                                data={"enforce_fields": id_fields},
                                next_commands=self._identity_config_hints(target,
                                                                          _pid_band, inst))
        from . import reslock
        try:
            with self._admission_guard("poststart", target), self._config_stable():
                return self._poststart_impl(target, order, band, require_all=require_all, inst=inst)
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Cannot re-run post-start for '{target}': {busy}",
                                next_commands=[f"lhpc status {target}"])
        except SourceTxnBlocked as blocked:
            return ActionResult(False, f"Cannot re-run post-start for '{target}': {blocked}",
                                next_commands=[f"lhpc status {target}"])
        except (OSError, PathContainmentError) as exc:
            return ActionResult(False, f"Cannot re-run post-start for '{target}': configuration "
                                f"guard unavailable ({exc})",
                                next_commands=[f"lhpc status {target}"])

    def _poststart_impl(self, target: str, order, band: str, require_all: bool = False, inst=None) -> ActionResult:
        life = self._lifecycle()
        snap = self.build_snapshot()
        st_index = snap.component_states()
        out: list[str] = []
        results: list[CompResult] = []

        def record(comp, stack, outcome, summary):
            results.append(CompResult(component=comp.id, stack=stack.id, action="poststart",
                                      outcome=outcome, summary=summary))
            out.append(f"  [{outcome.value}] {comp.id}: {summary}")

        # The identity again, per component on its running band and under the config guard: an identity that a
        # config change since the check in `poststart` made invalid refuses before a runner is cancelled or a step runs.
        _id_stash: dict = {}
        _id_problems: list = []
        _id_fields: list = []
        _id_band = band                     # the band the FAILING judgment used (for remedies)
        for stack, comp in order:
            if not comp.post_steps or st_index[comp.id].run_state != RunState.RUNNING:
                continue
            cfg_band = self.launch_band(stack.id) if self.stack_bands(stack.id) else (band or "")
            rows = [r for r in self.identity_resolution(comp.id, cfg_band, inst)
                    if r["comp"] == comp.id]
            _id_stash[comp.id] = rows
            if any(r["problem"] for r in rows) and not _id_problems:
                _id_band = cfg_band          # remedies target the judged band, not the raw arg
            _id_problems += [r["problem"] for r in rows if r["problem"]]
            _id_fields += [r["field"] for r in rows if r["problem"]]
        if _id_problems:
            return ActionResult(False, f"Cannot re-run post-start for '{target}': "
                                + "; ".join(dict.fromkeys(_id_problems)),
                                data={"enforce_fields": _id_fields},
                                next_commands=self._identity_config_hints(target, _id_band, inst))
        for stack, comp in order:
            if not comp.post_steps:
                out.append(f"  [skip] {comp.id}: no post-start steps")
                continue
            state = st_index[comp.id].run_state
            if state != RunState.RUNNING:
                record(comp, stack, Outcome.BLOCKED,
                       f"not running ({state.value}) — start it first "
                       f"(lhpc stack start {instances.named(self, stack.id, inst)})")
                continue
            cfg_band = self.launch_band(stack.id) if self.stack_bands(stack.id) else (band or "")
            notes, unverified = life._cancel_post_runners(comp, cfg_band or None, rid=commands.own_rid(inst) or None)
            out.extend(f"    {n}" for n in notes)
            if unverified:
                record(comp, stack, Outcome.UNVERIFIED,
                       "a live post-start runner could not be verified stopped — refusing to "
                       "run a second sender against the same console")
                continue
            comp_cfg = dict(self.stack_config(comp.id, cfg_band, inst))   # the instance's own values
            # The checked identity from above, not the raw `{callsign}` that `stack_config` fills in.
            for _r in _id_stash.get(comp.id, ()):
                if _r["effective"]:
                    comp_cfg[_r["name"]] = _r["effective"]
            required_ok, summary = self._run_post_start(
                life, stack, comp, comp_cfg, cfg_band,
                announce=self._log_announcer(comp.id, out), strict=True, require_all=require_all, inst=inst)
            if required_ok is False:
                record(comp, stack, Outcome.FAILED, summary)
            elif required_ok is None:
                # Scheduled is not applied, so STARTED and not VERIFIED: the runner's sidecar tells the outcome later.
                record(comp, stack, Outcome.STARTED,
                       "post-start re-scheduled — outcome will appear in "
                       f"`lhpc status {stack.id}`")
            else:
                record(comp, stack, Outcome.VERIFIED, summary)   # required steps ran synchronously
        ok = bool(results) and all(r.ok for r in results)
        if not results:
            return ActionResult(False, f"Cannot re-run post-start for '{target}': no component "
                                "with post-start steps was found.", details=out,
                                next_commands=[f"lhpc status {target}"])
        # A detached re-run is only scheduled at this point.
        summary = (f"Post-start re-scheduled for '{target}' — the outcome will appear in "
                   f"`lhpc status {target}`." if ok else
                   f"Post-start re-run for '{target}' did not fully apply.")
        return ActionResult(ok, summary, details=out, results=tuple(results),
                            next_commands=[f"lhpc status {target}", f"lhpc logs {target}"])

    def _log_announcer(self, comp_id: str, details: list, seen: set | None = None):
        """An `on_log_open(name, path)` callback: it adds a `[log] <comp> -> tail -f <path>` line to `details`, once per
        path, and passes it to `self._progress` (the interactive CLI's) at once, so that a long job can be followed."""
        seen = seen if seen is not None else set()

        def _cb(_name, path):
            if not path or path in seen:
                return
            seen.add(path)
            line = f"  [log] {comp_id} -> tail -f {path}"
            details.append(line)
            emit = getattr(self, "_progress", None)
            if emit is not None:
                try:
                    emit(line.strip())
                except Exception:
                    pass
        return _cb

    def _saved_launch_refusal(self, target: str, band: str, op: str, inst=None):
        """The refusal for saved values that the launch would reject, or None, taken before an owner or the stack itself
        is stopped. Each component's argv is expanded as by the launch (`commands.expand_argv`); the Reticulum node's
        Internet interface and RNode framing are checked by their own rules."""
        from . import commands
        order = self._run_order(target, inst)
        if not order:
            return None
        hint = self._launch_band_hint(target, band)
        cfg_band = self._config_band(target, hint)
        run_over, _file_over = self._materialize_inherited_identity(target, hint, inst)
        operator, runtime = self.config().operator, str(self._paths.runtime_root)
        is_stack = self.stack(target) is not None
        for _stack, comp in order:
            # `_ensure_daemon` builds the daemon's argv per band and not from these values, so a stale one must not
            # refuse.
            if not comp.run_argv or comp.id == self.DAEMON_ID:
                continue
            cfg = dict(self.stack_config(comp.id, cfg_band, inst))           # an instance's own
            if is_stack or comp.id == target:
                cfg.update(self._overrides_for_comp(target, "run", run_over, comp.id))
            # The source path only fills `{source}`: the values are judged here, not the paths.
            try:
                src = (str(self._paths.resolve_source(comp.source.path)) if comp.source
                       else runtime)
                commands.expand_argv(comp.run_argv, comp, cfg, operator, runtime, src, cfg_band)
            except validators.ValidationError as exc:
                sid = self.stack_of(comp.id) or comp.id
                return ActionResult(False, f"Cannot {op} '{target}': invalid saved configuration "
                                           f"for {comp.id} — {exc}",
                                    next_commands=[f"lhpc config {sid}"])
            except (commands.CommandError, OSError, PathContainmentError):
                continue                     # not a stored value; the launch reports it typed
        # Rules across the values of a config file, which the expansion does not see. The generation checks them too,
        # but in a restart that is after the stop.
        why, reason = self._reticulum_internet_verdict(order, cfg_band, inst, op, target)
        if why:
            return ActionResult(False, f"Cannot {op} '{target}': {why}",
                                next_commands=[f"lhpc config {_ri.STACK_ID}"],
                                data={"reason": reason})
        # A driver without the framing module ignores the switch and transmits bare, so the built driver is asked: the
        # checkout can differ from it.
        if (any(c.id == _ri.NODE_ID for _stack, c in order)
                and _ri.enabled(self._resolved_param_value(_ri.STACK_ID, "file", _ri.NODE_ID,
                                                       _ri.RNODE_FRAMING, cfg_band, inst) or "")
                and not self._rns_driver_has_framing()):
            return ActionResult(
                False, f"Cannot {op} '{target}': RNode framing is on, but the built LoRa driver "
                       "predates it and would transmit bare — rebuild Reticulum at its pin",
                next_commands=[f"lhpc update {_ri.STACK_ID} --source pinned --yes", f"lhpc build {_ri.STACK_ID} --yes"],
                data={"reason": _ri.REASON_FRAMING_DRIVER_OLD})
        return None

    def _rns_driver_has_framing(self) -> bool:
        """Whether the LoRa driver built into the RNS node's venv has the RNode framing module."""
        stack = self.stack(_ri.STACK_ID)
        node = stack.component(_ri.NODE_ID) if stack else None
        if node is None or node.source is None:
            return False
        venv = self._paths.resolve_source(node.source.path) / ".venv" / "lib"
        return any(venv.glob("python3*/site-packages/loraham_rns/framing.py"))

    def _reticulum_internet_verdict(self, order, band: str, inst=None, op="start", target=_ri.STACK_ID) -> tuple[str, str]:
        """`(sentence, reason token)` of the checks of the airtime limits and the Internet interface, both "" when nothing refuses
        or the RNS node is not in the order. The token is `reticulum_interfaces.reason()`'s, or "secrets-unreadable".

        The values must resolve as in the config generation, else a restart stops the node and is refused then: a passphrase
        that is not a string counts as absent. A secrets file that the loader refuses is refused here, with the Internet
        interface off only when the node starts: it reads the LoRa interface's passphrase then."""
        if not any(c.id == _ri.NODE_ID for _stack, c in order):
            return "", ""
        vals = {n: (self._resolved_param_value(_ri.STACK_ID, "file", _ri.NODE_ID, n, band, inst) or "")
                for n in (*_ri.AIRTIME, _ri.ENABLED, _ri.HOST, _ri.PORT, _ri.NETNAME)}
        if why := _ri.airtime_problem(vals, self._panel_owned(_ri.STACK_ID, inst)):
            return why, _ri.REASON_AIRTIME
        try:
            secrets = _config.load_secrets(self._paths)
        except _config.ConfigError as exc:
            needed = _ri.enabled(vals[_ri.ENABLED]) or _rm.node_starts(self, op, target, band, inst)
            return (str(exc), "secrets-unreadable") if needed else ("", "")
        if not _ri.enabled(vals[_ri.ENABLED]):
            return "", ""
        key = (secrets.get(_ri.STACK_ID) or {}).get(_ri.NETKEY)
        vals[_ri.NETKEY] = key if isinstance(key, str) else ""
        return _ri.problem(vals), _ri.reason(vals)

    def _identity_refusal(self, target: str, band: str, op: str, inst=None):
        """The refusal for an unusable saved identity, or None. A missing radio is named first: without one the stack's
        own value cannot be saved."""
        id_ok, id_fields, id_msg = self.enforce_identity(target, band, inst)
        if id_ok:
            return None
        return self._radio_refusal(target, op, inst) or ActionResult(
            False, f"Cannot {op} '{target}': {id_msg}", data={"enforce_fields": id_fields},
            next_commands=self._identity_config_hints(target, band, inst))

    def _order_radio(self, target: str, op_band: str, inst=None):
        """`(run order, the daemon's requested radio)` for an operation on `op_band` — the radio
        decides which bands the lock bundle covers and what the healthy shortcut judges."""
        order = self._run_order(target, inst)
        radio = ""
        if order:
            _r, _ = self._daemon_needs(order, op_band)
            radio = _r or ""
        return order, radio

    def _position_refusal(self, target: str, op: str, inst):
        """`(refusal or None, position, note)` of the MeshCore position decision."""
        position, note = self.meshcore_position(target, inst)
        if position is None:
            return (ActionResult(False, f"Cannot {op} '{target}': {note}",
                                 next_commands=[f"lhpc status {target}"]), None, note)
        return None, position, note

    def _start_outer_refusal(self, target: str, order, band: str, radio: str,
                             position: dict | None, note: str, inst=None):
        """`(refusal or None, position, note)`: the instance's radio (a Remove or a band change since the start began),
        then the identity, then the MeshCore position. No position is asked for an order that is healthy already. An
        empty `order` is reported by `_start_impl`."""
        if why := instances.radio_changed(self, target, inst, band):
            return ActionResult(False, f"Refusing to start: {why}"), position, note
        if order and (_r := self._identity_refusal(target, band, "start", inst)) is not None:
            return _r, position, note
        if position is None and order and not self._order_already_healthy(order, radio):
            return self._position_refusal(target, "start", inst)
        return None, position, note

    def _start_preflight_refusal(self, target: str, order, band: str, radio: str, op: str, *,
                                 check_blockers: bool, render: bool,
                                 exclude_holders=frozenset(), inst=None):
        """The preflight refusal of a start or a restart, or None. First the firewall gate (`render=False` for a plan:
        no apply script is written), then an ambiguous flat value (a run or file parameter that several components
        declare, without a component's own value), then with `check_blockers` the running holders of a needed resource,
        except `exclude_holders` (the stacks a restart's own stop takes down)."""
        _fw_ok, _fw_msg, _fw_cmds = self.firewall_gate_stack_start(target, band=band,
                                                                   render=render, op=op, inst=inst)
        if not _fw_ok:
            return ActionResult(False, f"Cannot {op} '{target}': {_fw_msg}",
                                next_commands=_fw_cmds, data={"firewall_gate": "pending"})
        _amb = self._config_ambiguity(target, order, band, inst)
        if _amb is not None:
            return ActionResult(False, f"Cannot {op} '{target}': {_amb}",
                                next_commands=[f"lhpc config {instances.key(target, inst)}"])
        if not check_blockers:
            return None
        blockers = [bl for bl in self.run_blockers(target, band, radio, inst)
                    if bl["holder_stack"] not in exclude_holders]
        if not blockers:
            return None
        owners = [lbl for lbl, _ in self.owner_stops(blockers)]
        details = [f"  {bl['resource']} held by running stack '{bl['holder_stack']}'"
                   for bl in blockers]
        return ActionResult(
            False,
            f"Cannot run '{target}': {', '.join(owners)} must be stopped first.",
            details=details,
            next_commands=self.owner_stop_commands(blockers))

    def _safe_unlink(self, path) -> bool:
        """Delete a runtime-owned marker, contained and without following a link; False when it was not removed. A file
        error does not raise: the cleanup runs after lifecycle work and must not fail it."""
        try:
            self._paths.safe_unlink(path)
            return True
        except (OSError, PathContainmentError):
            return False

    def _safe_marker_write(self, path, text: str) -> bool:
        """Write a small runtime-owned marker through the safe runtime FS; False when it was not written, for a caller
        whose result depends on it."""
        from . import runtime_fs
        from .paths import PathContainmentError as _PCE
        try:
            runtime_fs.write_marker(self._paths, path, text)
            return True
        except (OSError, _PCE):
            return False

    def _interactive_marker(self, stack_id: str, inst=None):
        return interactive_markers.marker(self, stack_id, inst)

    def _interactive_markers(self, stack_id: str) -> list:
        return interactive_markers.markers(self, stack_id)

    def mark_shown(self, stack_id: str, inst=None, band: str = "") -> bool:
        """Mark an interactive app as shown, so the dashboard gives its terminal command; False when the marker was not
        written. The band is stored only for an instance without a radio id."""
        return self._safe_marker_write(self._interactive_marker(stack_id, inst), "" if commands.own_rid(inst) else band)

    def interactive_shown(self, stack_id: str, inst=None) -> dict:
        """{rid: band} of the stack's shown instances, {} when none is (interactive_markers.shown)."""
        return interactive_markers.shown(self, stack_id, inst)

    @invalidates_snapshot
    def dismiss_interactive(self, stack_id: str, inst=None) -> None:
        """Remove an instance's own marker; without an instance, every marker of the stack."""
        for f in ([self._interactive_marker(stack_id, inst)] if commands.own_rid(inst)
                  else self._interactive_markers(stack_id)):
            self._safe_unlink(f)

    def clear_stale_interactive(self, keep: str = "") -> list[str]:
        """Drop the markers of apps that aren't actually running (interactive_markers.clear_stale)."""
        return interactive_markers.clear_stale(self, keep)

    def launch_band(self, stack_id: str, default: str = "") -> str:
        """The one band that the stack's running instances were launched on, else `default`."""
        told = self._launch_bands_of(stack_id)
        return next(iter(told)) if len(told) == 1 else default

    def _launch_bands_of(self, stack_id: str) -> set:
        """Every band the stack's running instances were launched on (instances.launch_bands), memoised per request."""
        return self._request_memo(("launch-bands", stack_id), lambda: instances.launch_bands(self, stack_id))

    def _live_bands(self, stack_id: str, declared: str) -> set:
        """The bands that a running component can be on: the stack's effective band, else with several bands to choose
        from all of them, else the declared one. An unknown band is not taken as the declared one: a second exclusive
        owner could then start on the radio that the component really uses."""
        eb = self._effective_band(stack_id, "")
        if eb in known_bands.ALL:
            return {eb}
        allowed = self.stack_bands(stack_id)
        if len(allowed) > 1:                  # unknown: any of them
            return set(allowed)
        return {declared} if declared else set()

    def _dep_band_block(self, target: str, order, band: str, inst=None):
        """The refusal when another stack of the run order runs on a band other than `band`, else None. As a member of
        the run order it is no conflict holder, and the start would leave it as it is, so the mismatch shows only here.
        None for an instance of a radio: its chain members are that radio's own.

        `band` is the band the start will use, "" when there is none to judge. A restart asks this before its stop. The
        snapshot is a full system scan, so it is built once and only for a band that differs."""
        if not band or commands.own_rid(inst):
            return None
        _sid = self.stack_of(target) or target
        snap = None
        for _dep in dict.fromkeys(self.stack_of(c.id) for _, c in order):
            if not _dep or _dep == _sid:
                continue
            _dlive = self.launch_band(_dep, "")
            if not (_dlive and _dlive != band and self.stack_bands(_dep)):
                continue
            if snap is None:
                snap = self.build_snapshot(fresh=True)
            if not self._band_owner_is_up(_dep, snap):
                continue
            return ActionResult(
                False,
                f"Cannot start '{target}' on {band} MHz: it needs '{_dep}', which is "
                f"already running on {_dlive} MHz.",
                details=["  [blocked] the radio serves ONE band at a time, and this "
                         f"start would need '{_dep}' on {band} MHz",
                         f"  Stop '{_dep}' first, or start '{target}' on {_dlive} MHz "
                         "instead."],
                # Stop the holder, then start.
                next_commands=[*(f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, _dep)),
                               f"lhpc stack start {instances.named(self, target, inst)} --yes"])
        return None

    def _band_owner_is_up(self, stack_id: str, snap=None) -> bool:
        """Whether a band-carrying component of this stack is running right now.
        `snap` reuses a caller-built snapshot; None probes fresh (a full system scan)."""
        for ss in (snap or self.build_snapshot(fresh=True)).stacks:
            if ss.stack.id != stack_id:
                continue
            for c in ss.stack.components:
                st = ss.components.get(c.id)
                if (c.band or c.bands) and st is not None and st.run_state in UP_STATES:
                    return True
        return False

    @staticmethod
    def needs_display(comp) -> bool:
        """Whether the component is a GUI app: it declares a requirement with `gui = true`."""
        return any(getattr(r, "gui", False) for r in (comp.requires or ()))

    @staticmethod
    def display_available() -> bool:
        """Whether a graphical session runs here, by its Wayland or X11 socket. `DISPLAY` is no evidence: the controller
        runs as a systemd user service, whose environment need not have it."""
        import glob

        uid = os.getuid()
        if glob.glob(f"/run/user/{uid}/wayland-[0-9]*"):
            return True
        return bool(glob.glob("/tmp/.X11-unix/X[0-9]*"))

    @staticmethod
    def _unmet_dependencies(comp, order, results) -> list:
        """The dependencies of `comp`, indirect ones too, that have a result in this run and did not succeed."""
        by_id = {c.id: c for _, c in order}
        want, seen = list(comp.depends_on or ()), set()
        while want:                                  # transitive closure
            dep = want.pop()
            if dep in seen:
                continue
            seen.add(dep)
            want.extend(by_id[dep].depends_on or () if dep in by_id else ())
        good = {Outcome.VERIFIED, Outcome.STARTED, Outcome.ALREADY_HEALTHY}
        outcome = {r.component: r.outcome for r in results}
        return sorted(d for d in seen
                      if d in outcome and outcome[d] not in good)

    def _runs_on_band(self, stack_id: str, band: str) -> bool:
        """Whether a running multi-band stack is on `band`: one of its launch bands, else the band its interactive app
        was launched on, else its primary one."""
        told = self._launch_bands_of(stack_id)
        return band in told if told else self._effective_band(stack_id, self._config_band(stack_id, "")) == band

    def lora_clients_on(self, rid: str) -> list:
        """Daemon-client (LoRa) stacks with an instance running on radio `rid` (running_keys) — the ones a live switch
        to MODE=FSK would break."""
        from . import daemon_params
        return [sid for sid in daemon_params.CLIENT_STACKS if f"{sid}@{rid}" in instances.running_keys(self, sid)]

    def stack_bands(self, target: str) -> tuple:
        """The bands the operator can choose for the stack of `target`, as far as the hardware list has a radio on them;
        empty for a stack with one fixed band."""
        s = self._owner_stack(target)
        active = self.radio_bands()
        for c in (s.components if s else ()):
            if c.bands:
                return tuple(b for b in c.bands if b in active)
        return ()

    def _config_band(self, target: str, band: str, inst=None) -> str:
        """The band key of the per-band config, "" for a stack without bands to choose: the instance's radio's band,
        else `band`, else the declared primary one (868 for meshtastic)."""
        allowed = self.stack_bands(target)
        if not allowed:
            return ""
        band = inst.band if getattr(inst, "band", "") in allowed else band
        if band in allowed:
            return band
        s = self._owner_stack(target)
        for c in (s.components if s else ()):
            if c.bands and c.band in allowed:
                return c.band
        return allowed[0]

    def _source_present(self, comp) -> bool:
        """Whether the component's managed source is present: a real directory, not a link
        (`source_fs.source_present`)."""
        from . import source_fs
        return source_fs.source_present(self._paths, self._lifecycle().source_dir(comp))

    def is_installed(self, target: str) -> bool:
        """Whether the stack's main component is installed: its source is present or a binary covers it. True for one
        without a source."""
        from . import source_fs
        s = self.stack(target)
        main = s.main_component if s else None
        if not main or not main.source:
            return True
        if self.binary_covers(main.id):
            return True
        return source_fs.source_present(self._paths, self._paths.resolve_source(main.source.path))

    def manual_start_command(self, comp, inst=None) -> str:
        """The shell-quoted command with which the operator starts an interactive component in a terminal."""
        import shlex

        from . import commands
        if not comp.run_argv:
            return "(no run command)"
        if refused := _meshcore_mode.no_client_command(self, comp.id, inst):
            return f"(no run command: {refused})"
        op = self.config().operator
        runtime = str(self._paths.runtime_root)
        src = str(self._paths.resolve_source(comp.source.path)) if comp.source else runtime
        # The saved values and the inherited identity that a start would use.
        sid = self.stack_of(comp.id) or comp.id
        hint = radio_start.rf_band(self, inst.rid) if inst is not None and inst.rid else self._launch_band_hint(sid, "")
        band = self._config_band(sid, hint)
        params = dict(self.stack_config(comp.id, band, inst))          # a listed instance's own values and radio
        run_over, _file_over = self._materialize_inherited_identity(sid, hint, inst)
        params.update(self._overrides_for_comp(sid, "run", run_over, comp.id))
        inst, _why = radio_start.client_instance(self, comp, band or hint or comp.band, inst)   # the radio's sockets
        cmd = commands.display_command(_meshcore_mode.with_companion_lock(self, comp, inst), op, runtime, src, band, params, inst=inst, daemon=radio_start.daemon_values(self, sid, inst)) if inst else ""
        if not cmd:
            return f"(no run command: {_why})" if _why else "(no run command)"
        cwd = (commands._paths_subst(comp.run_cwd, runtime, src, "", inst=inst) if comp.run_cwd else src)   # its dir
        # LHPC's own command runs from any folder. A full-screen TUI (NomadNet) that Ctrl+C ends leaves the terminal in raw
        # mode (the shell echoes nothing): `stty sane` restores it; its error is hidden, for a run without a terminal.
        return cmd if comp.run_argv[0] == "lhpc" else f"cd {shlex.quote(cwd)} && {cmd}; stty sane 2>/dev/null"

    # An outcome value read off disk is interpolated into CLI/web lines — bound its shape.
    _OUTCOME_RE = _re.compile(r"[a-z][a-z-]{0,23}")

    @staticmethod
    def _safe_label(value, fallback: str = "step", limit: int = 32) -> str:
        """A sidecar label is data from a file, not a trusted string: keep it printable, single
        line and short before it reaches a status line."""
        s = "".join(c for c in str(value or "") if c.isprintable())[:limit].strip()
        return s or fallback

    def _render_post_steps(self, steps, log_hint: str, stack_hint: str, inst=None) -> list[str]:
        """The status lines for post-start step records, for the detached and the required runs alike. A record's
        `detail`, an excerpt of a child's stderr, is not shown: the post-start log has the full text."""
        lines: list[str] = []
        for st in steps:
            if not isinstance(st, dict):
                continue
            label = self._safe_label(st.get("label") or st.get("kind"))
            n = st.get("attempts", "?")
            el = st.get("elapsed_s", "?")
            oc = st.get("outcome")
            rc = st.get("rc")
            if oc == "acked":
                lines.append(f"post-start: {label} confirmed on attempt {n} after {el}s")
            elif oc == "probe-matched":
                lines.append(f"post-start: {label} already set "
                             f"(probe matched on attempt {n} after {el}s)")
            elif oc == "sent-unacked":
                lines.append(f"post-start: {label} sent (no acknowledgement) "
                             f"after {n} attempts/{el}s")
            elif oc == "exhausted":
                lines.append(f"post-start: {label} NOT applied — console never became "
                             f"ready within {el}s ({n} attempts); the node keeps its own value (unknown); re-apply with: "
                             f"lhpc stack poststart {instances.named(self, stack_hint, inst)}")
            elif oc == "unverified":
                held = f"the node may use {self._safe_label(st['reported'], '?')}" if "reported" in st else "its own value unknown"
                refused = f"; it refused: '{self._safe_label(st['refusal'], '?', 64)}'" if "refusal" in st else ""
                lines.append(f"post-start: {label} UNVERIFIED ({held}): the node never reported the expected value within {el}s ({n} attempts){refused}; re-apply with: lhpc stack poststart {instances.named(self, stack_hint, inst)}")
            elif oc == "ok":
                lines.append(f"post-start: {label} applied after {el}s")
            elif oc == "failed":
                lines.append(f"post-start: {label} FAILED "
                             f"(exit {rc if isinstance(rc, int) else '?'}) after {el}s — see "
                             f"{log_hint}; re-apply with: lhpc stack poststart {instances.named(self, stack_hint, inst)}")
            elif oc == "timeout":
                lines.append(f"post-start: {label} timed out after {el}s (see {log_hint})")
            elif oc == "ready":
                lines.append(f"post-start: {label} endpoint ready after {el}s")
            elif oc == "main-gone":
                lines.append(f"post-start: {label} aborted — the main process "
                             "stopped or restarted meanwhile")
            elif isinstance(oc, str) and self._OUTCOME_RE.fullmatch(oc):
                # An unknown outcome is shown, not dropped.
                lines.append(f"post-start: {label} outcome '{oc}' (see {log_hint})")
        return lines

    def _required_post_outcomes(self, comp_id: str, inst=None, life=None) -> list[str]:
        """Status lines of the required post-start run of running instance `inst` (None: any verified main), for example
        the Meshtastic region. That run writes a sidecar and no ownership record, so the file is found by the binding of
        the current verified launch. No lines unless the sidecar names this component and band and that launch, or when
        it cannot be read."""
        life = life or self._lifecycle()
        stack_id = self.stack_of(comp_id) or comp_id
        # A multi-band stack's launch band: the instance's, else the one it runs on; a single-band/bandless stack: "".
        band = (getattr(inst, "band", "") or self.launch_band(stack_id)) if self.stack_bands(stack_id) else ""
        binding = life._binding_for(comp_id, band, inst)
        if binding is None:
            return []
        try:
            path = life.paths.under("state", "post", life.required_result_leaf(binding))
            data = json.loads(runtime_fs.read_text(life.paths, Path(path)))
        except (OSError, ValueError, PathContainmentError):
            return []
        meta = data.get("meta") if isinstance(data, dict) else None
        if not isinstance(meta, dict) or meta.get("role") != "required":
            return []
        # The file name comes from the launch alone, so the component and the band are checked here.
        if meta.get("comp") != comp_id or (meta.get("band") or "") != (band or ""):
            return []
        rec_binding = data.get("binding")
        if not isinstance(rec_binding, dict) or any(
                rec_binding.get(k) != binding.get(k)
                for k in ("main_launch_id", "main_pid", "main_starttime")):
            return []
        steps = data.get("steps")
        if not isinstance(steps, list):
            return []
        return self._render_post_steps(steps, "the post-start log", stack_id, inst)

    def _post_start_outcomes(self, comp_id: str) -> list[str]:
        """Status lines of a component's post-start work, for example the MeshCom callsign or the Meshtastic region: the
        sidecars of the detached runners, then those of the required runs. An unreadable one gives 'outcome unknown' or
        no line."""
        life = self._lifecycle()
        lines: list[str] = []
        insts = instances.running_insts(self, self.stack_of(comp_id) or comp_id)      # None = unknown
        for rec in life.owned_records(comp_id, role="post"):
            band, main = rec.get("band", ""), (rec.get("main_pid"), rec.get("main_starttime"))
            # A result of a replaced main is a previous run and is left out. A post record names its main, not its
            # radio: its instance is the one running instance bound to it. With an unknown running set the verified main
            # decides.
            hits = ([(None, life._binding_for(comp_id, band))] if insts is None else
                    [(i, b) for i in insts if (b := life._binding_for(comp_id, band, i))])
            hits = [(i, b) for i, b in hits if b is None or (b["main_pid"], b["main_starttime"]) == main]
            if len(hits) != 1:
                continue
            rinst = hits[0][0]
            log_hint = rec.get("log_path") or "the post-start log"
            if not life._original_ceased(rec):
                lines.append(f"post-start: applying — retry window active (log {log_hint})")
                continue
            rp = rec.get("result_path")
            data = None
            if rp:
                try:
                    data = json.loads(runtime_fs.read_text(life.paths, Path(rp)))
                except (OSError, ValueError, PathContainmentError):
                    data = None
            steps = (data or {}).get("steps")
            if not isinstance(steps, list):
                lines.append(f"post-start: outcome unknown (see {log_hint})")
                continue
            lines.extend(self._render_post_steps(steps, log_hint,
                                                 rec.get("stack", comp_id), rinst))
        for inst in insts if insts is not None else [None]:
            lines.extend(self._required_post_outcomes(comp_id, inst))
        return lines + radio_start.ceiling_outcomes(self, comp_id)

    def start_notes(self, result: ActionResult) -> list[str]:
        """The notes for the dashboard after a start: the `start_note` of each component that started or ran already
        (how to connect a GUI to its node), the shared-SPI and openHop warnings, and the optional components left
        out."""
        started = {r.component for r in result.results
                   if getattr(r, "outcome", None) is not None
                   and r.outcome.value in ("verified", "started", "already_healthy")}
        out = []
        for s in self.stacks():
            for c in s.components:
                if c.id in started and c.start_note:
                    out.append(c.start_note)
        if (result.data or {}).get("spi_warning"):
            out.append(result.data["spi_warning"])
        out += list((result.data or {}).get("openhop_warnings") or ())
        out += list((result.data or {}).get("optional_skipped") or ())
        return out

    @invalidates_snapshot
    def run_action(self, op: str, target: str, apply: bool = False, source: str | None = None,
                   stop_owners: bool = False, cascade: bool = False,
                   band: str = "", purge: bool = False, inst=None, expect_heads: dict | None = None,
                   expect_pins: str | None = None) -> ActionResult:
        """Dispatch a named action (plan when apply=False); no source: an update keeps the lane (""), an install `pinned`."""
        source = ("" if op == "update" else "pinned") if source is None else source
        # An invalid source selector fails: it is not replaced by a lane.
        if op in ("install", "update") and source not in self.CHANNEL_CHOICES and (op, source) != ("update", ""):
            return ActionResult(False, f"Invalid source '{source}' (choose "
                                f"{', '.join(self.SOURCE_CHOICES)}).",
                                next_commands=[f"lhpc {op} {target} --source pinned"])
        ops = {
            "install": lambda: self.install(target, apply=apply, source=source),
            "update": lambda: self.update(target, apply=apply, source=source, expect_heads=expect_heads,
                                          expect_pins=expect_pins, build=False),     # the console builds it detached
            "uninstall": lambda: self.uninstall(target, apply=apply),
            "start": lambda: self.start(target, apply=apply, stop_owners=stop_owners, band=band, inst=inst),
            "stop": lambda: self.stop(target, apply=apply, cascade=cascade, band=band, inst=inst),
            "restart": lambda: self.restart(target, apply=apply, stop_owners=stop_owners,
                                            band=band, cascade=cascade, inst=inst),
            "poststart": lambda: self.poststart(target, apply=apply, band=band, inst=inst),
            "build": lambda: self.build(target, apply=apply),
            "test": lambda: self.test(target, apply=apply),
            "test-tx": lambda: self.test(target, tx=True, apply=apply),
            "clean": lambda: self.clean(target, apply=apply, purge=purge),
        }
        fn = ops.get(op)
        if fn is None:
            return ActionResult(False, f"Unknown action '{op}'.",
                                next_commands=["lhpc help"])
        return fn()

    def stack_of(self, target: str) -> str | None:
        """The stack id that owns `target` (a stack id or a component id)."""
        for s in self.stacks():
            if s.id == target or s.component(target) is not None:
                return s.id
        return None
