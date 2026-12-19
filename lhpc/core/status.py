"""Component status from probe evidence: systemd units, processes, endpoints and source state. Read-only.
A component reads running only with process or systemd evidence."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import commands, gps, procident, source_cache
from .model import (
    UP_STATES,
    Component,
    ComponentKind,
    ComponentStatus,
    DependencyObservation,
    EndpointObservation,
    ProfileState,
    RunState,
    SourceState,
    Stack,
    TxState,
)
from .paths import Paths
from .probes import System
from .probes.endpoints import tcp_endpoint_match
from .probes.process import probe_process
from .probes.source import SourceProbe, probe_source

_NA_SOURCE = SourceProbe(state=SourceState.NOT_APPLICABLE)
SOURCE_WORKERS = 4      # checkouts probed at a time when a snapshot misses the source cache
from . import meshcore_mode as _meshcore_mode
from . import radio_start as _radio_start
from . import resources as resources_mod
from .probes.systemd import UnitState, probe_unit
from .probes.unixsock import probe_daemon_status, probe_socket


@dataclass
class StackStatus:
    stack: Stack
    components: dict[str, ComponentStatus] = field(default_factory=dict)


@dataclass
class Snapshot:
    stacks: list[StackStatus] = field(default_factory=list)
    conflicts: list = field(default_factory=list)   # list[ResourceConflict]
    runtime_root_exists: bool = False

    def stack(self, stack_id: str) -> StackStatus | None:
        for s in self.stacks:
            if s.stack.id == stack_id:
                return s
        return None

    def component_states(self) -> dict:
        """{component id: its status} over the components of every stack (a component without a status: KeyError)."""
        return {c.id: ss.components[c.id] for ss in self.stacks for c in ss.stack.components}




class StatusProber:
    """Bounded, read-only status assessment for components and snapshots."""

    def __init__(self, system: System, paths: Paths,
                 binary_cover: dict | None = None,
                 instance_endpoints: dict | None = None, sources: bool = True,
                 cache=None, owned_running: dict | None = None, gps_source: str = "") -> None:
        self._system = system
        self._sources = sources                  # False: no git per source (`build_snapshot`)
        self._cache = cache                      # a `source_cache.SourceCache` for the git part, or None
        self._paths = paths
        # {component id: endpoints} of the running instances, or a callable that gives it from the process table of the
        # snapshot. A component that is not listed has its template's endpoints in the default mode.
        self._endpoints_of = instance_endpoints if callable(instance_endpoints) else None
        self._instance_endpoints = {} if self._endpoints_of else (instance_endpoints or {})
        # {component_id: BinaryReceipt} of the components that a binary install covers; the service reads the receipts.
        self._binary_cover = binary_cover or {}
        # {component_id: [pid, ...]} of the processes that a verified ownership record names. Such a process runs even
        # when its argv does not match the spec, e.g. one started by an older LHPC.
        self._owned_running = owned_running or {}
        # The configured `[gps] source`: under `auto` a feed that never heard from a receiver is healthy without a
        # position (gps.auto_no_receiver).
        self._gps_source = gps_source
        # The TCP listeners and the process table, read once per `assess_stacks`; None outside it.
        self._listeners = None
        self._cmdlines = None
        # One git probe per (checkout, pin): components can share a checkout, e.g. loraham-kiss-tnc and
        # loraham-kiss-serial. A prober lives for one snapshot, so nothing is invalidated.
        self._source_probes: dict = {}

    def _resolve_addr(self, address: str, *, lenient: bool = False) -> str:
        """A relative unix or path endpoint address under the runtime root; an absolute one unchanged.

        `lenient` (`path` endpoints) does not follow the leaf: it can be a symlink to a device node outside the root,
        e.g. a socat PTY link, which strict containment would refuse and so show a running bridge as absent."""
        import os
        from pathlib import Path as _P
        if address and not _P(address).is_absolute():
            try:
                rel = os.path.join(*_P(address).parts)
                return str(self._paths._lexical_under(rel) if lenient
                           else self._paths.under(*_P(address).parts))
            except Exception:
                # A containment refusal reads as absent: an address that does not exist, not the relative one, which a
                # file in the working directory could satisfy.
                return str(self._paths.runtime_root / "state" / ".unresolved-endpoint")
        return address

    # -- whole-snapshot ----------------------------------------------------

    def assess_stacks(self, stacks: tuple[Stack, ...]) -> Snapshot:
        snap = Snapshot(runtime_root_exists=self._paths.runtime_root_exists)
        index: dict[str, ComponentStatus] = {}
        all_components: list[Component] = []
        try:
            self._listeners = self._system.procfs.tcp_listeners()   # once for every TCP endpoint
        except Exception:
            self._listeners = None
        try:
            self._cmdlines = self._system.procfs.cmdlines()         # once for every process match
        except Exception:
            self._cmdlines = None
        if self._endpoints_of is not None:
            self._instance_endpoints = self._endpoints_of(self._cmdlines) if self._cmdlines is not None else {}
        try:
            self._prefetch_sources([c for s in stacks for c in s.components])
            for stack in stacks:
                ss = StackStatus(stack=stack)
                for comp in stack.components:
                    status = self.assess_component(comp)
                    ss.components[comp.id] = status
                    index[comp.id] = status
                    all_components.append(comp)
                snap.stacks.append(ss)
        finally:
            self._listeners = self._cmdlines = None

        # Attach runtime dependency observations now that all are computed.
        for stack in stacks:
            for comp in stack.components:
                st = index[comp.id]
                for dep_id in comp.depends_on:
                    dep_status = index.get(dep_id)
                    dep_comp = _find(stacks, dep_id)
                    st.dependencies.append(
                        DependencyObservation(
                            component_id=dep_id,
                            run_state=dep_status.run_state if dep_status else RunState.UNKNOWN,
                            band=dep_comp.band if dep_comp else "",
                        )
                    )

        running = {cid for cid, s in index.items()
                   if s.run_state in UP_STATES}
        snap.conflicts = resources_mod.interpret_conflicts(
            all_components, running, lambda b: _radio_start.radio_name(self._paths, b))
        return snap

    # -- single component --------------------------------------------------

    def assess_component(self, comp: Component) -> ComponentStatus:
        status = ComponentStatus(component_id=comp.id)
        src = self._assess_source(comp)
        status.source_state = src.state
        status.source_version = src.version
        status.source_head = src.head
        status.profile_state = _profile_from_source(src.state)

        # No run state: libraries, firmware and oneshots, but not an interactive oneshot (meshtastic-cli, meshcore-cli),
        # which the operator starts by hand and which is assessed by its process.
        if comp.kind in (ComponentKind.LIBRARY, ComponentKind.FIRMWARE) or (
                comp.kind == ComponentKind.ONESHOT and not comp.interactive):
            status.run_state = RunState.NOT_APPLICABLE
            status.tx_state = TxState.DISABLED
            return status

        # SERVICE (and interactive oneshots)
        unit_states = [probe_unit(self._system, u.name, u.scope) for u in comp.units]
        for up in unit_states:
            status.evidence[f"unit:{up.unit}"] = up.state.value

        proc_matched = False
        if comp.process is not None:
            pm = probe_process(self._system, comp.process, self._cmdlines)
            proc_matched = pm.matched
            status.pids = pm.pids
            status.evidence.update({f"process.{k}": v for k, v in pm.evidence.items()})
        if not proc_matched and self._owned_running.get(comp.id):
            proc_matched = True
            status.pids = list(self._owned_running[comp.id])
            status.evidence["process.owned"] = "verified ownership record"

        endpoints, all_ready, has_expected = self._assess_endpoints(comp)
        status.endpoints = endpoints

        # A GPS feed's health is its upstream source: its endpoint can exist while nothing is delivered. Through the
        # endpoint verdict it reads DEGRADED on a loss and RUNNING again on recovery.
        if comp.readiness == "gps-feed":
            feed_ready, feed_note, feed_state = self._gps_feed_verdict(comp, status.pids)
            has_expected = True
            all_ready = feed_ready
            status.evidence["gps.feed"] = feed_note
            # A reachable feed without a fix is healthy (a cold receiver takes minutes), but reads "no fix" until it has
            # one.
            status.evidence["gps.fix"] = {"ready": "fix", "connected": "no-fix",
                                          "no-receiver": "no-receiver"}.get(feed_state, "")

        status.run_state = _run_state_for_service(
            unit_states=unit_states,
            proc_matched=proc_matched,
            has_expected_endpoints=has_expected,
            all_endpoints_ready=all_ready,
            source_state=status.source_state,
            has_source=comp.source is not None,
            runtime_root_exists=self._paths.runtime_root_exists,
        )

        # ENABLED is not set here: `ControllerService._overlay_licensed_tx_enabled` turns UNKNOWN into it for a licensed
        # stack, never DISABLED.
        if not comp.tx_capable:
            status.tx_state = TxState.DISABLED
        elif status.run_state in UP_STATES:
            status.tx_state = TxState.UNKNOWN
        else:
            status.tx_state = TxState.DISABLED
        return status

    # -- helpers -----------------------------------------------------------

    def _assess_source(self, comp: Component):
        if comp.source is None:
            return _NA_SOURCE
        rec = self._binary_cover.get(comp.id)
        if rec is not None:
            # A binary-covered component has no checkout to compare: report the artifact, or it would read not
            # installed.
            commit = rec.components.get(comp.id, "")
            return SourceProbe(
                SourceState.BINARY, head=commit,
                version=f"binary@{rec.artifact_sha256[:9]}",
                evidence={"artifact": rec.filename, "sha256": rec.artifact_sha256,
                          "built_from": commit, "channel": "binary"})
        key = self._source_key(comp)
        probe = self._source_probes.get(key)
        if probe is None:
            probe = self._source_probes[key] = source_cache.probe_cached(
                self._cache, self._system, comp.source, key[0], git=self._sources, probe=probe_source)
        return probe

    def _source_key(self, comp: Component):
        """(checkout path, pin) of a component's git probe; None without a source or under a binary."""
        if comp.source is None or self._binary_cover.get(comp.id) is not None:
            return None
        return (str(self._paths.resolve_source(comp.source.path)), comp.source.pin_commit or "")

    def _prefetch_sources(self, comps) -> None:
        """Probe the distinct checkouts side by side, `SOURCE_WORKERS` at a time: git mostly waits on the disk. A probe
        that raises stores nothing, so `_assess_source` runs it again and its error shows there. Where no thread can
        start (Pyodide, a box at its thread limit) `_assess_source` probes each in turn."""
        if not self._sources:
            return
        todo = {}
        for comp in comps:
            key = self._source_key(comp)
            if key is not None and key not in self._source_probes:
                todo.setdefault(key, comp.source)
        if len(todo) < 2:
            return
        try:
            with ThreadPoolExecutor(max_workers=SOURCE_WORKERS) as pool:
                futures = {key: pool.submit(source_cache.probe_cached, self._cache, self._system, spec, key[0],
                                            git=True, probe=probe_source)
                           for key, spec in todo.items()}
        except RuntimeError:
            return
        for key, fut in futures.items():
            if fut.exception() is None:
                self._source_probes[key] = fut.result()

    def _gps_feed_ready(self, comp, pids=None) -> tuple[bool, str]:
        """(healthy, note) of `_gps_feed_verdict`."""
        return self._gps_feed_verdict(comp, pids)[:2]

    def _gps_feed_verdict(self, comp, pids=None) -> tuple[bool, str, str]:
        """(healthy, note, the marker's state or "") of a GPS feed, from the marker it writes about its source.

        `ready` (sentences arrive) and `connected` (source reachable, no fix yet) are healthy, and `auto` without a
        receiver. Anything else shows as DEGRADED."""
        from .gps import consumer_for_component
        consumer = consumer_for_component(comp.id)
        if not consumer:
            return True, "not a GPS feed", ""
        # One feed per instance: each running feed must be healthy, and one without a marker is not. An unhealthy
        # one is named. With no feed running, the existing markers count.
        from .commands import _RID_RE
        dirs = self._gps_feed_dirs(comp, consumer, pids) or [d for d in gps.feed_state_dirs(self._paths, consumer)
                                                             if (d / "readiness.json").exists()]
        if not dirs:
            return False, "no readiness marker", ""
        got = [(d, self._gps_marker_verdict(d / "readiness.json")) for d in dirs]
        d, v = next(((d, v) for d, v in got if not v[0]), got[0])
        name = d.parent.parent.name
        return v[0], (f"{name}: " if not v[0] and _RID_RE.fullmatch(name) and len(got) > 1 else "") + v[1], v[2]

    def _gps_feed_dirs(self, comp, consumer: str, pids) -> list:
        """The state dirs of the feed's running processes (`pids`, else its own process match): each one's --state
        token when it names this consumer's instance dir, else the bare one; in rid order, no repeats."""
        from pathlib import Path as _Path

        from .commands import _RID_RE
        if pids is None:
            pids = probe_process(self._system, comp.process, self._cmdlines).pids if comp.process else []
        table = self._cmdlines if self._cmdlines is not None else self._system.procfs.cmdlines()
        found = {}
        for pid in pids or ():
            argv = list(table.get(pid) or ())
            state = argv[argv.index("--state") + 1] if "--state" in argv[:-1] else ""
            rid = _Path(state).parent.parent.name if state else ""
            rid = rid if _RID_RE.fullmatch(rid) and _Path(state) == _Path(gps.bridge_state_dir(
                self._paths.runtime_root, consumer, rid)) else ""
            found[rid] = _Path(gps.bridge_state_dir(self._paths.runtime_root, consumer, rid))
        return [found[r] for r in sorted(found, key=lambda r: commands.rid_number(r) if r else 0)]

    def _gps_marker_verdict(self, marker) -> tuple[bool, str, str]:
        """`_gps_feed_verdict` for one feed's readiness marker."""
        import time

        from . import runtime_fs
        try:
            got = runtime_fs.loads_json(runtime_fs.read_text_regular(self._paths, marker,
                                                                    max_bytes=4096))
        except (OSError, ValueError, runtime_fs.PathContainmentError):
            return False, "no readiness marker", ""
        if not isinstance(got, dict):
            return False, "unreadable readiness marker", ""
        # As at the start gate: a marker that was not refreshed does not describe a running feed.
        if not gps.marker_is_fresh(got, time.time(), gps.MARKER_MAX_AGE_S):
            return False, "readiness marker is stale", ""
        # A feed killed just after its last refresh leaves a fresh marker, so its process must exist too.
        pid = gps.marker_owner_pid(got)
        if pid is None:
            return False, "readiness marker has no usable owner pid", ""
        if not procident.pid_exists_signal0(pid):
            return False, "readiness marker is stale (feed is gone)", ""
        state = str(got.get("state", ""))
        if state == "ready":
            return True, f"source live ({got.get('sentences', 0)} sentences)", state
        if state == "connected":
            return True, "source reachable, waiting for a fix", state
        if gps.auto_no_receiver(self._gps_source, got):
            return True, "no GPS receiver (source auto): running without position", "no-receiver"
        return False, f"source not delivering ({got.get('detail') or state or 'unknown'})", state

    def _assess_endpoints(
        self, comp: Component
    ) -> tuple[list[EndpointObservation], bool, bool, bool]:
        observations: list[EndpointObservation] = []
        expected_present: list[bool] = []
        specs = self._instance_endpoints.get(comp.id)
        if specs is None:
            specs = _meshcore_mode.expected_endpoints(comp, _meshcore_mode.DEFAULT_MODE)
        for spec in _radio_start.radio_endpoints(self._paths, specs):
            obs = EndpointObservation(spec=spec)
            if spec.kind == "tcp":
                # Not a port-only check: a listener on another address family or host does not satisfy the endpoint.
                present, detail = tcp_endpoint_match(
                    self._system, spec.address, listeners=self._listeners)
                obs.present = present
                obs.detail = detail
            elif spec.kind == "unix":
                sock = probe_socket(self._system, self._resolve_addr(spec.address))
                obs.present = sock.is_socket
                obs.detail = "socket present" if sock.is_socket else "absent"
                if sock.is_socket and spec.readiness == "daemon-status":
                    ds = probe_daemon_status(self._system,
                                             self._resolve_addr(spec.address))
                    if ds.reachable:
                        obs.detail = f"RADIO={ds.radio or '?'}"
                        if ds.tx_mode:
                            obs.detail += f" TXMODE={ds.tx_mode}"
                        # Present but not ready does not count as present.
                        obs.present = ds.ready
                    else:
                        obs.present = False
                        obs.detail = ds.evidence.get("error", "status unreadable")
            elif spec.kind == "path":
                # A path endpoint can be a symlink to a device node outside the root (a socat PTY link).
                present = self._system.fs.exists(
                    self._resolve_addr(spec.address, lenient=True))
                obs.present = present
                obs.detail = "present" if present else "absent"
            observations.append(obs)
            if spec.role in ("listener", "provider"):
                expected_present.append(obs.present)

        has_expected = bool(expected_present)
        all_ready = all(expected_present) if has_expected else False
        return observations, all_ready, has_expected


def _run_state_for_service(
    *,
    unit_states,
    proc_matched: bool,
    has_expected_endpoints: bool,
    all_endpoints_ready: bool,
    source_state: SourceState,
    has_source: bool,
    runtime_root_exists: bool,
) -> RunState:
    states = [u.state for u in unit_states]
    systemd_active = any(s is UnitState.ACTIVE for s in states)
    systemd_failed = any(s is UnitState.FAILED for s in states)
    systemd_unavailable = bool(states) and all(
        s in (UnitState.UNAVAILABLE, UnitState.TIMEOUT) for s in states
    )

    if systemd_failed and not (proc_matched or systemd_active):
        return RunState.FAILED

    running_evidence = systemd_active or proc_matched
    if running_evidence:
        if has_expected_endpoints:
            return RunState.RUNNING if all_endpoints_ready else RunState.DEGRADED
        return RunState.RUNNING

    # Not running.
    if has_source and (source_state in (SourceState.MISSING, SourceState.NOT_A_REPO)
                       or not runtime_root_exists):
        return RunState.NOT_INSTALLED
    if systemd_unavailable and not proc_matched and not has_expected_endpoints:
        return RunState.UNKNOWN
    return RunState.STOPPED


# Severity ranking used to roll a stack's components up to a single badge.
_SEVERITY = {
    RunState.FAILED: 6,
    RunState.DEGRADED: 5,
    RunState.UNKNOWN: 4,
    RunState.RUNNING: 3,
    RunState.NOT_INSTALLED: 2,
    RunState.STOPPED: 1,
    RunState.NOT_APPLICABLE: 0,
}


def summarize(snapshot: Snapshot) -> dict:
    """Component counts for `lhpc status`: their number and, in `states`, by run state."""
    states: dict[str, int] = {}
    components = 0
    for ss in snapshot.stacks:
        for st in ss.components.values():
            components += 1
            states[st.run_state.value] = states.get(st.run_state.value, 0) + 1
    return {"components": components, "states": states}


def stack_dependencies(stacks) -> dict[str, list[str]]:
    """Map each stack id to the other stack ids it depends on (via component
    `depends_on` edges that cross stack boundaries)."""
    owner = {c.id: s.id for s in stacks for c in s.components}
    deps: dict[str, list[str]] = {}
    for s in stacks:
        found: set[str] = set()
        for c in s.components:
            for dep in c.depends_on:
                ds = owner.get(dep)
                if ds and ds != s.id:
                    found.add(ds)
        deps[s.id] = sorted(found)
    return deps


def rollup_states(snapshot: Snapshot) -> dict[str, str]:
    """The worst run state per stack, as a value string.

    An optional component that is not installed does not count: `NOT_INSTALLED` outranks `STOPPED`, so it would make
    an installed, stopped stack read "not-installed". An installed optional one counts in full."""
    out: dict[str, str] = {}
    for ss in snapshot.stacks:
        optional_ids = {c.id for c in ss.stack.components if c.optional}
        worst = RunState.NOT_APPLICABLE
        for cid, st in ss.components.items():
            if st.run_state is RunState.NOT_INSTALLED and cid in optional_ids:
                continue
            if _SEVERITY[st.run_state] > _SEVERITY[worst]:
                worst = st.run_state
        # A stopped or missing main while another component runs: the stack lost its main process, so failed. An
        # interactive main never runs under lhpc, so it is left out.
        main = next((c for c in ss.stack.components if c.id == ss.stack.main), None)
        main_st = ss.components.get(ss.stack.main)
        if (worst in UP_STATES               # a helper is still live
                and main is not None and not main.interactive
                and main_st is not None and main_st.run_state in (RunState.STOPPED, RunState.NOT_INSTALLED)):
            worst = RunState.FAILED
        out[ss.stack.id] = worst.value
    return out


def _profile_from_source(source_state: SourceState) -> ProfileState:
    return {
        SourceState.MATCH: ProfileState.INSTALLED_UNVALIDATED,
        SourceState.DIFFERS: ProfileState.INSTALLED_UNVALIDATED,   # a candidate is the lane verdict's word
        SourceState.DIRTY: ProfileState.LOCALLY_MODIFIED,
        # A binary install is installed, not a validated profile.
        SourceState.BINARY: ProfileState.INSTALLED_UNVALIDATED,
    }.get(source_state, ProfileState.UNKNOWN)


def _find(stacks: tuple[Stack, ...], component_id: str) -> Component | None:
    for stack in stacks:
        c = stack.component(component_id)
        if c:
            return c
    return None


def component_note(status) -> str:
    """One short line on why a component is not plainly running, for the console and `lhpc status`; "" for none. A GPS
    feed without a fix or a receiver; for a degraded or failed component its feed's note, else the absent listeners."""
    ev = getattr(status, "evidence", None) or {}
    if ev.get("gps.fix") == "no-fix":
        return "no fix yet (the receiver is reachable)"
    if ev.get("gps.fix") == "no-receiver":
        return "no GPS receiver (auto): running without position; to choose: lhpc gps --source fixed|off"
    if getattr(getattr(status, "run_state", None), "value", "") not in ("degraded", "failed"):
        return ""
    if ev.get("gps.feed") and ev.get("gps.fix") != "fix":
        return f"GPS feed: {ev['gps.feed']}"
    absent = [o.spec.address for o in (getattr(status, "endpoints", None) or ()) if not o.present]
    return f"listener absent: {', '.join(absent)}" if absent else ""
