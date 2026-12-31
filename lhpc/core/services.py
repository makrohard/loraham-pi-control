"""The service layer that the CLI and the web adapter share: `ControllerService`, composed of the service_* mixins."""

from __future__ import annotations

import contextlib
import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import binary_install as binary_install_mod
from . import (
    build_plan,
    commands,
    instance_liveness,
    instances,
    jobresult,
    known_bands,
    manual_pin,
    meshcom_image,
    platforms,
    radio_start,
    spi_mode,
    stackupdates,
    update_plan,
)
from . import config as _cfgmod
from . import manifest as manifest_mod
from . import meshcore_mode as _meshcore_mode
from . import reticulum_members as _reticulum_members
from . import source_registry as _source_registry
from .config import (
    HW_SETUPS,
    Config,
    _stack_config_path,
    load_config,
    load_stack_config,
)
from .install import Installer, Plan
from .lifecycle import GUI_MISSING_HINT, Lifecycle
from .model import (
    UP_STATES,
    ComponentKind,
    RunState,
    Stack,
)
from .paths import PathContainmentError, Paths, resolve_paths
from .probes import RealSystem, System, hardware
from .snapshot_memo import invalidates_snapshot
from .status import Snapshot, StatusProber, component_note, rollup_states, summarize

_SPI_DEV = "/dev/spidev0.0"
_GPIO_MEANS = {True: "    normal on a PC: only SPI radios on a Pi's GPIO header use it",     # by: is this an x86 PC
               False: "    the SPI radios on the GPIO header need it: check that the HAT is seated and "
                      "`dtparam=spi=on` is in config.txt"}
_GPIO_DEV = "/dev/gpiochip0"
_UNSET = object()                # sentinel: "not yet resolved" (distinct from None)


from .service_base import (
    ActionResult,
    AdmissionRefused,
    ConfigWrite,
    SourceTxnBlocked,
    _canon_git_url,
    _proc_ceased,
    _proc_start_time,
    _StopRun,
    _SwitchReplace,
    admission_refusal,
)

# The names that the adapters and tests import from here; in `__all__` a re-export is no unused import.
__all__ = [
    "ActionResult",
    "ConfigWrite",
    "ControllerService",
    "SourceTxnBlocked",
    "_StopRun",
    "_canon_git_url",
    "_proc_ceased",
    "_proc_start_time",
]

# How long a shared acquire waits (a Start, a restart): longer than an ordinary config save, much shorter than an
# auto-install, which holds the lock exclusively; that Start is refused.
_CONFIG_STABLE_SHARED_TIMEOUT_S = 3.0


from . import firmware_pin, version_pin, web_client
from .service_admission import AdmissionOpsMixin
from .service_auto_install import AutoInstallOpsMixin
from .service_binary_channel import BinaryChannelMixin
from .service_binary_ops import BinaryOpsMixin
from .service_boot_restore import BootRestoreOpsMixin
from .service_build import BuildOpsMixin
from .service_config_files import ConfigFilesMixin
from .service_daemon import DaemonOpsMixin
from .service_daemon_params import DaemonParamsMixin
from .service_deps import DepsGatesMixin
from .service_firewall import FirewallOpsMixin
from .service_gps import GpsOpsMixin
from .service_hmac import HmacOpsMixin
from .service_identity import IdentityMixin
from .service_jobs import JobsOpsMixin
from .service_lifecycle_ops import LifecycleOpsMixin
from .service_maintenance import MaintenanceOpsMixin
from .service_meshcore import MeshcoreModeMixin
from .service_network import NetworkOpsMixin
from .service_overview import OverviewOpsMixin
from .service_params import ParamsConfigMixin
from .service_restart_marker import RestartMarkerMixin
from .service_rflog import RflogOpsMixin
from .service_secrets import SecretsOpsMixin
from .service_selfupdate import SelfUpdateOpsMixin, linger_command
from .service_stop import StopOpsMixin
from .service_system import SystemStatsMixin
from .service_webserver import WebserverOpsMixin


def _load_system_provider(paths):
    """The provider that $LHPC_SYSTEM_PROVIDER ("module:factory") names, from `factory(paths)`; None when the variable
    is unset or the factory says it is not active.

    A named provider that cannot be loaded raises: with a fallback to the real system a simulation would run real
    commands."""
    import importlib
    import os as _os
    spec = _os.environ.get("LHPC_SYSTEM_PROVIDER")
    if not spec:
        return None
    if ":" not in spec:
        raise RuntimeError(f"LHPC_SYSTEM_PROVIDER {spec!r} is malformed (want 'module:factory')")
    mod_name, _, attr = spec.partition(":")
    try:
        factory = getattr(importlib.import_module(mod_name), attr)
    except Exception as exc:
        raise RuntimeError(
            f"LHPC_SYSTEM_PROVIDER {spec!r} could not be loaded ({exc}) — refusing to run "
            "against real hardware under a requested simulation provider") from exc
    return factory(paths)                            # None: not active


class ControllerService(WebserverOpsMixin, AutoInstallOpsMixin, SelfUpdateOpsMixin, MaintenanceOpsMixin, ParamsConfigMixin, DepsGatesMixin, RestartMarkerMixin, MeshcoreModeMixin, IdentityMixin, ConfigFilesMixin, LifecycleOpsMixin, HmacOpsMixin, SystemStatsMixin, FirewallOpsMixin, BootRestoreOpsMixin,
                        BinaryChannelMixin, BinaryOpsMixin, NetworkOpsMixin, SecretsOpsMixin, RflogOpsMixin,
                        DaemonParamsMixin, GpsOpsMixin, AdmissionOpsMixin, JobsOpsMixin, StopOpsMixin, BuildOpsMixin, DaemonOpsMixin,
                        OverviewOpsMixin):
    """The core as one object. Construct one per process; the web app's threads share it. It holds the manifest and
    config caches and the per-thread lock bookkeeping; the state itself is on disk.

    `system` and `paths` can be injected (tests)."""

    def __init__(
        self,
        manifest_path: Path | None = None,
        system: System | None = None,
        paths: Paths | None = None,
    ) -> None:
        self._paths = paths or resolve_paths()
        # With neither `system` nor `manifest_path` injected, a provider named by $LHPC_SYSTEM_PROVIDER can supply the
        # system, a manifest and a spawn wrapper (simulation and tests).
        _ext = None
        if system is None and manifest_path is None:
            _ext = _load_system_provider(self._paths)
        self._manifest_path = manifest_path or (_ext.manifest_path if _ext else None)
        self._system = system or (_ext.system if _ext else RealSystem(self._paths.daemon_dir))
        self._ext = _ext
        self._stacks: tuple[Stack, ...] | None = None
        # GPS sets derived from the manifest; use_manifest drops them with _stacks.
        self._gps_stacks_cache: frozenset | None = None
        self._gps_consumers_cache: frozenset | None = None
        self._controller = _UNSET       # controller spec (None = none declared); lazy
        self._config: Config | None = None
        # One config cache for all threads, so a save in one is seen by the next read in any other.
        self._config_lock = threading.RLock()
        self._config_stamp = None               # the `local_stamp` the cache was built from
        # Lock ownership per thread: only a nested call in the same thread skips the acquisition, another thread
        # contends through `reslock`. Counts, so a nested call does not release the outer guard's lock.
        self._lock_state = threading.local()
        # Per thread: depth, mode and file of the config-stability guard (`_config_stable`).
        self._cfg_stable_state = threading.local()
        # Per thread: with a process-wide memo one web worker could serve another's snapshot from before a change. Also holds
        # `strict`, whether an entry that acts on the saved settings is at work (snapshot_memo.py).
        self._snapshot_state = threading.local()

    @contextmanager
    def _config_stable(self, exclusive: bool = False):
        """Hold the saved configuration stable on the config lock file; re-entrant per thread. A lock that stays busy
        past the timeout raises `SourceTxnBlocked`.

        Shared (default): config writes wait, other shared holders do not. Exclusive: for a run that also writes
        config; a write inside it reuses the held lock (`save_config_bundle`).

        The outermost entry sets the mode. It is never converted, as that is not atomic: exclusive beneath shared
        raises RuntimeError. Lock order: before the source and lifecycle locks."""
        import fcntl

        from . import runtime_fs
        st = self._cfg_stable_state
        depth = getattr(st, "depth", 0)
        if depth == 0:
            fh = runtime_fs.open_lock(self._paths, self._paths.under("config", ".lock"))
            try:
                from .config import _CONFIG_LOCK_POLL_S, CONFIG_LOCK_TIMEOUT_S
                lock_op = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
                timeout = CONFIG_LOCK_TIMEOUT_S if exclusive else _CONFIG_STABLE_SHARED_TIMEOUT_S
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        _cfgmod.guard_take(fh, self._paths, lock_op)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise SourceTxnBlocked(
                                "config-stability lock is busy — a long-running config operation "
                                "holds it; try again shortly") from None
                        time.sleep(_CONFIG_LOCK_POLL_S)
            except BaseException:
                fh.close()
                raise
            st.fh = fh
            st.exclusive = exclusive
        elif exclusive and not getattr(st, "exclusive", False):
            raise RuntimeError("config-stability: EXCLUSIVE requested beneath a SHARED guard")
        st.depth = depth + 1
        try:
            yield
        finally:
            st.depth -= 1
            if st.depth == 0:
                try:
                    try:
                        _cfgmod.guard_release(st.fh, self._paths)
                    finally:
                        st.fh.close()
                finally:
                    st.fh = None
                    st.exclusive = False

    @contextmanager
    def _config_unstable(self):
        """Release a shared config-stability guard for a long step that reads no saved configuration, then take it back:
        a required post-start can retry for longer than a config save waits. What the step uses must be read before.

        Does nothing without a shared guard of this thread; an exclusive holder needs its whole run. Taking it back
        blocks, so the caller holds the guard again afterwards. No long exclusive run is in the way: those take the task
        admission first, which the caller holds."""
        st = self._cfg_stable_state
        if getattr(st, "depth", 0) == 0 or getattr(st, "exclusive", False):
            yield
            return
        fh = st.fh
        _cfgmod.guard_release(fh, self._paths)
        try:
            yield
        finally:
            _cfgmod.guard_take(fh, self._paths)

    def _holds_config_exclusive(self) -> bool:
        """True while this thread holds the config-stability guard exclusively: a config write then reuses the held lock
        (`save_config_bundle`)."""
        st = self._cfg_stable_state
        return getattr(st, "depth", 0) > 0 and getattr(st, "exclusive", False)

    # ---- config / installer ---------------------------------------------

    def config(self) -> Config:
        """The settings. While they cannot be read, what shows them gets the defaults, an entry that acts on them a ConfigError."""
        with self._config_lock:
            # Reloaded when local.toml or its example changed (text, rights, link), and while local.toml does not read.
            stamp = _cfgmod.local_stamp(self._paths)
            if self._config is None or self._config.unreadable or stamp != self._config_stamp:
                self._config = load_config(self._paths)
                self._config_stamp = stamp
            config = self._config
        return config.strict() if getattr(self._snapshot_state, "strict", False) else config

    def web_session_secret(self) -> bytes:
        """The web console's persistent session secret (`config.web_session_secret`)."""
        from . import config as _config
        return _config.web_session_secret(self._paths)

    def _invalidate_config(self) -> None:
        """Drop the cached config and this thread's request memo after a config write: the next read loads from disk."""
        with self._config_lock:
            self._config = None
        self._snapshot_state.memo = None

    def _installer(self) -> Installer:
        return Installer(self._paths, self.stacks(), self.config(), self._system)

    # ---- manifest --------------------------------------------------------

    def stacks(self) -> tuple[Stack, ...]:
        if self._stacks is None:
            self._stacks = manifest_mod.resolve_exec_paths(manifest_mod.load_manifest(self._manifest_path), self._paths)
        return firmware_pin.stacks_of(self, version_pin.stacks_of(self, self._stacks))   # parts at the user's own pin

    def stack(self, stack_id: str) -> Stack | None:
        for s in self.stacks():
            if s.id == stack_id:
                return s
        return None

    def controller(self):
        """LHPC's own checkout as the manifest declares it, or None. Not a stack."""
        if self._controller is _UNSET:
            self._controller = manifest_mod.load_controller(self._manifest_path)
        return self._controller

    @invalidates_snapshot
    def use_manifest(self, path) -> None:
        """Point this service at another manifest and drop all it read from the old one: the stacks, the GPS sets
        and the controller identity. The lab switches between the packaged manifest and its overlay."""
        self._manifest_path = path
        self._stacks = None
        self._gps_stacks_cache = self._gps_consumers_cache = None
        self._controller = _UNSET

    def _controller_deps_sync_cmd(self) -> str:
        """The editable-install command for LHPC's own checkout after a `deps_changed` update: the deployment's
        interpreter against the checkout, shell-quoted. Empty when no controller is declared."""
        spec = self.controller()
        if spec is None:
            return ""
        root = self._paths.runtime_root
        python_bin = root / "venv" / "lhpc" / "bin" / "python"
        checkout = root.joinpath(*Path(spec.source_path).parts)
        from . import selfupdate
        return selfupdate.venv_sync_command(str(python_bin), str(checkout))

    def _controller_refusal(self, target) -> ActionResult | None:
        """The refusal of a generic verb on the controller's id, else None. `lhpc update <controller-id>` is no alias of
        self-update."""
        c = self.controller()
        if c is not None and target == c.id:
            return ActionResult(
                False, "LHPC's own checkout is controller-managed. Use: lhpc self-update",
                next_commands=["lhpc self-update"])
        return None

    def controller_identity_live(self) -> dict:
        """The live identity check of LHPC's own checkout (runs git): `{checked_at, status, ok, reason}`. `status`:
          * `not_applicable`: no controller is declared, or lhpc does not run from the checkout in the runtime root.
            Does not block self-update.
          * `unsafe`: the checkout or its layout fails a check. Blocks the apply of a self-update.
          * `ok`: every check passed.

        Stricter than `resolve_source`, which permits a symlink to an external checkout: LHPC itself must not run
        from an outside tree. No protection against a race of the same account."""
        import stat as _stat

        import lhpc as _lhpc

        from . import selfupdate as _su
        now = int(time.time())

        def verdict(status: str, reason: str) -> dict:
            return {"checked_at": now, "status": status, "ok": status == "ok",
                    "reason": reason[:200]}

        spec = self.controller()
        if spec is None:
            return verdict("not_applicable", "no controller declared")
        if spec.source_path != manifest_mod.CONTROLLER_SOURCE_PATH:
            return verdict("unsafe", "controller source_path is not the fixed value")
        try:
            checkout = self._paths.under(*Path(spec.source_path).parts)
        except PathContainmentError as exc:
            return verdict("unsafe", f"source path escapes runtime root ({exc})")

        # Self-hosted = lhpc runs from the checkout in the runtime root. Anything else is neutral: a plain or dev
        # install is no security failure.
        repo = _su.repo_root()
        real_checkout = os.path.realpath(checkout)
        if repo is None or not os.path.exists(checkout):
            return verdict("not_applicable",
                           "not self-hosted: no controller checkout under the runtime root")
        if os.path.realpath(repo) != real_checkout:
            return verdict("not_applicable",
                           "not self-hosted: lhpc runs from a different checkout")

        # Self-hosted: a check that fails from here on is unsafe.
        root = self._paths.runtime_root
        for label, pth in (("runtime root", root), ("src", root / "src"),
                           ("checkout", checkout)):
            try:
                st = os.lstat(pth)
            except OSError:
                return verdict("unsafe", f"{label} is missing")
            if _stat.S_ISLNK(st.st_mode):
                return verdict("unsafe", f"{label} is a symlink (fixed layout required)")
            if not _stat.S_ISDIR(st.st_mode):
                return verdict("unsafe", f"{label} is not a directory")
            if st.st_uid != os.getuid():
                return verdict("unsafe", f"{label} not owned by the service user")
            if st.st_mode & 0o022:
                return verdict("unsafe", f"{label} is group/other-writable")
        real_root = os.path.realpath(root)
        if not (real_checkout == real_root or real_checkout.startswith(real_root + os.sep)):
            return verdict("unsafe", "checkout realpath escapes the runtime root")
        if os.path.realpath(str(Path(_lhpc.__file__).resolve().parents[1])) != real_checkout:
            return verdict("unsafe", "the imported lhpc package is not the controller checkout's")
        g = _su._git(self._system, Path(real_checkout), ["rev-parse", "--is-inside-work-tree"], 10.0)
        if g.returncode != 0 or g.stdout.strip() != "true":
            return verdict("unsafe", "not a git checkout")
        b = _su._git(self._system, Path(real_checkout), ["rev-parse", "--abbrev-ref", "HEAD"], 10.0)
        head_branch = b.stdout.strip() if b.returncode == 0 else ""
        if head_branch == "HEAD":
            return verdict("unsafe", "checkout is in detached HEAD")
        if head_branch != spec.branch:
            return verdict("unsafe", f"checkout branch {head_branch!r} != {spec.branch!r}")
        # Any origin is accepted; without one there is nothing to update from.
        if not _su.origin_info(self._system, Path(real_checkout), spec.remote)["present"]:
            return verdict("unsafe", "checkout has no origin remote")
        return verdict("ok", "identity ok")

    @property
    def paths(self):
        """The runtime paths this service works on (read-only): what the lab, the demo and the adapters read."""
        return self._paths

    @property
    def runtime_root(self):
        """Absolute runtime installation root (display/resolution use)."""
        return self._paths.runtime_root

    # ---- snapshot --------------------------------------------------------

    def build_snapshot(self, *, fresh: bool = False, sources: bool = True) -> Snapshot:
        """Read-only assessment of every stack, kept for the current request or operation, as a page reads it many
        times; `invalidate_snapshot` drops it.

        `fresh=True` recomputes, for the rechecks under the operation locks. `sources=False` (the polls, which read
        run states only) runs no git: this request's snapshot if cached, else one that is not cached, its sources only
        missing/not-a-repo/binary/unknown."""
        cached = getattr(self._snapshot_state, "cache", None)
        if cached is not None and not fresh:
            return cached
        from . import source_cache
        # Components that a valid binary receipt covers: the prober reports the artifact instead of a missing checkout.
        binary_cover: dict = {}
        for s in self.stacks():
            spec = getattr(s, "binary", None)
            if spec is None:
                continue
            state, rec, _why = self.binary_receipt_state(s.id)
            if state == "valid" and rec is not None:
                for cid in spec.covers:
                    binary_cover[cid] = rec
        owned = self._lifecycle().owned_running()
        snap = StatusProber(self._system, self._paths, binary_cover=binary_cover, owned_running=owned,
                            gps_source=self.config().gps.source, sources=sources, cache=None if fresh else source_cache.SHARED,
                            instance_endpoints=lambda t: instances.status_endpoints(self, t, owned)).assess_stacks(
                                tuple(instances.stack_as(self, s, instances.live) for s in self.stacks()))
        self._overlay_runtime_bands(snap)
        self._overlay_gui_unavailable(snap)
        self._overlay_licensed_tx_enabled(snap)
        if sources:
            self._snapshot_state.cache = snap
        return snap

    def _overlay_licensed_tx_enabled(self, snap) -> None:
        """Report TX as enabled for a licensed stack whose declared RF chain runs: every required tx-capable component
        is up with a readable argv, none of them in a no-RF mode, and a daemon client has a live daemon on its band. The
        prober reports only disabled or unknown.

        An inference, no proof of a carrier and no check of the callsign. Only unknown becomes enabled; disabled
        stays."""
        from .model import TxState
        # The /proc scan is lazy: a box without a running licensed stack does not pay for it.
        argv_cache: dict = {}

        def _argvs():
            if not argv_cache:
                try:
                    argv_cache.update(self._system.procfs.cmdlines() or {})
                except Exception:
                    pass
                argv_cache.setdefault(-1, [])           # mark as attempted
            return argv_cache

        daemon_bands: set | None = None
        # Component status across the whole snapshot: an RF chain can span stacks.
        comp_status = {cid: st for s in snap.stacks for cid, st in s.components.items()}
        stack_of = {c.id: s.id for s in self.stacks() for c in s.components}
        for ss in snap.stacks:
            try:
                idf = self._identity_field(ss.stack.id)
            except Exception:
                continue          # identity resolution unavailable -> leave the probed truth
            if not idf or idf.get("enforce") != "licensed":
                continue
            # The declared chain: optional helpers and components without a run command are no part of the live RF path.
            # It spans stacks: graywolf transmits through loraham-kiss-tnc, so its own process proves no transmitter.
            required = [c for c in self._tx_chain_components(ss.stack)
                        if c.tx_capable and c.run_argv and not c.optional]
            proven = bool(required)
            for c in required:
                # A chain member can be a component of another stack.
                st = ss.components.get(c.id) or comp_status.get(c.id)
                if st is None or st.run_state not in UP_STATES:
                    proven = False                      # chain incomplete
                    break
                toks = [t for t in (_argvs().get(pid) for pid in (st.pids or ())) if t]
                if not toks:
                    proven = False                      # no readable argv: we know nothing
                    break
                if any(self._argv_rf_verdict(t) == "no-rf" for t in toks):
                    proven = False
                    break
                if self.DAEMON_ID in (c.depends_on or ()):
                    if daemon_bands is None:
                        daemon_bands = self._live_daemon_bands(snap, _argvs())
                    try:
                        band = self._effective_band(stack_of.get(c.id, ss.stack.id), c.band)
                    except Exception:
                        band = c.band
                    if not daemon_bands or (band and band not in daemon_bands):
                        proven = False                  # no radio behind this client
                        break
            if not proven:
                continue
            for c in ss.stack.components:
                st = ss.components.get(c.id)
                if (c.tx_capable and st is not None and st.run_state in UP_STATES
                        and st.tx_state is TxState.UNKNOWN):
                    st.tx_state = TxState.ENABLED

    def _tx_chain_components(self, stack) -> list:
        """The components of `stack` and all they reach through `depends_on`, other stacks' too, each once. An unknown
        id is skipped."""
        by_id = {c.id: c for s in self.stacks() for c in instances.stack_as(self, s, instances.live).components}
        seen: set = set()
        out: list = []
        pending = [c.id for c in stack.components]
        while pending:
            cid = pending.pop(0)
            if cid in seen:
                continue
            seen.add(cid)
            comp = by_id.get(cid)
            if comp is None:
                continue
            out.append(comp)
            pending.extend(comp.depends_on or ())
        return out

    def _live_daemon_bands(self, snap, argvs) -> set:
        """The bands that the running LoRaHAM daemon serves, by the snapshot and its argv; empty without one. An argv
        that names no known band counts for every band."""
        bands: set = set()
        for ss in snap.stacks:
            st = ss.components.get(self.DAEMON_ID)
            if st is None or st.run_state not in UP_STATES:
                continue
            seen: set = set()
            for pid in (st.pids or ()):
                toks = list(argvs.get(pid) or ())
                for i, t in enumerate(toks):
                    if t == "--radio" and i + 1 < len(toks):
                        seen.add(toks[i + 1])
                    elif t.startswith("--radio="):
                        seen.add(t.split("=", 1)[1])
            bands |= (seen & set(known_bands.ALL)) or set(known_bands.ALL)
        return bands

    @staticmethod
    def _argv_rf_verdict(argv) -> str:
        """`"rf"`, `"no-rf"` or `"unknown"` (no rule for this process) of one live argv.

        No RF: a `--backend` other than `loraham`, a MeshCom bridge without one (upstream defaults to `fake`),
        `--rx-only`, a QEMU guest that does not boot an `extradio` image.
        """
        toks = list(argv or ())
        if not toks:
            return "unknown"
        backend_ok = False
        for i, t in enumerate(toks):
            if t == "--rx-only":
                return "no-rf"
            if t == "--backend" or t.startswith("--backend="):
                val = t.split("=", 1)[1] if "=" in t else (toks[i + 1] if i + 1 < len(toks) else "")
                if val != "loraham":
                    return "no-rf"
                backend_ok = True
        is_bridge = any("meshcom-loraham-bridge" in t for t in toks)
        if is_bridge:
            return "rf" if backend_ok else "no-rf"
        if any(t.endswith("qemu-system-xtensa") or "/qemu-system-xtensa" in t for t in toks):
            # The image the guest boots decides: a `--backend loraham` on the emulator's command line does not replace
            # it.
            return "rf" if meshcom_image.boots_extradio(toks) else "no-rf"
        return "rf" if backend_ok else "unknown"

    def _overlay_gui_unavailable(self, snap) -> None:
        """A stopped or not installed component that lacks a GUI-only dependency (`gui_unavailable_components`) reads
        NOT_APPLICABLE: "not-installed" would invite an install that cannot work. Probed only for stacks that declare a
        GUI requirement."""
        from .model import RunState
        for ss in snap.stacks:
            if not any(getattr(r, "gui", False)
                       for c in ss.stack.components for r in c.requires):
                continue
            try:
                skip = set(self.gui_unavailable_components(ss.stack))
            except Exception:
                continue      # no probe: the states stay as they are
            for c in ss.stack.components:
                st = ss.components.get(c.id)
                if c.id not in skip or not st:
                    continue
                # STOPPED too: a checkout can exist without the GUI toolkit.
                if st.run_state in (RunState.NOT_INSTALLED, RunState.STOPPED):
                    st.run_state = RunState.NOT_APPLICABLE

    def _overlay_runtime_bands(self, snap) -> None:
        """Show the band that a running component was launched on (`launch_band`), on the component and where others
        depend on it; the prober knows only the manifest's `comp.band`."""
        for ss in snap.stacks:
            marker = self.launch_band(ss.stack.id)
            if not marker:
                continue
            for comp in ss.stack.components:
                st = ss.components.get(comp.id)
                if st is not None and comp.band and st.run_state in UP_STATES:
                    st.band = marker
        band_of = {cid: st.band for ss in snap.stacks for cid, st in ss.components.items() if st.band}
        for ss in snap.stacks:
            for st in ss.components.values():
                for dep in st.dependencies:
                    if band_of.get(dep.component_id):
                        dep.band = band_of[dep.component_id]

    def invalidate_snapshot(self) -> None:
        """Drop this thread's snapshot and request memo: at the start of each web request and around the public mutating
        operations (`@invalidates_snapshot`)."""
        self._snapshot_state.cache = None
        self._snapshot_state.memo = None

    def _request_memo(self, key, compute):
        """`compute()` once per request, kept per thread next to the snapshot and dropped with it; `_invalidate_config`
        drops it too. An exception is not kept."""
        st = self._snapshot_state
        memo = getattr(st, "memo", None)
        if memo is None:
            memo = st.memo = {}
        try:
            return memo[key]
        except KeyError:
            val = memo[key] = compute()
            return val

    def _stack_config_cached(self, stack_id: str, band: str = "", inst=None) -> dict:
        """`load_stack_config` once per request. The key holds the file's inode, size and mtime, for writes by other
        processes. The dict is shared: do not change it. A malformed file raises `ConfigError` on every read."""
        try:
            st = os.stat(_stack_config_path(self._paths, stack_id, inst))
            sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            sig = None
        return self._request_memo(("stack-config", stack_id, band, commands.own_rid(inst), sig),
                                  lambda: load_stack_config(self._paths, stack_id, band, inst))

    # ---- read-only operations --------------------------------------------

    def list_stacks(self) -> ActionResult:
        stacks = self.stacks()
        details = [
            f"{s.id:10s} {len(s.components):2d} components  {s.summary}" for s in stacks
        ]
        return ActionResult(
            ok=True,
            summary=f"{len(stacks)} stacks defined in the manifest.",
            details=details,
            next_commands=["lhpc status", "lhpc explain <stack>"],
        )

    def status(self, stack_id: str | None = None) -> ActionResult:
        if stack_id and self.stack(stack_id) is None:
            return self._unknown_stack(stack_id)
        snap = self.build_snapshot()
        rollup, by_inst = rollup_states(snap), instance_liveness.rows(self, snap)
        words = stackupdates.verdicts(self, snap)
        details: list[str] = [n] if (n := radio_start.no_list_notice(self._paths)) else []
        if not stack_id:
            counts = summarize(snap)["states"]
            tally = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            details.append(f"{len(snap.stacks)} stacks, "
                           f"{summarize(snap)['components']} components: {tally}")
            details.append("")
        for ss in snap.stacks:
            if stack_id and ss.stack.id != stack_id:
                continue
            details.append(f"[{ss.stack.id}] {ss.stack.name}  ({rollup[ss.stack.id]})")
            if ss.stack.id == _meshcore_mode.STACK_ID:
                # The saved mode of each radio and, while the stack runs with another one, the running mode.
                _mi = instances.saved_insts(self, ss.stack.id)
                for i in _mi:
                    saved, live = self.meshcore_mode_display(i), self.meshcore_running_mode(i)
                    line = f"  mode{f' {i.rid}' if i is not None and len(_mi) > 1 else ''}: {saved or '(unreadable stack config)'}"
                    if saved and live != saved and rollup[ss.stack.id] in ("running", "degraded"):
                        line += f"  (running: {live} — restart to apply)"
                    details.append(line)
            for comp in ss.stack.components:
                st = ss.components[comp.id]
                details.extend(_render_component(comp, st, words[comp.id][1]) + instance_liveness.lines(by_inst.get(comp.id, ())))
                if comp.id == web_client.COMPONENT and (_wl := web_client.status(self)):
                    details.append(f"    {_wl}")
                # Post-start outcomes, e.g. of the MeshCom callsign push. An unreadable result does not break status.
                try:
                    details.extend(f"        {line}"
                                   for line in self._post_start_outcomes(comp.id))
                except Exception:
                    pass
        observed = self._observed_conflicts(snap)
        if observed:
            details.append("")
            details.append("Observed resource conflicts:")
            for c in observed:
                details.append(f"  ! {c.message}")
        flagged = [sid for sid in self.restart_required_stacks()
                   if not stack_id or sid.partition("@")[0] == stack_id]          # its radios' markers too
        if flagged:
            details.append("")
            for sid in flagged:
                marker = self.restart_required(sid) or {}
                if marker.get("unsafe"):
                    details.append(f"  ! RESTART REQUIRED (safe-side): '{sid}' — "
                                   f"{marker.get('reason', 'marker unreadable')}")
                else:
                    details.append(f"  ! RESTART REQUIRED: '{sid}' — saved settings differ from the running stack (" + (
                        "; ".join(f"lhpc stack restart {k}" for k in ([sid] if "@" in sid else instances.stop_keys(self, sid)))
                        or "restart it by name") + ")")
        # Source updates that are not finished.
        try:
            pending = self._installer().pending_states()
        except Exception as exc:                # reported, does not break status
            pending = [("state/source-txn", "recovery-required",
                        f"the source journals could not be read ({type(exc).__name__}) — "
                        "inspect them by hand")]
        if pending:
            details.append("")
            details.extend(f"  ! {rel}: {word} — {how}" for rel, word, how in pending)
        if not snap.runtime_root_exists:
            details.append("")
            details.append(
                "Note: runtime root not installed; managed sources report "
                "'not-installed' (expected before install)."
            )
        # LHPC's own checkout, not a stack.
        if not stack_id:
            cs = self.controller_status()
            if cs is not None:
                details.append("")
                idv = cs.get("identity")
                st_id = (idv or {}).get("status")
                if idv is None:
                    ident = "identity unchecked"
                elif st_id == "ok":
                    ident = "identity ok"
                elif st_id == "unsafe":
                    ident = f"identity UNSAFE ({idv.get('reason', '')})"
                else:
                    ident = "not self-hosted"
                upd = "update available" if cs["update_available"] else "up to date"
                head = f"@{cs['head_short']}" if cs["head_short"] else ""
                state, what = self.self_update_incomplete()
                details.append(f"[controller] {cs['display_name']}  ({upd}"
                               + (f", {state})" if state else ")"))
                details.append(f"  v{cs['version']} {head}  {ident}  — manage with: "
                               f"{cs['self_update_cmd']}")
                if state:
                    details.append(f"  ! {state}: {what} — resolve it with: "
                                   f"{self._incomplete_remedy(state)}")
                try:
                    from . import updater_units as _uu
                    if self.updater_integration()["status"] == _uu.COMPATIBLE:
                        details.append(f"  ! {_uu.COMPATIBLE_NOTE}")
                except Exception:               # a diagnostic line never breaks status
                    pass
        # Disk space: only when the worst filesystem is not ok.
        if not stack_id:
            from .service_system import disk_figure, worst_disk_row
            worst = worst_disk_row(self.disk_health())
            if worst is not None and worst["level"] != "ok":
                details.append("")
                details.append(f"disk: {worst['level'].upper()} ({disk_figure(worst)})")
        # Success also when stacks are stopped: status is informational.
        return ActionResult(
            ok=True,
            summary="Status collected (read-only; no network, no changes).",
            details=details,
            next_commands=["lhpc explain <stack>", "lhpc doctor", "lhpc status --versions"],
        )

    def _venv_versions(self, comp) -> dict[str, str]:
        """`venv_packages` -> the version installed in the component's `.venv`, read from the
        `.dist-info` directory names ("-" = not installed there)."""
        lib = self._paths.resolve_source(comp.source.path) / ".venv" / "lib"
        out = {}
        for name in comp.venv_packages:
            norm = name.lower().replace("-", "_")
            found = sorted({d.name[len(norm) + 1:-len(".dist-info")]
                            for d in lib.glob("python3*/site-packages/*.dist-info")
                            if d.name.lower().startswith(norm + "-")})
            out[name] = "/".join(found) or "-"
        return out

    def status_versions(self) -> ActionResult:
        snap = self.build_snapshot()
        words = stackupdates.verdicts(self, snap)
        details: list[str] = []
        for ss in snap.stacks:
            # package -> version -> components, to name a package the stack runs in two versions
            seen: dict[str, dict[str, list[str]]] = {}
            unbuilt = set(self.unbuilt_components(ss.stack.id))   # e.g. after a source update
            for comp in ss.stack.components:
                if comp.source is None:
                    continue
                st = ss.components[comp.id]
                pin = (comp.source.pin_commit[:12] or "-") if comp.source else "-"
                tag = comp.source.pin_tag or "-"
                if st.source_state.value == "binary":
                    # Binary channel: the artifact's own provenance is the honest answer —
                    # there is no checkout whose HEAD could be compared to the pin.
                    details.append(
                        f"  {comp.id:24s} {words[comp.id][1]:17s} "
                        f"{st.source_version} built_from={(st.source_head or '-')[:12]} "
                        f"pin={pin}"
                    )
                else:
                    versions = self._venv_versions(comp) if comp.venv_packages else {}
                    for name, ver in versions.items():
                        if ver != "-":
                            seen.setdefault(name, {}).setdefault(ver, []).append(comp.id)
                    details.append(
                        f"  {comp.id:24s} {words[comp.id][1]:17s} "
                        f"pin={pin} tag={tag}"
                        + (" needs-rebuild" if comp.id in unbuilt else "")
                        + "".join(f" {n}={v}" for n, v in versions.items())
                    )
            for name, by_ver in seen.items():
                if len(by_ver) > 1:
                    details.append(f"  {ss.stack.id}: {name} in {len(by_ver)} versions — " + ", ".join(
                        f"{v} ({', '.join(ids)})" for v, ids in sorted(by_ver.items())))
        return ActionResult(
            ok=True,
            summary="Source/lane status (local git and the last source-check only; no fetch).",
            details=details,
            next_commands=["lhpc status", "lhpc doctor"],
        )

    def explain(self, stack_id: str) -> ActionResult:
        s = self.stack(stack_id)
        if s is None:
            return self._unknown_stack(stack_id)
        gui_unavailable = set(self.gui_unavailable_components(s))
        details = [s.summary, "", "Components (manual start order):"]
        ordered = sorted(
            s.components, key=lambda c: (c.start_order is None, c.start_order or 0)
        )
        for c in ordered:
            order = "-" if c.start_order is None else str(c.start_order)
            tx = "TX-capable" if c.tx_capable else "RX-only"
            band = f" {c.band}MHz" if c.band else ""
            details.append(f"  {order}. {c.id}{band} — {c.purpose} [{c.kind.value}, {tx}]")
            if c.depends_on:
                details.append(f"        depends on: {', '.join(c.depends_on)}")
            details.extend(f"        depends on (backend {b}): {', '.join(deps)}" for b, deps in c.backend_depends)
            for r in c.resources:
                extra = f" = {r.requirement}" if r.requirement else ""
                details.append(f"        claims {r.key} ({r.mode.value}{extra})" + (f" (backend {r.backend})" if r.backend else ""))
            if c.note:
                details.append(f"        note: {c.note}")
            if c.id in gui_unavailable:
                details.append(f"        UNAVAILABLE HERE: {GUI_MISSING_HINT}")
        return ActionResult(
            ok=True,
            summary=f"Stack '{s.id}': {s.name}",
            details=details,
            next_commands=[f"lhpc status {s.id}"],
        )

    def doctor(self) -> ActionResult:
        from . import doctor_findings
        from .doctor_findings import Finding, Fix, as_data, render, run_fix
        sys = self._system
        found: list[Finding] = []          # one finding per line; the CLI text is render(found, install_cmds)

        def add(group, key, severity, text, prefix="  ", more=(), block=False, fixes=()):
            found.append(Finding(group, key, severity, text, prefix, tuple(more), block, tuple(fixes)))

        def block(group, key, severity, text, more=(), fixes=()):          # "  ! " after an empty line
            add(group, key, severity, text, "  ! ", more, True, fixes)
        # The install and grant commands of the unsatisfied dependencies, printed last; LHPC's own install and build
        # actions are left out.
        install_cmds: list[str] = []

        def _add_cmd(cmd: str) -> None:
            if cmd and cmd not in install_cmds and not cmd.startswith(("lhpc install", "lhpc build")):
                install_cmds.append(cmd)

        root, have_root = self._paths.runtime_root, self._paths.runtime_root_exists
        add("system", "runtime-root", "ok" if have_root else "warn",
            f"runtime root: {'present' if have_root else 'absent (run lhpc bootstrap)'} ({root})", prefix="",
            fixes=() if have_root else (Fix("copy", "lhpc bootstrap"),))
        found += doctor_findings.settings_findings(self.config(), _cfgmod.unused_entries(self._paths))
        for key, user in (("systemctl", False), ("systemctl-user", True)):
            chk = hardware.check_systemctl(sys, user=user)
            if user and not chk.ok and os.environ.get("INVOCATION_ID") and not self._user_bus_ok():
                add("system", key, "info", "systemctl --user: not checked from the console (it cannot reach the user "
                    "bus); `lhpc doctor` in a shell checks it")          # no user-bus access, not a missing linger
                continue
            linger = linger_command() if user and not chk.ok else ""
            add("system", key, "ok" if chk.ok else "warn", f"systemctl{' --user' if user else ''}: {chk.detail}",
                more=(f"    for autostart at boot run: {linger}",) if linger else (),
                fixes=(Fix("copy", linger),) if linger else ())
        # The clock check that certificate operations depend on, with its reason. Informational: running stacks needs no
        # verified clock.
        from .clock import CLOCK_OVERRIDE_FLAG, gps_time_line
        from .service_system import clock_verified
        clock_ok, clock_why = clock_verified()
        add("system", "clock", "ok" if clock_ok else "info", "clock: " + (
            "verified (certificates may be issued)" if clock_ok else
            f"NOT verified — {clock_why}; certificate operations refuse until it is; "
            f"fix the clock or its verification, or use {CLOCK_OVERRIDE_FLAG}"))
        found += gps_time_line(sys.runner)                       # gpsd started by hand feeds chrony nothing
        # Disk space, one line per filesystem. A critical one makes doctor non-OK.
        from .service_system import disk_figure
        disk_critical = False
        for row in self.disk_health():
            inodes = ("" if not row["total_inodes"] else
                      f", {100 - 100 * row['free_inodes'] // row['total_inodes']} % inodes used")
            add("system", "disk", {"ok": "ok", "critical": "err"}.get(row["level"], "info"),
                f"disk {row['path']}: {row['free_b'] / 1024 ** 3:.1f} GiB free of "
                f"{row['total_b'] / 1024 ** 3:.0f} GiB{inodes}: {row['level']}"
                + (f" ({disk_figure(row)})" if row["level"] != "ok" else ""))
            disk_critical = disk_critical or row["level"] == "critical"
        # Certificate expiry. An expired server certificate makes doctor non-OK.
        cert_expired = False
        if have_root:
            from . import pki as _pki
            try:
                pst = _pki.pki_status(self._paths)
            except (_pki.PKIError, OSError, ValueError) as exc:
                add("certs", "certs-unreadable", "warn", f"certificates: unreadable ({exc})")
            else:
                sv = pst["server_cert"].get("expiry")
                if sv:
                    flag = "!" if (sv["state"] != "ok" or sv["over_cap"]) else " "
                    cert_expired = sv["state"] == "expired"
                    renew = "lhpc webserver tls-renew" if cert_expired else ""
                    add("certs", "server-cert", "err" if cert_expired else "warn" if flag == "!" else "ok",
                        f"server certificate: {pst['server_cert']['expiry_text']}", prefix=f" {flag}",
                        more=(f"    renew it: {renew}",) if renew else (), fixes=(Fix("copy", renew),) if renew else ())
                for c in pst["clients"]:
                    if c.get("expiry_mark"):
                        label = c.get("label", "?")
                        cmd = f"lhpc webserver cert reissue {label}"
                        add("certs", "client-cert", "warn",
                            f"client certificate '{label}': {c['expiry_mark']}: reissue it: {cmd}", prefix=" !",
                            fixes=(Fix("run", cmd, action=("reissue", label)),))
                if pst.get("index_problem"):
                    add("certs", "client-cert-list", "warn",
                        f"client-certificate list: repair needed: {pst['index_problem']}", prefix=" !")
        # LHPC's own system dependencies. A missing required one makes doctor non-OK.
        required_missing = False
        for grp in self.controller_system_deps():
            for d in grp["deps"]:
                if d["satisfied"]:
                    state, sev = "present", "ok"
                elif d["required"]:
                    required_missing = True
                    state, sev = (f"MISSING — {d['install']}" if d["install"] else "MISSING"), "err"
                else:
                    hint = ": commands below" if "\n" in d["install"] else f": {d['install']}" if d["install"] else ""
                    state, sev = f"not installed (optional — {d['purpose']}{hint})", "info"
                if not d["satisfied"]:
                    _add_cmd(d["install"])
                add("packages", "controller-dep", sev, f"{d['what']}: {state}",
                    fixes=(Fix("copy", d["install"]),) if sev != "ok" and d["install"] else ())
        pc = platforms.kernel_arch(sys.fs) in platforms.X86_MACHINES
        for dev in (_SPI_DEV, _GPIO_DEV):
            chk = hardware.check_char_device(sys, dev)
            gpio_gone = dev == _GPIO_DEV and not chk.ok
            add("hardware", "char-device", "ok" if chk.ok else "info" if gpio_gone and pc else "warn",
                f"{dev}: {chk.detail}", more=(_GPIO_MEANS[pc],) if gpio_gone else ())
        found += [*spi_mode.doctor_lines(self._paths, instances.stacks_in_use(self), self._lifecycle().source_dir),
                  *radio_start.doctor_usb(self), *instances.support_doctor_lines(self)]  # USB radios; the support list

        # Configured source paths present?
        present = missing = covered = 0
        for s in self.stacks():
            for c in s.components:
                if c.source is None:
                    continue
                p = str(self._paths.resolve_source(c.source.path))
                if sys.fs.exists(p):
                    present += 1
                elif self.binary_covers(c.id):
                    # No checkout by design: the artifact is the build output.
                    covered += 1
                else:
                    missing += 1
        _src = f"configured sources: {present} present"
        if covered:
            _src += f", {covered} provided by a binary artifact"
        if missing:
            _src += f", {missing} missing"
        add("packages", "sources", "warn" if missing else "ok", _src,
            fixes=(Fix("link", "install-stacks"),) if missing else ())

        # The unmet dependencies of each stack, with the operator's command: LHPC installs no system packages.
        from . import deps as deps_mod
        any_missing = False
        for s in self.stacks():
            groups = self.deps_report(s.id)
            unmet = [d for d in groups["system"] + groups["build"] if not d.satisfied]
            if not unmet:
                continue
            any_missing = True
            lines, fixes = [], []
            for d in unmet:
                line = f"    [{d.kind}] {d.label} — {d.detail}"
                if d.install_cmd:
                    line += f" | run yourself: {d.install_cmd}"
                    _add_cmd(d.install_cmd)
                    fixes.append(run_fix(d.install_cmd))
                lines.append(line)
            # GUI-only prerequisites are opt-in (`--with-gui`): a stack missing only those is information.
            add("packages", "stack-deps", "info" if all(d.gui for d in unmet) else "warn",
                f"{s.id}: unmet dependencies", more=lines, fixes=fixes)
        if not any_missing:
            add("packages", "deps-satisfied", "ok", "dependencies: all declared system/build prerequisites satisfied")
        add("packages", "deps-note", "info", f"({deps_mod.NOT_EXECUTED_NOTE})")

        # A binary receipt that no longer matches the disk: named here with the reason and the way out.
        for s in self.stacks():
            if self.binary_spec(s.id) is None:
                continue
            state, _rec, why = self.binary_receipt_state(s.id)
            if state in ("unsafe", "superseded"):
                _cmd = f"lhpc install {s.id} --source binary --yes"
                add("packages", "binary-receipt", "warn", f"{s.id}: binary install {state} — {why}",
                    more=[f"    | run yourself: {_cmd}"], fixes=[run_fix(_cmd)])
                _add_cmd(_cmd)
        if (_wl := web_client.status(self)) and "unproven" in _wl:
            add("stacks", "meshtastic-web-client", "warn", f"meshtastic: {_wl}")   # a daemon change since the pairing

        # The console's maintenance pass (`maintenance.py`): each task's last success and last failure.
        from . import maintenance
        m_state, m_tasks = maintenance.read(self._paths)
        if m_state == "absent":
            add("maint", "maintenance-never", "info", "maintenance: never run — the console runs it every 60 s or "
                "300 s while it runs; until then no log is cut on a schedule and nothing is refreshed")
        for name, at, msg in maintenance.failing(self._paths):
            add("maint", "maintenance-failed", "warn", f"maintenance {name}: FAILED{' at ' + at if at else ''} — {msg}",
                prefix=" !")
        if m_state == "ok":
            for name, _task in maintenance.TASKS:
                e = m_tasks.get(name) or {}
                if e.get("last") != "ok":
                    continue
                ok_at = e.get("last_success", {}).get("at", "")
                fail = e.get("last_failure")
                add("maint", "maintenance-ok", "ok", f"maintenance {name}: ok at {ok_at}"
                    + (f" (last failure {fail.get('at', '')}: {fail.get('message', '')})" if fail else ""))

        # Run-state tally.
        snap = self.build_snapshot()
        tally: dict[str, int] = {}
        for ss in snap.stacks:
            for st in ss.components.values():
                tally[st.run_state.value] = tally.get(st.run_state.value, 0) + 1
        add("stacks", "components", "ok", "components: " + ", ".join(f"{k}={v}" for k, v in sorted(tally.items())))
        observed = self._observed_conflicts(snap)
        add("stacks", "conflicts", "warn" if observed else "ok", f"observed resource conflicts: {len(observed)}",
            more=("    `lhpc status` names them",) if observed else (), fixes=(Fix("copy", "lhpc status"),) if observed else ())

        # Boot restore is skipped while the installed console units are not proven, e.g. after an update that changed a
        # unit template: said here, before a reboot shows it.
        try:
            proven, why = self._web_integration_proven()
        except Exception:                       # never let a diagnostic break doctor
            proven, why = True, ""
        repair = "lhpc self-update --repair-integration"
        if not proven:
            block("boot", "boot-restore", "warn", "BOOT RESTORE WILL BE SKIPPED — " + why,
                  ["    stacks will NOT come back after a reboot until this is repaired:", f"      {repair}"],
                  [Fix("run", repair, confirm=True, action=("repair-integration",))])
        elif why:                               # proven on another release's units: say so
            block("boot", "boot-restore-compatible", "info", why, fixes=[Fix("copy", repair)])

        # An update that replaced the firewall helper leaves the installed one stale: the next boot
        # starts the console loopback-only until it is re-applied. Say it before that reboot.
        try:
            fw_note = self.firewall_reapply_notice()
        except Exception:                       # never let a diagnostic break doctor
            fw_note = None
        if fw_note:
            block("boot", "firewall-reapply", "err", "FIREWALL RE-APPLY REQUIRED — " + fw_note["text"],
                  ["    run, before you reboot:", *(f"      {c}" for c in fw_note["commands"])],
                  [*(Fix("copy", c) for c in fw_note["commands"]), Fix("link", "firewall")])

        # An AP profile whose clients the firewall drops (no DHCP/DNS) is an access point that nobody can join.
        try:
            ap_gap = self.ap_firewall_gap()
        except Exception:                       # never let a diagnostic break doctor
            ap_gap = None
        if ap_gap:
            cmds = ap_gap["commands"]
            block("boot", "ap-firewall-gap", "warn", ap_gap["line"], ["    run:", *(f"      {c}" for c in cmds)] if cmds
                  else [], [Fix("copy", c) for c in cmds])

        # A malformed [gps] disables the position and old per-stack values are ignored: both are said here.
        gcfg = getattr(self.config(), "gps", None)
        if gcfg is not None and not getattr(gcfg, "valid", True):
            block("gps", "gps-disabled", "warn", f"POSITION SOURCE DISABLED — {gcfg.reason}",
                  ["    stacks that would use GPS will start without a position:",
                   "      lhpc gps --source <auto|off|gpsd|nmea|fixed>"], [Fix("link", "gps")])
        elif gcfg is not None and getattr(gcfg, "source", "") == "gpsd":
            # gpsd can answer without a receiver: with Debian's default (`DEVICES=""`, `USBAUTO`) it learns one from a
            # udev hotplug event, so after a restart with the receiver plugged in it has none.
            from .gps import gpsd_devices
            # One timeout for the whole exchange: doctor is bounded.
            _devs, _err = gpsd_devices(gcfg.host, gcfg.port, timeout=1.0)
            # The commands act on the machine they run on, so a remote gpsd is named. `local_gpsd` also knows other
            # loopback forms (127.0.0.2, `localhost.`, expanded IPv6).
            _where = "" if gcfg.local_gpsd else f"   # ON {gcfg.host}, not here"
            if _err:                            # the copied command is the printed one, its comment included
                cmd = f"sudo systemctl status gpsd{_where}"
                block("gps", "gpsd-down", "warn", f"gpsd at {gcfg.host}:{gcfg.port} is not answering — {_err}",
                      ["    a stack with GPS on will refuse to start:", f"      {cmd}"], [Fix("copy", cmd)])
            elif not _devs:
                cmd = f"sudo gpsdctl add /dev/ttyACM0{_where or '      # its path'}"
                block("gps", "gpsd-no-receiver", "warn",
                      f"gpsd at {gcfg.host}:{gcfg.port} answers but owns NO receiver",
                      ["    it will deliver no position at all; re-attach the device:", f"      {cmd}"],
                      [Fix("copy", cmd)])
        for sid, keys in self.legacy_gps_values().items():
            block("gps", "gps-legacy", "warn", f"{sid} has old per-stack position values on disk ({', '.join(keys)})",
                  ["    they are IGNORED — `lhpc gps` is authoritative for every stack"])

        # render() puts the install commands last; ok = no err (a required dep, critical disk, expired cert, firewall)
        return ActionResult(
            ok=not any(f.severity == "err" for f in found),
            # The GPS check opens a socket to a configured gpsd, so the summary says it.
            summary=("doctor: required dependencies missing; bounded checks only "
                     "(no init, no RF; contacts only a configured gpsd)." if required_missing
                     else "doctor: a filesystem is critically full; bounded checks only "
                          "(no init, no RF; contacts only a configured gpsd)." if disk_critical
                     else "doctor: the server certificate has expired; bounded checks only "
                          "(no init, no RF; contacts only a configured gpsd)." if cert_expired
                     else "doctor: the firewall must be re-applied after an update; bounded "
                          "checks only (no init, no RF; contacts only a configured gpsd)." if fw_note
                     else "doctor: bounded checks only "
                          "(no init, no RF; contacts only a configured gpsd)."),
            details=render(found, install_cmds), data=as_data(found, install_cmds),
            next_commands=["lhpc status", "lhpc status --versions"],
        )

    # ---- install / bootstrap ---------------------------------------------

    @invalidates_snapshot
    def bootstrap(self, apply: bool = False) -> ActionResult:
        from .install import PlanAction
        inst = self._installer()
        plan = inst.plan_bootstrap()
        # The console and `lhpc firewall` name `firewall-apply.sh` as the apply command, so bootstrap renders it.
        fw_path = self._fw_script_paths()["firewall-apply.sh"]
        fw_action = PlanAction("render", fw_path, "render the firewall operator scripts",
                               status="exists" if os.path.isfile(fw_path) else "planned")
        if not apply:
            plan.actions.append(fw_action)
            return self._plan_result(plan, applied=False, next_apply="lhpc bootstrap --yes")
        plan = inst.apply_bootstrap(plan)
        if fw_action.status == "planned":
            rendered = self.firewall_render()
            fw_action.status = "done" if rendered.ok else "failed"
            fw_action.detail = "" if rendered.ok else rendered.summary
        plan.actions.append(fw_action)
        return self._plan_result(plan, applied=True, next_apply=None)

    def _switch_records_missing(self, paths) -> list:
        """The source paths of the switch without a valid ownership record; with one left the switch has failed."""
        from . import source_registry
        return [p for p in sorted(set(paths))
                if source_registry.record_state(self._paths, p)[0] != "valid"]

    def _resolve_switch(self, *, ok: bool, created) -> list:
        """Finish a binary -> source switch; returns detail lines. `ok` (the whole switch succeeded): the retirement is
        final and the local backups go. Else the checkouts that the switch created are removed and the previous binary
        is restored from the transaction, without network."""
        if ok:
            if binary_install_mod.commit(self._paths):
                return []
            return ["  the retired artifact's backup could not be dropped — the next binary "
                    "operation resolves it"]
        # First the new checkouts go: the artifact's files can lie inside them, so a later removal would delete what the
        # restore put back.
        undone = self._undo_created_sources(created)
        rb_ok, rb_why = self.binary_recover()
        if not rb_ok:
            return [*undone, f"  INCOMPLETE: the binary install could NOT be restored ({rb_why})" " — the recovery evidence is kept; resolve state/binary by hand"]
        return [*undone, "  restored the binary install from disk — the source switch changed " "nothing"]

    def _preserve_replaced_source(self, txn: str, rel: str) -> str:
        """Move a checkout that the switch replaces, with its ownership record, into the switch transaction, from which
        `binary_recover()` restores both. Returns "" or a reason."""
        from . import source_registry
        try:
            binary_install_mod.displace_dir(self._paths, txn, rel)
            binary_install_mod.displace(
                self._paths, txn,
                [str(source_registry.record_path(self._paths, rel).relative_to(
                    self._paths.runtime_root))])
        except (binary_install_mod.BinaryInstallError, OSError, PathContainmentError,
                ValueError) as exc:
            return f"the existing {rel} checkout could not be set aside ({exc})"
        return ""

    def _undo_created_sources(self, created) -> list:
        """Remove the checkouts that the failed switch created, with their ownership records; also a new one at a path
        whose old checkout was set aside."""
        from . import source_fs, source_registry
        out = []
        for rel in sorted(set(created)):
            try:
                source_fs.rmtree_at(self._paths, self._paths.resolve_source(rel))
            except (OSError, PathContainmentError, ValueError) as exc:
                out.append(f"  INCOMPLETE: {rel} was created by this switch and could not be "
                           f"removed ({exc})")
                continue
            if not source_registry.remove_record(self._paths, rel):
                out.append(f"  INCOMPLETE: the ownership record this switch wrote for {rel} "
                           "could not be removed")
                continue
            out.append(f"  removed the {rel} checkout this switch created")
        return out

    def _note_recorded_selectors(self, res: ActionResult, stack_id: str | None,
                                 source: str) -> ActionResult:
        """Say which sources are there from another selector than `source`, and the command that switches them:
        `install` does not change a source that is already there."""
        if not res.ok:
            return res                  # its own remedy comes first
        from . import source_fs, source_registry
        seen, notes, cmds = set(), [], []
        for st in self.stacks():
            if stack_id and st.id != stack_id:
                continue
            for c in st.components:
                if c.source is None or c.source.path in seen:
                    continue
                seen.add(c.source.path)
                rec = source_registry.read_record(self._paths, c.source.path)
                if rec is None or rec.selector == source:
                    continue
                # A record without its checkout (removed by hand) describes nothing installed.
                try:
                    present = source_fs.leaf_kind(
                        self._paths, self._paths.resolve_source(c.source.path)) == "dir"
                except Exception:
                    present = False
                if not present:
                    continue
                at = f" (commit {rec.resolved_commit[:9]})" if rec.resolved_commit else ""
                notes.append(f"  [note] {c.id}: installed from '{rec.selector}'{at}; install does "
                             "not change an installed source")
                cmd = f"lhpc update {st.id} --source {source} --yes"
                if cmd not in cmds:
                    cmds.append(cmd)
        if not notes:
            return res
        notes.append("  switch it with: " + " ; ".join(cmds))
        return ActionResult(res.ok, res.summary, details=[*list(res.details), *notes],
                            next_commands=[*cmds, *res.next_commands], data=res.data)

    @invalidates_snapshot
    @instances.warns_unsupported
    def install(self, stack_id: str | None = None, apply: bool = False,
                source: str = "pinned", auto_install_ctx=None, on_admit=None,
                expect_pins: str | None = None, expect_heads: dict | None = None) -> ActionResult:
        if (_r := self._controller_refusal(stack_id)) is not None:
            return _r
        if source == version_pin.LANE and version_pin.is_downloaded(stack_id):      # what `update` does with it
            return version_pin.install_manual(self, stack_id, apply, on_admit, expect_pins)
        if stack_id and self.stack(stack_id) is None:
            if source == "manual" and self._with_source(stack_id):          # one part alone: what `update` does with it
                return self.update(stack_id, apply=apply, source=source, expect_pins=expect_pins, expect_heads=expect_heads)
            return self._unknown_stack(stack_id)
        # ---- CHANNEL dispatch (before any source planning) -------------------------------
        if manual_pin.channel(self, stack_id, source) == self.BINARY_CHANNEL:
            if not stack_id:
                return ActionResult(False, "The binary channel installs ONE stack at a time.",
                                    next_commands=["lhpc install <stack> --source binary"])
            return self.binary_install(stack_id, apply=apply, lane=source, expect_pins=expect_pins)
        numbers = version_pin.built_moves(self, stack_id or "", source, fresh=True, auto=auto_install_ctx is not None)
        return version_pin.with_app(self, numbers, apply, self._install_sources(
            stack_id, apply, source, auto_install_ctx, on_admit, expect_pins, numbers))

    def _install_sources(self, stack_id, apply, source, auto_install_ctx, on_admit, expect_pins, numbers) -> ActionResult:
        """`install` of an app that is built from its sources."""
        # A source install over a binary install retires the artifact, but only after the checks and plans below: a
        # refused install must leave the working binary.
        _retire_note = ""
        # Every receipt but an absent one: a superseded one still names files that LHPC owns.
        _retire_binary = bool(apply and stack_id
                              and self.binary_receipt_state(stack_id)[0] != "absent")
        if not self._paths.runtime_root_exists:
            return ActionResult(
                ok=False,
                summary="Runtime root is not bootstrapped yet.",
                details=[f"Run 'lhpc bootstrap' to create {self._paths.runtime_root}."],
                next_commands=["lhpc bootstrap"],
            )
        # One shared checkout has one remote: differing overrides refuse the install before anything changes.
        planned_paths = sorted({c.source.path for st in self.stacks()
                                if not stack_id or st.id == stack_id
                                for c in st.components if c.source})
        # With the channel: a retry without it could install from another one.
        retry = f"lhpc install {stack_id + ' ' if stack_id else ''}--source {source} --yes"
        conflicts = sorted({c for c in (self._shared_remote_conflict(p)
                                        for p in planned_paths) if c})
        if conflicts:
            return ActionResult(False, f"Refusing to install '{stack_id or 'all'}': "
                                "shared-source remote configuration is inconsistent.",
                                details=[*(f"  {c}" for c in conflicts),
                                         "  nothing to run here — the box's operator sets one remote for every component "
                                         "of that checkout ([remotes] in config/local.toml), then retries"],
                                next_commands=[retry])
        inst = self._installer()
        plan = inst.plan_install(stack_id)
        if not apply:
            res = update_plan.with_pins(self, stack_id, source, numbers, self._plan_result(plan, applied=False, next_apply=retry))
            if stack_id and self.on_binary_channel(stack_id):
                # The switch is a change even when every source exists: without it the CLI reports "Nothing to do" and
                # does not switch.
                _d = dict(res.data)
                _d["changes"] = int(_d.get("changes", 0)) + 1
                return ActionResult(
                    res.ok, res.summary,
                    details=[f"  [switch] retire the binary install of '{stack_id}' " "(its files are removed, then the sources are adopted)", *list(res.details)],
                    next_commands=res.next_commands, data=_d)
            return self._note_recorded_selectors(res, stack_id, source)
        from . import source_fs
        # One adoption per shared source group; incompatible resolutions refuse up front.
        install_items = [(st, c) for st in self.stacks()
                         if not stack_id or st.id == stack_id
                         for c in st.components if c.source]
        ctx_err = self._auto_install_ctx_error(auto_install_ctx,
                                       {c.source.path for _, c in install_items})
        if ctx_err:
            return ActionResult(False, f"Refusing to install '{stack_id or 'all'}': "
                                f"{ctx_err}",
                                details=["  nothing to run here — this is an lhpc defect (the auto-install "
                                         "run's lock context does not match), not a problem on the box; "
                                         "report it with this message"])
        groups, plan_conflicts = self._plan_source_groups(install_items, source)
        if changed := update_plan.install_refusal(self, inst.config, stack_id, source, numbers, retry, expect_pins):
            return changed
        if plan_conflicts:
            return ActionResult(False, f"Refusing to install '{stack_id or 'all'}': "
                                "incompatible source resolutions for a shared checkout.",
                                details=[*(f"  {c}" for c in plan_conflicts),
                                         "  install them with one selection"],
                                next_commands=[f"lhpc install {stack_id} --source pinned --yes"
                                               if stack_id else
                                               "lhpc install --source pinned --yes"])
        mutated_paths, extra_out = [], []
        # A detached web install records `running` (`on_admit`) only while it holds its source guard, and changes
        # nothing when `on_admit` refuses. So it adopts with `locked`, inside the guard, like an auto-install.
        _guard_paths = sorted({c.source.path for _, c in install_items if c.source})
        _locked_adopt = (auto_install_ctx is not None) or (on_admit is not None)
        # Task admission is held across the whole adoption; lock order: before the source guard.
        from . import reslock
        _adm_stack = contextlib.ExitStack()
        try:
            self._admit(_adm_stack, "install", stack_id or "")
        except AdmissionRefused as _a:
            _adm_stack.close()
            return admission_refusal(_a)
        except reslock.ResourceBusy as busy:
            _adm_stack.close()
            return ActionResult(False, busy.message("A task is starting right now — retry the install."), data={"contended": True},
                                next_commands=[f"lhpc install {stack_id + ' ' if stack_id else ''}--source {source} --yes"])
        # The adoption can replace the template in which the MeshCore identity still lives: copy it out first, but after
        # the refusals above, so that a refused install creates nothing.
        _id_err = self.meshcore_identity_guard([c for _s, c in install_items])
        if _id_err:
            _adm_stack.close()
            return ActionResult(False, f"Refusing to install '{stack_id or 'all'}': {_id_err}",
                                details=["  nothing to run here — the MeshCore identity "
                                         "could not be copied out of the source; the "
                                         "box's operator checks the file named above, "
                                         "then retries"])
        _guard = (self._source_operation_guard(_guard_paths, op="install")
                  if on_admit is not None else contextlib.nullcontext())
        _switch_txn = ""
        _sw_replace: set = set()          # checkouts the switch replaces
        # Source paths that this switch created from nothing: only these may a rollback remove.
        _switch_created: list = []
        if _retire_binary:
            # An existing checkout must be ours and clean, and is replaced when it is not at the commit of the requested
            # selector: else a "switch to dev" would leave a pinned tree. A refusal here leaves the artifact untouched.
            _sw_owned = (self.binary_receipt_state(stack_id)[1] or None)
            _sw_replace, _sw_refusals = self.switch_source_plan(
                groups, owned_files=(_sw_owned.files if _sw_owned else ()))
            if _sw_refusals:
                _adm_stack.close()
                return ActionResult(
                    False,
                    f"Refusing to switch '{stack_id}' to the {source} source channel: the "
                    "existing checkout(s) cannot be taken over.",
                    details=[f"  {r}" for r in _sw_refusals],
                    next_commands=[f"lhpc status {stack_id}"])
            # The artifact is moved aside into an open transaction, not deleted: if the adoption fails,
            # `binary_recover()` restores it from disk. A new download would need the network and a matching release.
            _switch_txn = secrets.token_hex(8)
            _old_raw, _bwhy = self._receipt_backup(stack_id)
            if _bwhy:
                _adm_stack.close()
                return ActionResult(False, f"Refusing to install '{stack_id}': {_bwhy}",
                                    details=[f"  nothing was changed: {stack_id} stays on the binary"],
                                    next_commands=[f"lhpc install {stack_id} --source {source} --yes"])
            try:
                binary_install_mod.open_txn(self._paths, stack_id, _switch_txn, old_receipt=_old_raw)
            except binary_install_mod.BinaryInstallError as _exc:
                _adm_stack.close()
                return ActionResult(False, f"Refusing to install '{stack_id}': {_exc.message}",
                                    details=["  nothing to run here — state/binary/"
                                             "install.journal.json could not be written "
                                             "(free space / permissions)"],
                                    next_commands=[f"lhpc install {stack_id} --source {source} "
                                                   "--yes"])
            _ret = self.binary_retire(stack_id, txn=_switch_txn)
            if not _ret.ok:
                self.binary_recover()               # nothing moved, or everything goes back
                _adm_stack.close()
                return _ret
            _retire_note = _ret.summary
        with _adm_stack, _guard:
            if on_admit is not None and not on_admit():
                if _retire_note:
                    self.binary_recover()      # restore the artifact
                return jobresult.superseded("Install superseded before it started — nothing was changed.")
            for path, comp, selector, resolved in groups:
                dest = self._paths.resolve_source(path)
                # Only a real directory counts as installed. Anything else goes to `adopt_source`, which installs it or
                # refuses.
                try:
                    # A directory that the switch replaces goes through the forced adoption below.
                    if _retire_binary and path in _sw_replace:
                        raise _SwitchReplace
                    if source_fs.leaf_kind(self._paths, dest) == "dir":
                        # Already installed: put the targeted components back into its ownership record, else the
                        # uninstall of another stack could remove a checkout that this one uses.
                        from . import source_registry as _sreg
                        state, rec, _w = _sreg.record_state(self._paths, path)
                        targeted = {c2.id for _, c2 in install_items
                                    if c2.source and c2.source.path == path}
                        if state == "valid" and not targeted <= set(rec.components):
                            if _sreg.update_components(self._paths, path,
                                                       set(rec.components) | targeted):
                                extra_out.append(f"  [re-joined] {path}: shared checkout now "
                                                 "serves this stack again")
                            else:
                                extra_out.append(f"  [warn] {path}: shared-consumer record "
                                                 "could not be updated — re-run install")
                        continue
                except _SwitchReplace:
                    pass                       # to the forced adoption below
                except PathContainmentError:
                    pass                       # an unsafe parent: adopt_source refuses
                if _retire_binary and path in _sw_replace:
                    # Keep the checkout that the switch replaces, with its ownership record, in the switch transaction:
                    # the adoption deletes the prior tree, and a later rollback needs both for the receipt to match
                    # again.
                    _err = self._preserve_replaced_source(_switch_txn, path)
                    if _err:
                        # First the checkouts of earlier groups, then the binary.
                        return ActionResult(
                            False, f"Refusing to switch '{stack_id}' to the {source} source "
                                   f"channel: {_err}",
                            details=[*self._resolve_switch(ok=False, created=_switch_created),
                                     "  fix the path named above, then run the install again"],
                            next_commands=[f"lhpc install {stack_id} --source {source} --yes"])
                _pre_absent = False
                if _retire_binary:
                    try:
                        _pre_absent = source_fs.leaf_kind(self._paths, dest) == "absent"
                    except PathContainmentError:
                        _pre_absent = False
                # Name the clone log: the adoption can take minutes and is silent without a terminal.
                if comp.source:
                    extra_out.append(f"  [log] {comp.id} -> tail -f "
                                     f"{self._paths.under('logs', f'adopt-{comp.id}.log')}")
                result = self._adopt_dev_fallback(
                    inst, comp, selector, resolved,
                    # A switch replaces a checkout at the wrong commit by the forced adoption that `lhpc update` uses.
                    force=bool(_retire_binary and path in _sw_replace),
                    locked=_locked_adopt)
                if result.status == "done":
                    mutated_paths.append(path)
                    if _pre_absent:
                        _switch_created.append(path)
                for a in plan.actions:
                    if a.target == str(dest):
                        a.status, a.detail = result.status, result.detail
                        a.provenance = result.provenance
            # Password authentication by default: the MeshCom secret and param exist before the caller builds the
            # firmware, which bakes the secret in. An existing secret is kept. Not after a failed adoption, as nothing
            # is built then.
            hmac_err = ""
            if not any(a.status == "failed" for a in plan.actions):
                for sid in {st.id for st, _ in install_items}:
                    if self.hmac_applies(sid):
                        hr = self.hmac_set_secret(sid, "enable")
                        if not hr.ok:
                            # A failed enable fails the install: the firmware would be built with an empty password.
                            hmac_err = f"{sid}: {self._hmac_redact(hr.summary)}"
                            break
            res = self._plan_result(plan, applied=True, next_apply=None)
            # The commit point of the switch: the retirement is final only when the sources are adopted, the ownership
            # records written and the MeshCom password enabled where it applies. Otherwise the binary comes back.
            _switch_note = []
            if _retire_note:
                _missing = self._switch_records_missing(mutated_paths)
                _switch_ok = bool(res.ok and not hmac_err and not _missing)
                _switch_note = self._resolve_switch(ok=_switch_ok, created=_switch_created)
                if not _switch_ok:
                    _why = ("the source install failed" if not res.ok else
                            f"the HMAC password could not be enabled ({hmac_err})" if hmac_err
                            else "the ownership record for "
                                 f"{', '.join(_missing)} is incomplete")
                    return ActionResult(
                        False,
                        f"Switch of '{stack_id}' to the {source} source channel FAILED — "
                        f"{_why}.",
                        details=[f"  {_retire_note}", *_switch_note, *list(res.details), *extra_out],
                        next_commands=[f"lhpc status {stack_id}"], data=res.data)
            if hmac_err:
                return ActionResult(False, res.summary + " — but the HMAC password could NOT be enabled "
                                    f"({hmac_err}); fix and re-run before starting the meshcom link.",
                                    details=_switch_note + list(res.details) + extra_out,
                                    next_commands=res.next_commands)
            if _retire_note:
                return ActionResult(res.ok, res.summary,
                                    details=[f"  {_retire_note}", *_switch_note, *list(res.details)],
                                    next_commands=(res.next_commands if res.ok else
                                                   [f"lhpc install {stack_id} --source pinned "
                                                    "--yes"]),
                                    data=res.data)
            return self._note_recorded_selectors(res, stack_id, source)

    def _plan_result(self, plan: Plan, *, applied: bool, next_apply: str | None) -> ActionResult:
        details = [
            f"  [{a.status}] {a.description}" + (f" — {a.detail}" if a.detail else "")
            for a in plan.actions
        ]
        failed = [a for a in plan.actions if a.status == "failed"]
        # The provenance of each activated source.
        provenance = {a.target: a.provenance for a in plan.actions if a.provenance}
        if applied:
            done = sum(1 for a in plan.actions if a.status == "done")
            summary = (f"{plan.title}: applied {done} action(s)."
                       if not failed else
                       f"{plan.title}: completed with {len(failed)} failure(s).")
            return ActionResult(ok=not failed, summary=summary, details=details,
                                next_commands=["lhpc status", "lhpc doctor"],
                                data={"provenance": provenance} if provenance else {})
        n = len(plan.changes)
        summary = f"{plan.title}: {n} change(s) planned (dry run)."
        return ActionResult(ok=True, summary=summary, details=details,
                            next_commands=[next_apply] if next_apply and n else [],
                            data={"changes": n})

    # ---- lifecycle operations: build/start/stop/logs/test ----------------

    def _meshcore_node_endpoints(self):
        """node_endpoints of every saved MeshCore instance (a whole node stop's check); None without any."""
        sid = _meshcore_mode.STACK_ID
        return self._request_memo(("meshcore-node-endpoints",), lambda: (
            instances.node_endpoints(self, i) if self.stack(sid) and (i := instances.saved_insts(self, sid)) else None))

    def _lifecycle(self) -> Lifecycle:
        return Lifecycle(
            self._paths, self.stacks(), self.config(), self._system,
            wrap_spawn=getattr(self._ext, "wrap_spawn", None) if self._ext else None,
            expected_endpoints=lambda comp: ((self._meshcore_node_endpoints() or [])   # a whole node stop
                                             if comp.id == _meshcore_mode.NODE_ID else comp.endpoints))

    def _resolve(self, target: str):
        """Resolve a target to an ordered list of (stack, component). A stack id
        expands to its runnable components in start order; a component id is one."""
        s = self.stack(target)
        if s is not None:
            runnable = [c for c in s.components if c.run_argv]
            runnable.sort(key=lambda c: (c.start_order is None, c.start_order or 0))
            return [(s, c) for c in runnable], None
        for st in self.stacks():
            c = st.component(target)
            if c is not None:
                return [(st, c)], None
        return [], f"Unknown stack or component '{target}'."

    DAEMON_ID = "loraham-daemon"
    # How long to wait for the CONF socket of an auto-started daemon, which brings the radio up asynchronously.
    DAEMON_VERIFY_TIMEOUT_S = 4.0
    DAEMON_VERIFY_POLL_S = 0.5
    # readiness="endpoint": how long to wait for the ready=true endpoints.
    ENDPOINT_VERIFY_TIMEOUT_S = 6.0
    ENDPOINT_VERIFY_POLL_S = 0.3

    def _component_index(self):
        return {c.id: (s, c) for s in self.stacks() for c in s.components}

    # -- A target is a stack id or a component id. For a component its stack gives the saved config and band, and only
    # the component gives editable fields and identity. --

    def _owner_stack(self, target: str):
        """The stack `target` is, or the one that owns the component `target`; None if unknown."""
        s = self.stack(target)
        if s is not None:
            return s
        hit = self._component_index().get(target)
        return hit[0] if hit else None

    def _owner_stack_id(self, target: str) -> str:
        s = self._owner_stack(target)
        return s.id if s is not None else target

    def _target_components(self, target: str) -> list:
        """The components whose params and identity a target shows: all of a stack, or the one component."""
        s = self.stack(target)
        if s is not None:
            return list(s.components)
        hit = self._component_index().get(target)
        return [hit[1]] if hit else []

    def _is_daemon_target(self, target: str) -> bool:
        """True when the daemon is the main of the target's stack: no identity and no param panel."""
        owner = self._owner_stack(target)
        return owner is not None and owner.main == self.DAEMON_ID

    def _run_order(self, target: str, inst=None):
        """The ordered (stack, component) list that brings `target` up, dependencies first: the stack's or component's
        own seeds and what they depend on. None for an unknown target."""
        idx = self._component_index()
        s = self.stack(target)
        if s is not None:
            # Optional components run only when they are admitted below, also as a dependency of another one.
            cfg = self._stack_config_cached(target, "", inst)
            # Only a tickable component (`optional_role`) counts its saved tick: a stale tick of a feed or fixture must
            # not add a position source that the GPS plan does not want.
            allowed_optional = {c.id for c in s.components if self._autostart_on(c, cfg)}
            if _reticulum_members.joining(self, inst):      # its node clients belong to the owner
                allowed_optional = set()
            # The GPS feed comes from the global GPS plan, not from a tick. Resolved here, before a lock is taken, so
            # that run order, claims and rendered config follow the same plan.
            allowed_optional |= self._gps_components_for(target, inst)          # by this instance's switch
            allowed_optional -= self._gps_components_excluded(target, inst)
            if s.id == _meshcore_mode.STACK_ID and not _meshcore_mode.clients_available(
                    self.meshcore_mode(inst)):                                    # this radio's own mode
                # Repeater only: there is no Companion on TCP 5000, so a saved webui or cli tick must not start a
                # client.
                allowed_optional -= set(_meshcore_mode.CLIENT_IDS)
            seeds = [c.id for c in s.components if not c.optional]
            if s.main and s.main not in seeds:
                seeds.append(s.main)
            seeds += list(allowed_optional)
        elif target in idx:
            seeds = [target]
            allowed_optional = {target}   # named directly, so it runs
            # A component that reads a position, started directly, runs under the same GPS plan as its stack: the feed
            # is not declared as a dependency. Not a feed or the fixture: both write the same endpoint, and an explicit
            # fixture run must stay possible.
            if target in self._gps_consumer_ids():
                _feeds = (self._gps_components_for(target, inst)
                          - self._gps_components_excluded(target, inst))
                allowed_optional |= _feeds
                seeds += sorted(_feeds)
        else:
            return None
        order, seen = [], set()
        rid = commands.own_rid(inst)

        def visit(cid: str):
            if cid in seen or cid not in idx:
                return
            stk, comp = idx[cid][0], instances.on_radio(self, idx[cid][1], rid)   # claims_if: this radio's transport
            if instances.keyed(comp):     # this instance's backend: claims, dependencies
                backends = {instances.backend_of(self, stk.id, comp, rid)}
                allowed_optional.update(instances.backend_extra(comp, backends))   # the optional ones too
                comp = instances.for_backend(comp, backends)
            idx[cid] = (stk, comp)
            if comp.optional and cid not in allowed_optional:
                return                    # a soft dependency that is not admitted
            seen.add(cid)
            for dep in comp.depends_on:
                visit(dep)
            order.append(cid)

        for sid in seeds:
            visit(sid)
        return [idx[cid] for cid in order]

    def _order_already_healthy(self, order, radio: str) -> bool:
        """`_all_components_healthy` on the current snapshot: the check of a Start and of the steps before it that a
        healthy no-op must not redo, so that both agree."""
        snap = self.build_snapshot()
        idx = snap.component_states()
        return self._all_components_healthy(order, idx, radio)

    def _all_components_healthy(self, order, st_index, radio: str, rid: str = "") -> bool:
        """True when every component that counts is healthy (the daemon on the bands it needs, the others running):
        a Start then does nothing. `rid`: the radio of an instance, whose daemon is the one it needs."""
        has_daemon = any(c.id == self.DAEMON_ID for _, c in order)
        # Without the bands that a running radio-direct stack owns, or the daemon would look unhealthy for them.
        need = self._daemon_arbitrated_bands(radio)[0] if has_daemon else []
        for _stack, comp in order:
            if comp.kind in (ComponentKind.LIBRARY, ComponentKind.FIRMWARE):
                continue
            # An interactive sidecar never runs under lhpc. Once its command was shown (the marker) it no longer stops
            # the no-op; before that a Start has to write the config and show the command, also when the daemon is up.
            if comp.interactive and comp.id != _stack.main:
                # The terminal fallback of a `gui_optional` main is not offered where that main works, so it has no
                # marker and does not count.
                _m = next((c for c in _stack.components if c.id == _stack.main), None)
                if (_m is not None and _m.gui_optional
                        and not self.gui_fallback_active(_stack)):
                    continue
                if self.interactive_shown(_stack.id):
                    continue
                return False
            if comp.gui_optional and (
                    any(getattr(r, "gui", False)
                        for r in self._lifecycle().missing_requirements(comp))
                    or (self.needs_display(comp) and not self.display_available())):
                continue
            if comp.id == self.DAEMON_ID:
                if not need or not all(self.daemon_view(b, rid).ready for b in need):
                    return False
                continue
            if st_index[comp.id].run_state != RunState.RUNNING:
                return False
            # RUNNING is a fact of the process, also of a foreign one of the same name: an endpoint readiness needs its
            # endpoints too.
            if str(getattr(comp, "readiness", "")) == "endpoint" and not all(
                    e.present for e in (st_index[comp.id].endpoints or ())):
                return False
        return True

    def _daemon_needs(self, order, band: str = ""):
        """(radio, tx) that the run order needs of the daemon; `band` overrides the bands of its clients. `tx` is None
        when no single value applies, both are None without the daemon in the order."""
        if not any(c.id == self.DAEMON_ID for _, c in order):
            return None, None
        if band in known_bands.ALL:
            bands = {band}
        else:
            bands = {c.band for _, c in order if self.DAEMON_ID in c.depends_on and c.band}
        txs = {c.requires_daemon_tx for _, c in order
               if self.DAEMON_ID in c.depends_on and c.requires_daemon_tx}
        # "" = no single band: the daemon serves all active ones, one process each.
        radio = "" if len(bands) != 1 else next(iter(bands))
        tx = next(iter(txs)) if len(txs) == 1 else None
        return radio, tx

    def _effective_band(self, stack_id: str, fallback: str = "") -> str:
        """The band a stack runs on (`launch_band`), or the one an interactive app was launched on, else `fallback`."""
        from . import interactive_markers
        return self.launch_band(stack_id, "") or interactive_markers.one_band(self.interactive_shown(stack_id)) or fallback

    def _dependents_of(self, target: str, bands=None) -> list[str]:
        """Stack ids of the stacks that depend on `target`, running or not: a cascade locks the
        stopped ones too, so none starts mid-cascade. With `bands`, a dependent that can run on
        none of them is left out."""
        order_ids = {c.id for _, c in (self._run_order(target) or [])}
        out = set()
        for s in (instances.stack_as(self, x, instances.live) for x in self.stacks()):
            if not any(d in order_ids for c in s.components for d in (c.depends_on or ())):
                continue
            can = {b for c in s.components for b in (c.bands or (c.band,)) if b}
            if bands and can and not (can & set(bands)):
                continue
            out.add(s.id)
        return sorted(out)

    # ---- unified action dispatch (used by the web control interface) -----

    # The actions of the web pages.
    WEB_ACTIONS = ("install", "update", "uninstall", "start", "stop", "restart",
                   "build", "test", "test-tx", "clean", "join")

    def hardware_setup(self) -> str:
        """The id of the configured radio hardware setup ('unset', 'loraham', 'uputronics', ...)."""
        return self.config().radio.hardware

    def hardware_configured(self) -> bool:
        """True once the hardware list has an enabled radio."""
        return bool(self.radio_bands())

    def hw_setups(self) -> list:
        """The hardware-setup catalog for the UI/CLI: [(id, label), …] in display order."""
        return [(sid, label) for sid, (label, _map) in HW_SETUPS.items()]

    def radio_bands(self) -> tuple:
        """The bands of the hardware list's enabled radios, ascending; () without a valid list. The list decides what
        lhpc shows, serves and starts."""
        from . import radios
        rows = radios.load(self._paths).radios
        return tuple(b for b in known_bands.ALL if any(r.enabled and r.band == b for r in rows))

    def band_active(self, band: str) -> bool:
        """True iff an enabled radio of the hardware list is on `band` (the SET/offer gate)."""
        return band in self.radio_bands()

    def _daemon_bands(self, radio: str = "") -> list:
        """The band(s) a daemon start serves: the requested one when a radio of the list is on it, else every band of
        the list."""
        have = list(self.radio_bands())
        return [radio] if radio in have else have

    SOURCE_CHOICES = _source_registry.SOURCE_LANES   # pinned = production-safe default
    # Not in SOURCE_CHOICES: a binary install has no ref to resolve, so `adopt_source` and the git planners must not see
    # it.
    BINARY_CHANNEL = "binary"
    CHANNEL_CHOICES = (*SOURCE_CHOICES, BINARY_CHANNEL)

    # ---- helpers ---------------------------------------------------------

    def _unknown_stack(self, stack_id: str) -> ActionResult:
        known = ", ".join(s.id for s in self.stacks())
        # A component id: say which stack owns it, as `install` takes a whole stack.
        owner = self.stack_of(stack_id)
        if owner and owner != stack_id:
            # updates on its own: a managed source or a downloaded release
            updatable = self.stack(owner).component(stack_id).source is not None or version_pin.is_numbered(stack_id)
            details, nxt = build_plan.component_pointers(owner, stack_id, updatable)
            return ActionResult(False, f"'{stack_id}' is a component of the '{owner}' stack, not a stack.",
                                details=details, next_commands=nxt)
        return ActionResult(
            ok=False,
            summary=f"Unknown stack '{stack_id}'.",
            details=[f"Known stacks: {known}"],
            next_commands=["lhpc list"],
        )


def _render_component(comp, status, src: str) -> list[str]:
    eff_band = status.band or comp.band       # runtime-actual band wins over the manifest default
    band = f"band {eff_band}" if eff_band else "band -"
    line = (
        f"  {comp.id:24s} {status.run_state.value:14s} "
        f"[{comp.kind.value}] {band}  tx {status.tx_state.value}  src {src}"
    )
    out = [line, *([f"        {note}"] if (note := component_note(status)) else [])]      # e.g. "no fix yet"
    for dep in status.dependencies:
        band_txt = f" on {dep.band} MHz" if dep.band else ""
        out.append(f"        depends on {dep.component_id}: {dep.run_state.value}{band_txt}")
    for obs in status.endpoints:
        out.append(f"        endpoint {obs.spec.address} {obs.spec.kind}: {obs.detail}")
    return out
