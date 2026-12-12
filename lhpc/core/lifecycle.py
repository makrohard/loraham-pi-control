"""Component lifecycle: build, start, stop, logs, host test, and a bounded TX test.

`lhpc` is not a permanent supervisor: `start` launches a component fully detached
(its own session via start_new_session, output redirected to a log) and returns,
recording the launch identity; state is later reconstructed by the probe layer,
never from a stale PID file. `stop` is record-driven and identity-verified — it
only ever SIGTERMs a process group whose full identity (pid, start time, pgid,
sid, executable, argv fingerprint) still matches an LHPC ownership record and that
is an LHPC-owned session leader, then waits for verified cessation.

TX safety: `test` runs RX-safe host tests by default. A TX-capable test is a
distinct, explicit path that returns a `TxTestPlan` (stack, band, parameters,
expected RF effect, dummy-load reminder); the adapter must confirm before
`run_daemon_tx_test` is called. The TX test sends exactly one bounded frame and
verifies it via the daemon's STATS counter — never a continuous transmission.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from time import CLOCK_BOOTTIME, clock_gettime

from . import (
    commands,
    procident,
    progress,
    radio_start,
    runtime_fs,
    spi_mode,
    validators,
)
from .config import Config
from .jobs import JobResult, JobState, run_job, tail_log
from .model import Component, Stack
from .outcomes import CompResult, Outcome
from .paths import PathContainmentError, Paths
from .probes import System
from .probes.process import matches as _matches
from .probes.process import probe_process

# The ONE exact content a completion marker may hold; `is_built()` accepts nothing else. A build stamps
# it only after EVERY step succeeds, and a rebuild invalidates it (fail-closed) before the first step.
BUILD_MARKER_TEXT = "lhpc build complete\n"
_BUILD_MARKER_MAX = 512                        # bounded marker read (text + consumed-source lines)
_BUILD_INPUTS_MAX = 4096                       # bounded sidecar read (declared inputs + asset digests)

# Surfaced when a groups grant is CONFIGURED (usermod done) but not yet EFFECTIVE in this process — the
# fix is a restart, not another usermod. Kept here so both dependency render sites use the one wording.
# Deliberately does NOT read as "missing": the grant IS made; only the running session must restart.
GROUP_RESTART_HINT = "granted — restart the session to apply"
# The copyable command that applies a restart-pending grant (re-derives the session's groups).
GROUP_RESTART_CMD = 'loginctl terminate-user "$USER"'
# Surfaced when the operator is NOT YET a member: grant it, then re-login. State-specific so it never
# co-appears with GROUP_RESTART_HINT (which would read as both "not granted" and "granted").
GROUP_MISSING_HINT = "not a member — grant it, then log out/in or reboot to apply"
# Surfaced for a GUI-ONLY dependency the headless-safe bootstrap deliberately did not install. ONE
# wording, reused by the start gate, the dependency views, explain, auto-install and direct build, so
# the operator reads the same sentence wherever the situation surfaces. It is NOT a defect report: a
# headless box is working as designed; it simply cannot run that component.
GUI_MISSING_HINT = ("GUI dependencies not installed — headless-safe default; on a machine with a "
                    "display, run sudo bash bootstrap-deps.sh --spi-mode <mode> --with-gui")


def module_present(name: str) -> bool:
    """Is a TOP-LEVEL python module importable? Uses `importlib.util.find_spec`, which LOCATES
    without importing — so this stays side-effect free and cheap enough for the read-only dependency
    and status paths that call it on every render. Never a subprocess.

    Manifest validation restricts `module` to a top-level name precisely because find_spec on a
    DOTTED name imports the parent package. Any exception (find_spec raises ModuleNotFoundError for a
    missing parent, ValueError for a malformed spec, and ImportError from a broken module's own
    import machinery) is treated as absent — fail-closed, never a traceback into a GET."""
    import importlib.util
    if not name:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def req_remediation(req, pending: bool) -> str:
    """One-line remediation for a (missing) Requirement — shared by the START gate and the dependency
    render sites. Owns the state framing so callers do NOT prefix "missing " (that would contradict a
    granted-but-pending grant). A groups grant that is merely restart-PENDING advises a RESTART (re-running
    `usermod` would NOT help); everything else reads "missing <label>" plus its grant/install command."""
    label = req.cmd or req.note or req.check_file or ""
    if req.groups and pending:
        return f"{label} — {GROUP_RESTART_HINT}: {GROUP_RESTART_CMD}"
    if req.absent_file:
        # INVERSE requirement: the problem is that a conflicting service is PRESENT, so never say
        # "missing" — state the conflict and the copyable command that clears it.
        return (req.note or "a conflicting service is enabled/active") \
            + (f" ({req.install})" if req.install else "")
    if getattr(req, "gui", False):
        # A GUI-only dep is opt-in by design, so it never reads as a plain "missing" defect.
        return f"{label} — {GUI_MISSING_HINT}"
    return f"missing {label}" + (f" ({req.install})" if req.install else "")


@dataclass
class StartLaunch:
    """Result of the RAW launch only: did the shell-free Popen + identity observation
    succeed. This is an INPUT to the typed lifecycle decision — it does NOT decide
    top-level success. The authoritative outcome is the `CompResult` the service layer
    builds from this plus readiness + required-post-start, aggregated into
    `ActionResult.results`. (See §8: one typed result decides success.)"""

    ok: bool
    log_path: str
    detail: str = ""
    # True when the launch could not be owned AND the residual process could not be
    # proven ceased — the service layer maps this to a typed UNVERIFIED (not FAILED).
    unverified: bool = False


@dataclass
class PostStartSchedule:
    """Result of SCHEDULING an OPTIONAL (detached) post-start. An ordinary transport failure
    (render / launcher write / log+dir setup / spawn / runtime containment) is NON-gating and
    reported via `detail`. `unverified=True` marks a lifecycle-INTEGRITY failure — a spawned runner
    we could neither own nor prove stopped — which DOES gate the main VERIFIED result."""

    ok: bool
    detail: str = ""
    unverified: bool = False
    # Runner log path when scheduling succeeded — lets the caller announce a tail-able
    # file for the (possibly minutes-long) detached retry window.
    log_path: str = ""


@dataclass
class TxTestPlan:
    stack: str
    component: str
    band: str
    parameters: str
    payload: str
    expected: str = "one LoRa frame transmitted into the connected dummy load"


# ONE conservative outer bound for a synchronous required post-start run. The inner executor is
# already bounded — finite retry counts, bounded socket operations, bounded tcp_wait, a 120 s cap
# per exec — so this only has to be comfortably larger than the longest supported declared
# sequence: MeshCom's firmware-boot wait (1300 s) plus its callsign schedule's end (934 s) plus one attempt (~64 s),
# then its TX power schedule's end (934 s) plus one attempt = 3296 s, when a console never answers (B2a; RADIO-POWER
# item 4: the power step keeps the full window, as the callsign's flash rewrite or a guest reboot can fall into it).
# Its "provisioning verified" wait shares the boot wait's clock (`shares_clock`): on a provisioning start both
# end by the harness's one deadline (run.sh:243, :274), on a normal restart the marker is there at once, so the two
# count once (MESHCOM-VERIFY). A per-manifest calculator was tried and removed: it was a second, disagreeing model of
# the executor's timing.
REQUIRED_POST_TIMEOUT_S = 3600.0
# The longest one log_wait may wait (MeshCom's firmware boot, 1300 s); kept apart from the outer bound above, so a
# longer sequence widens no single wait.
LOG_WAIT_MAX_S = 2400.0


@dataclass
class TxTestResult:
    ok: bool
    band: str
    txok_before: int | None
    txok_after: int | None
    detail: str
    evidence: dict = field(default_factory=dict)


def current_boot_id() -> str:
    """The kernel's per-boot UUID (/proc/sys/kernel/random/boot_id); "" when unreadable.
    THE shared definition of "this boot" — ownership records stamp it, cessation/verification
    compare against it, and the boot-restore driver gates on it. An empty value must always be
    treated as "cannot prove" (conservative), never as a wildcard match."""
    # Advanced override for sandboxes/simulators: $LHPC_BOOT_ID_FILE names a file whose
    # contents stand in for the kernel boot id (so a simulated reboot can advance "this
    # boot" for every reader). Unset (production, always) -> the raw read below,
    # byte-identical; a set-but-missing file also falls back (a provable boot id).
    boot_file = os.environ.get("LHPC_BOOT_ID_FILE")
    if boot_file:
        try:
            with open(boot_file, "rb") as fh:
                return fh.read(64).decode("ascii", errors="replace").strip()
        except OSError:
            pass
    try:
        with open("/proc/sys/kernel/random/boot_id", "rb") as fh:
            return fh.read(64).decode("ascii", errors="replace").strip()
    except OSError:
        return ""


# The Debian multiarch triple, architecture-constant — computed once (a require path
# with {multiarch} resolves to the aarch64 literal on the Pi, truthfully elsewhere).
_MULTIARCH = {"aarch64": "aarch64-linux-gnu", "arm64": "aarch64-linux-gnu",
              "x86_64": "x86_64-linux-gnu"}.get(platform.machine().lower(),
                                                "aarch64-linux-gnu")


class Lifecycle:
    # TX test: poll TXOK for up to TX_TEST_POLLS * TX_TEST_POLL_S seconds (CAD/LBT
    # can delay a frame on a busy channel before it actually transmits).
    TX_TEST_POLLS = 12
    TX_TEST_POLL_S = 0.5
    # Bounded wait to OBSERVE the launched process's real identity before recording
    # ownership (the direct-exec Popen IS the target, but /proc may lag a moment).
    OBSERVE_TIMEOUT_S = 1.5
    OBSERVE_POLL_S = 0.05

    def __init__(self, paths: Paths, stacks: tuple[Stack, ...], config: Config,
                 system: System, spawn=None, wrap_spawn=None, expected_endpoints=None) -> None:
        self.paths = paths
        self.stacks = stacks
        self.config = config
        self.system = system
        # Default spawn opens the start log through the anchored runtime-FS API; tests
        # inject their own `spawn` (the seam is preserved). A provider's `wrap_spawn` wraps
        # that default (the one call that bypasses the command runner); production passes none.
        self._spawn = spawn if spawn is not None else (
            wrap_spawn(self._real_spawn) if wrap_spawn is not None else self._real_spawn)
        # Which of a component's DECLARED endpoints exist for the launch being stopped — the
        # controller narrows the MeshCore node's set by its running mode (services._lifecycle),
        # so a never-opened port cannot keep a stop from verifying. Default: all of them.
        self.expected_endpoints = expected_endpoints or (lambda comp: list(comp.endpoints))

    def _real_spawn(self, argv: list[str], log_path: Path,
                    cwd: str | None = None, env: dict | None = None) -> int | None:
        """Launch a process fully detached (own session) with NO shell, returning its PID.
        The start log is opened APPEND through `runtime_fs.open_log_append` — descriptor-
        anchored, O_NOFOLLOW — so output can never be redirected through a swapped
        symlink/parent out of the runtime root. No shell; the controller starts and returns."""
        log = runtime_fs.open_log_append(self.paths, log_path)
        try:
            proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True,
                                    cwd=cwd, env=env)
            return proc.pid
        finally:
            log.close()

    def _spawn_post_runner(self, argv: list[str], log_path: Path) -> tuple[int, int]:
        """Spawn a detached post-start runner behind an ARM GATE, NO shell: it inherits a pipe on
        stdin and does NO post-step side effect until the controller writes the arm byte (only after
        its ownership record is durable). Returns (pid, arm_write_fd) — the caller MUST write b'1' to
        arm, or close the fd to leave it UNARMED (the runner then exits without any post step)."""
        r, w = os.pipe()
        try:
            log = runtime_fs.open_log_append(self.paths, log_path)
            try:
                proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=r,
                                        start_new_session=True)
            finally:
                log.close()
        except BaseException:
            os.close(w)
            raise
        finally:
            os.close(r)                    # parent keeps ONLY the arm (write) end
        return proc.pid, w

    def _arm(self, fd: int) -> bool:
        """Release the runner's arm gate with EXACTLY one byte. True ONLY on a complete 1-byte
        write; a short/zero write returns False and is never treated as armed."""
        return os.write(fd, b"1") == 1

    # -- locations ---------------------------------------------------------

    def _resolve_req_path(self, path: str) -> str:
        """Resolve a requirement's file path: substitute `{runtime}` (the runtime root) so a require can
        verify a MANAGED in-root artifact (`{runtime}/build/tool-cache/...`, `{runtime}/build/tools/...`)
        and `{multiarch}` (the Debian multiarch triple, so a shared-library require is truthful on any
        architecture — on the Pi it resolves to exactly the old aarch64 literal), then expanduser for a
        per-user tool path (`~/.espressif`). Best-effort — an unset HOME leaves `~` literal, and the PATH
        `cmd` probe stays a reliable escape hatch/operator override."""
        return os.path.expanduser(path.replace("{runtime}", str(self.paths.runtime_root))
                                  .replace("{multiarch}", _MULTIARCH))

    def missing_requirements(self, comp: Component) -> list:
        """Component dependencies not satisfied: a `cmd` neither on PATH nor in the sbin dirs and no `check_file` present, a python `module` that does not import, unix `groups` (those the system has) not effective for this process, or an `absent_file` that exists."""
        missing = []
        for req in comp.requires:
            if req.groups:
                # RUN-TIME capability: the CHILD we would spawn must be in ALL listed unix groups
                # (rootless device access). Gate on EFFECTIVE groups — what that child actually
                # inherits — so a grant that is configured but not yet effective (restart pending)
                # stays blocked (fail-closed), never spawning a child that dies on a raw permission
                # error. Read through the injectable seam so tests drive it with FakeSystem. A group the
                # system does not have (a PC has no spi/gpio) is no requirement; an existing one still is.
                if not self.present_groups(req) <= self.system.fs.effective_groups():
                    missing.append(req)
                continue
            if req.absent_file:
                # INVERSE run-time requirement: the named file (a systemd wants-symlink of a conflicting
                # root service) must NOT exist. Present => the service is enabled and will seize the shared
                # radio => unsatisfied, so START is blocked (fail-closed). expanduser for symmetry.
                if self.system.fs.exists(self._resolve_req_path(req.absent_file)):
                    missing.append(req)
                continue
            if req.module:
                # In-process import PROBE (find_spec, no subprocess) — used for a toolkit that ships
                # as a python module rather than a header/binary (e.g. gi from python3-gi).
                if not module_present(req.module):
                    missing.append(req)
                continue
            if req.check_file or req.cmd:
                # Satisfied if EITHER resolves: the binary is on PATH (`cmd`), OR the file exists
                # (`check_file`, expanduser'd for a per-user tool path like the Espressif qemu under
                # ~/.espressif). This mirrors a tool whose launcher resolves PATH > a fixed path (e.g.
                # meshcom run.sh: --qemu > PATH > ~/.espressif), so a copy on PATH counts even when the
                # fixed path is absent (and vice-versa). A require with only one of the two keys behaves
                # exactly as before. expanduser is best-effort: a wrong/unset HOME just falls back to the
                # PATH probe, so a PATH install is always a reliable escape hatch.
                # PATH, plus the sbin dirs explicitly. A DAEMON installs to /usr/sbin (gpsd does),
                # which is not on a non-root user's PATH and is absent from a systemd user unit's
                # PATH entirely. Probing the standard sbin locations
                # is what "is this tool present" honestly means for a system daemon.
                on_path = bool(req.cmd) and (
                    shutil.which(req.cmd) is not None
                    or shutil.which(req.cmd, path="/usr/local/sbin:/usr/sbin:/sbin") is not None)
                at_file = bool(req.check_file) and self.system.fs.exists(self._resolve_req_path(req.check_file))
                if not (on_path or at_file):
                    missing.append(req)
                continue
        return missing

    def group_grant_pending(self, req) -> bool:
        """A groups Requirement whose grant is CONFIGURED (present in the group database, e.g. after
        `usermod -aG`) but not yet EFFECTIVE in this process (restart/reboot pending). Such a req is
        still 'missing' for the START gate above (fail-closed), but the fix is a restart — NOT another
        usermod — so the render sites swap the grant command for GROUP_RESTART_HINT. False for a
        non-group req or a genuinely-ungranted one. Only the groups the system has count (present_groups)."""
        g = self.present_groups(req)
        return bool(g) and g <= self.system.fs.configured_groups() \
            and not g <= self.system.fs.effective_groups()

    def present_groups(self, req) -> set:
        """The groups of a groups Requirement this system has: a group it does not have (a PC has no spi/gpio) is no
        requirement; an existing one still is."""
        return {g for g in req.groups if self.system.fs.group_exists(g)}

    def source_dir(self, comp: Component) -> Path:
        return self.paths.resolve_source(comp.source.path) if comp.source else self.paths.runtime_root

    def logs_dir(self) -> Path:
        return self.paths.under("logs")

    # -- build / start / stop / logs --------------------------------------

    def _invalidate_build_marker(self, marker: Path) -> str | None:
        """Remove a stale completion marker FAIL-CLOSED before a rebuild. Returns None on success (a
        MISSING marker is the only ignored condition — it is already "not built"), else an error string.
        A present marker must be a SAFE REGULAR FILE we can remove; a symlink, directory, FIFO/device,
        oversize/malformed content, a permission failure, or a containment/escape error all fail closed
        (the caller turns this into a typed build failure BEFORE any step runs). Uses the descriptor-
        anchored O_NOFOLLOW runtime-fs primitives — no check-then-act, no symlink follow."""
        try:
            runtime_fs.read_text_regular(self.paths, marker, max_bytes=_BUILD_MARKER_MAX)
        except FileNotFoundError:
            return None                          # absent (or absent parent) -> nothing to invalidate
        except (OSError, PathContainmentError) as exc:
            return f"stale build marker is not a safe regular file ({exc})"
        try:
            runtime_fs.unlink(self.paths, marker)   # safe no-follow removal of the regular file
        except (OSError, PathContainmentError) as exc:
            return f"could not remove the stale build marker ({exc})"
        return None

    def build(self, comp: Component, timeout: float | None = None,
              log_base: str | None = None, redactor=None, should_cancel=None,
              on_log_open=None, marker_extra: str = "", inputs=None, rev=None) -> JobResult:
        """Run a component's typed build steps (structured argv, shell=False). Each
        step may carry env and a `{pkgconfig:NAME}` token (resolved via pkg-config).

        `log_base` overrides the default `build-<comp.id>` job/log name — the auto-install driver
        passes a RUN-SPECIFIC base so a run's build log can never collide with a prior
        run's. Multi-step components append `-<i>` to whichever base is used.

        Limits (`progress.build_limits`, the rule every build path shares): a step ends after
        `LHPC_BUILD_STALL_S` (600 s) without activity, or past its ceiling — explicit `timeout` arg >
        `LHPC_BUILD_STEP_TIMEOUT_S` > max(manifest `build_timeout`, 24 h runaway guard). A malformed
        value is a typed FAILED before any step. A component that declares a `build_marker` gets it
        REMOVED before the first step and WRITTEN only after the LAST step succeeds, so a build killed
        mid-way (e.g. a half-populated venv) can never read "built" — the marker is `is_built`'s gate."""
        base = log_base or f"build-{comp.id}"
        try:
            stall_s, eff_timeout = progress.build_limits(comp.build_timeout, os.environ, timeout)
        except ValueError as exc:
            return JobResult(name=base, state=JobState.FAILED, returncode=1, log_path="",
                             tail=[f"BLOCKED: invalid build time limit ({exc}) — refusing to build"])
        src, runtime = str(self.source_dir(comp)), str(self.paths.runtime_root)
        # A re-build must NEVER inherit a prior run's completion marker: invalidate it up front, FAIL
        # CLOSED. A surviving marker (permission error, unsafe symlink/dir/FIFO, containment error) would
        # falsely read "built"; refuse the build TYPED BEFORE executing any step or touching artifacts.
        marker = (self.source_dir(comp) / comp.build_marker) if comp.build_marker else None
        if marker is not None:
            err = self._invalidate_build_marker(marker)
            if err is not None:
                return JobResult(name=base, state=JobState.FAILED, returncode=1, log_path="",
                                 tail=[f"BLOCKED: {err} — refusing to build (a surviving marker would "
                                       "falsely read 'built')"])
        steps = comp.build_steps
        last: JobResult | None = None
        for i, step in enumerate(steps):
            try:
                argv = commands.build_step_argv(step, self.system.runner, runtime, src)
                env = commands.build_env(tuple((step.get("env") or {}).items()), runtime, src)
                # Optional quiet-step preamble ({runtime}/{source} substituted like argv/env);
                # a bad placeholder is the same typed FAILED as a bad argv token.
                ann = (commands._paths_subst(str(step["announce"]), runtime, src, "")
                       if step.get("announce") else None)
            except commands.CommandError as exc:
                return JobResult(name=base, state=JobState.FAILED,
                                 returncode=1, log_path="", tail=[str(exc)])
            name = base + (f"-{i}" if len(steps) > 1 else "")
            last = run_job(self.system.runner, name=name, argv=argv, cwd=src, paths=self.paths,
                           env=(env or None), logs_dir=self.logs_dir(), timeout=eff_timeout,
                           redactor=redactor, should_cancel=should_cancel, on_log_open=on_log_open,
                           announce=ann, low_priority=True, stall_s=stall_s)
            if not last.ok:
                return last
        if last is None:        # nothing to build
            return JobResult(name=base, state=JobState.SUCCEEDED,
                             returncode=0, log_path="", tail=["(no build steps)"])
        # ALL steps succeeded -> stamp the completion marker (fail the build if it can't be written,
        # so is_built never reads "built" off an unstamped tree).
        if marker is not None:
            try:
                # `marker_extra` (caller-computed consumed-source SHAs) makes the marker
                # provenance-bearing: is_built() recomputes the expected text, so a marker
                # written against older sources reads NOT built after either source moves.
                # `inputs` is written BESIDE it, and only where the manifest records any: older
                # controllers compare the marker byte for byte and must keep seeing what they
                # always saw. Written BEFORE the marker, so a crash in between leaves the
                # component NOT built rather than built-and-unrecorded.
                if inputs is not None:
                    runtime_fs.atomic_write(self.paths, inputs[0], inputs[1], 0o644)
                # `rev` (path, text): a binary-capable component's own source revision, beside
                # the marker so the marker an artifact ships stays the static text.
                if rev is not None:
                    runtime_fs.atomic_write(self.paths, rev[0], rev[1], 0o644)
                runtime_fs.atomic_write(self.paths, marker,
                                        BUILD_MARKER_TEXT + marker_extra, 0o644)
            except (OSError, PathContainmentError) as exc:
                # NOT the last successful step's log. Every command succeeded; what failed is a
                # local write. The release lane decides attribution from exactly this identity —
                # a failure naming a step the recipe declares its own becomes an upstream
                # regression — so reusing that log here would let a full disk freeze pins that
                # built perfectly. Emptying it makes the typed line unattributable by
                # construction; the build log stays named in the tail, where diagnostics belong.
                return JobResult(name=base, state=JobState.FAILED, returncode=1,
                                 log_path="",
                                 tail=(list(last.tail) if last.tail else [])
                                 + [f"build succeeded but the completion marker could not be "
                                    f"written ({exc}) — treating as NOT built",
                                    f"every build step succeeded; their log is {last.log_path}"])
        return last


    @staticmethod
    def spi_running_warnings(order) -> list[str]:
        """For the components a start finds running and leaves as they are (no launch, so the gate
        below is not reached): one `[warning]` per SPI bus user among them while config.txt and the
        booted kernel disagree, since its next start is refused until a reboot. Nothing is stopped."""
        why = (spi_mode.refusal(spi_mode.boot_mode(spi_mode.read_config_txt()), spi_mode.live_mode())
               if any(spi_mode.drives_spi(c) for _s, c in order) else "")
        return [f"  [warning] {c.id}: running, but its next start is refused: {why}"
                for _s, c in order if why and spi_mode.drives_spi(c)]

    def start(self, stack: Stack, comp: Component, params: dict | None = None,
              band: str = "", *, requested_target: str = "",
              start_scope: str = "", inst: commands.Instance = commands.TEMPLATE,
              daemon: dict | None = None) -> StartLaunch:
        """Launch a component detached with NO shell: typed pre-steps run in Python,
        then the target is exec'd directly via Popen(shell=False, cwd, env). The real
        process identity is observed before ownership is recorded (no shell-to-exec
        race). A component with no structured `run_argv` cannot be started."""
        # Log-path resolution AND directory setup are INSIDE the typed boundary: a
        # symlinked/non-directory `logs/` makes `under()`/`ensure_dir` raise
        # PathContainmentError, which must become a typed StartLaunch failure, never an
        # exception leaked to the service/web layer.
        try:
            # BAND-SCOPED log: the daemon runs one instance PER BAND simultaneously, and they must
            # not append to one shared file (it mixes bands and doubles the volume the RX/TX feed
            # has to scan). `band` is "" for band-agnostic components -> the plain name.
            log = self.logs_dir() / radio_start.start_log_name(comp.id, band, inst.rid)        # item 16: by radio
            runtime_fs.ensure_dir(self.paths, self.logs_dir())
        except (OSError, PathContainmentError) as exc:
            return StartLaunch(False, "", f"runtime log setup failed: {exc}")
        src = str(self.source_dir(comp))
        runtime = str(self.paths.runtime_root)
        if not comp.run_argv:
            return StartLaunch(False, str(log), "no structured run command (run_argv)")
        # SPI bus users start only when config.txt and the booted kernel agree on the chip-select
        # mode, and only in one of the two supported ones (spi_mode).
        if spi_mode.drives_spi(comp):
            live = spi_mode.live_mode()
            why = spi_mode.refusal(spi_mode.boot_mode(spi_mode.read_config_txt()), live)
            if not why and live == spi_mode.KERNEL:
                why = spi_mode.provenance_refusal(self.paths, stack, comp, self.source_dir)
            if why:
                return StartLaunch(False, str(log), why)
        op = self.config.operator
        try:
            # `inst`: the instance's radio (stage L5: a daemon client's sockets are its radio's, W3)
            commands.run_pre_steps(comp.pre_steps, runtime, src, band, inst=inst)
            argv = commands.expand_argv(comp.run_argv, comp, params, op, runtime, src, band, inst=inst, daemon=daemon)
            extra = commands.build_env(comp.run_env, runtime, src, band, inst=inst)
            cwd = commands._paths_subst(comp.run_cwd, runtime, src, band, inst=inst) if comp.run_cwd else src
        except (commands.CommandError, validators.ValidationError) as exc:
            return StartLaunch(False, str(log), f"invalid configuration: {exc}")
        env = {**os.environ, **(extra or {})}
        # A GPS-bridge feed re-resolves `[gps]` in its OWN process. Under `auto` that re-probes
        # live /proc state, so a gpsd stopping between OUR resolution (which admitted this feed)
        # and the bridge's would make the bridge exit EXIT_CONFIG and fail the stack start — a
        # refusal `auto` promises never to produce. Hand the bridge OUR frozen verdict instead
        # (a bare "gpsd"/"off", never a host or port — the bridge still derives every endpoint
        # from code and `[gps]` itself).
        if "_gps-bridge" in comp.run_argv and getattr(self.config.gps, "source", "") == "auto":
            from .gps import AUTO_ENV
            env[AUTO_ENV] = "gpsd" if self.config.gps.auto_listening else "off"
        # Guarantee the standard system dirs on the run PATH. A non-login ssh env, or a systemd unit
        # without an explicit PATH, can omit /usr/sbin — where ldconfig/iw live — which breaks a run
        # script that legitimately probes them (meshcom's run.sh runs `ldconfig -p` to
        # check libslirp and falsely reported it MISSING because ldconfig was off-PATH). Appended, so
        # an inherited tool still wins by order.
        _pp = [p for p in (env.get("PATH") or "").split(os.pathsep) if p]
        for _d in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
            if _d not in _pp:
                _pp.append(_d)
        env["PATH"] = os.pathsep.join(_pp)
        # PREFLIGHT: cancel/clean any stale post-start runner bound to a PRIOR launch of this
        # component+band BEFORE launching a new one (clean verified-ceased records, cancel live
        # stale runners). A runner that can't be verified stopped BLOCKS the new launch with typed
        # evidence — a stale runner must never survive into the new launch.
        pre_notes, pre_unverified = self._cancel_post_runners(comp, band, rid=inst.rid or None)
        if pre_unverified:
            return StartLaunch(False, str(log),
                               "a prior post-start runner could not be verified stopped — resolve "
                               "it before starting (" + "; ".join(pre_notes) + ")")
        # Cap the start log now, while no component process holds it.
        self._cap_start_log(log)
        try:
            # The default spawn opens the start log via the anchored runtime_fs; a
            # symlinked log leaf/parent raises PathContainmentError, also typed here.
            pid = self._spawn(argv, log, cwd=cwd, env=env)
        except (OSError, PathContainmentError) as exc:
            return StartLaunch(False, str(log), str(exc))
        status = self._observe_and_record(stack, comp, pid, band, argv,
                                          requested_target=requested_target,
                                          start_scope=start_scope, rid=inst.rid, bases=inst.bases)
        if status == "ok":
            return StartLaunch(True, str(log))
        # Not owned. Distinguish a clean failure (residual verified gone) from an
        # UNVERIFIED leak (residual could not be proven ceased — no SIGKILL).
        if status == "unverified":
            return StartLaunch(False, str(log),
                               "ownership could not be recorded and the residual process "
                               "could NOT be proven ceased (no SIGKILL) — UNVERIFIED",
                               unverified=True)
        return StartLaunch(False, str(log),
                           "launch could not be owned — residual process terminated")

    def _observe_and_record(self, stack: Stack, comp: Component, pid: int | None,
                            band: str, intended_argv: list[str], *,
                            requested_target: str = "", start_scope: str = "", rid: str = "", bases=None) -> str:
        """Observe the launched pid's identity then persist ownership. Returns:
          * "ok"         — identity observed AND a durable ownership record persisted;
          * "ceased"     — could not be owned, but the residual process is verified gone;
          * "unverified" — could not be owned AND the residual process could NOT be
                           proven ceased (a leaked process — typed UNVERIFIED upstream).
        With OBSERVE_TIMEOUT_S=0 (tests) it records directly."""
        # the instance's radio (L5; no slot, K4b) and the ports it launched on (G2-UIU3-R3: its saved bases, {} = the
        # defaults), so a listener left on an earlier saved port is still its own (instances.launched_insts)
        from . import instances
        extra = {"rid": rid, "bases": {str(k): int(v) for k, v in (bases or {}).items()}} if rid else None
        if extra and instances.fixed_ports_only(stack):     # a one-node stack's start is its node's owner (plan reti §1d)
            extra[instances.NODE_OWNER] = True
        if self.OBSERVE_TIMEOUT_S <= 0:
            # Capture a COMPLETE identity first and pass it to both record and cleanup,
            # so the zero-observation path follows the SAME no-signal-without-identity
            # rule as the normal path.
            ident = self._capture_identity(pid)
            if self.record_launch(stack, comp, pid, band, ident=ident, extra=extra,
                                  requested_target=requested_target,
                                  start_scope=start_scope):
                return "ok"
            return "ceased" if self._terminate_unobserved(pid, ident) else "unverified"
        if not pid:
            return "ceased"
        # Capture the spawned process's COMPLETE identity as early as possible (retrying
        # past a transient empty exec/cmdline), so a later cleanup can prove it is STILL
        # the same process (full identity match, not session leadership alone).
        launch_ident = self._capture_identity(pid)
        waited = 0.0
        while waited < self.OBSERVE_TIMEOUT_S:
            if not self._proc_alive(pid):
                return "ceased"             # died on its own before we could observe
            try:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                cmd = b""
            if self._argv_confirms(cmd, intended_argv):
                # Capture ONE complete identity at the moment command identity is
                # verified, and persist exactly that — no re-read/substitution.
                obs_ident = self._capture_identity(pid)
                # PID-REUSE guard: the observed identity must be the SAME process we
                # spawned. If we captured a complete launch identity and the observed
                # start time differs, this PID exited and was reused between spawn and
                # now — never record ownership of a reused PID; report unverified.
                if (self._identity_complete(launch_ident) and obs_ident is not None
                        and str(obs_ident.get("starttime")) != str(launch_ident.get("starttime"))):
                    return "unverified"
                if self.record_launch(stack, comp, pid, band, ident=obs_ident, extra=extra,
                                      requested_target=requested_target,
                                      start_scope=start_scope):
                    return "ok"
                # Identity observed but ownership could NOT be persisted -> never claim
                # the launch; terminate the verified-owned session.
                return "ceased" if self._terminate_unobserved(pid, obs_ident or launch_ident) else "unverified"
            time.sleep(self.OBSERVE_POLL_S)
            waited += self.OBSERVE_POLL_S
        # Could not confirm identity within the bound — terminate; result depends on
        # whether cessation is actually verified.
        return "ceased" if self._terminate_unobserved(pid, launch_ident) else "unverified"

    @staticmethod
    def _argv_confirms(observed: bytes, intended_argv: list[str]) -> bool:
        """True when the launched pid's observed `/proc/<pid>/cmdline` confirms it is
        running the intended program. The observed argv must EQUAL the intended argv, or
        contain it as a trailing SUFFIX — the suffix case covers a shebang script, where
        the kernel prepends the interpreter (e.g. `/bin/bash scripts/run.sh --env x`)
        ahead of the argv we exec'd. A suffix still requires every intended token
        (program path + all args) verbatim, so an unrelated or substituted process is
        never mistaken for ours. An empty intended argv never confirms."""
        if not intended_argv:
            return False
        want = [a.encode() for a in intended_argv]
        got = observed.split(b"\x00")
        while got and got[-1] == b"":       # drop the trailing NUL terminator(s)
            got.pop()
        return len(got) >= len(want) and got[len(got) - len(want):] == want

    @staticmethod
    def _proc_ceased(pid: int) -> bool:
        """True ONLY when the process is provably no longer running: /proc/<pid> is gone
        (ENOENT) or it is dead by procident.pid_dead (state Z/X AND no thread but the leader). A TRANSIENT /proc
        read failure (any other OSError) is NOT proof of cessation -> False."""
        try:
            data = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return True                         # process is gone
        except OSError:
            return False                        # transient read failure — not proof
        return procident.pid_dead(pid, data, procident.task_list(pid))   # G1-ZB1: a Z leader with a live thread lives

    def _terminate_unobserved(self, pid: int, launch_ident: dict | None = None,
                              kill_after: float = 0.0, sleep=time.sleep) -> bool:
        """SIGTERM a just-spawned but unobserved session — ONLY if the pid STILL has the
        complete identity we captured at launch. Never signal on PID/session leadership
        alone: without a COMPLETE captured launch identity (or on ANY field mismatch) we
        refuse to signal and report cessation only if it is independently PROVEN.
        Returns True only when cessation is verified. No SIGKILL by default; `kill_after` > 0
        (the operator's kill, A §2.12 Q-K1) waits that grace, re-checks the identity, and
        SIGKILLs the process group if it is still the same one. `sleep` is the injected clock."""
        # No complete captured identity -> we cannot prove this pid is ours -> never
        # signal; "ceased" only if the process is provably gone.
        if not self._identity_complete(launch_ident):
            return self._proc_ceased(pid)
        now = self._proc_identity(pid)
        if now is None:
            # Identity unreadable: only "ceased" if PROVABLY gone — a transient /proc
            # read failure is never treated as proof of cessation.
            return self._proc_ceased(pid)
        # STABLE identity: START TIME (reuse-proof) + session/group leadership. A legitimate later
        # exec (e.g. `#!/usr/bin/env bash`: env → bash) changes exec/argv but NOT start time, so
        # those are advisory — a matching start time already proves it is our launched process.
        # A changed start time / pgid / sid means it is NOT ours: do NOT signal, NOT proven ceased.
        if not self._same_session(pid, now, launch_ident):
            return False
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            return False
        if not kill_after:                      # NO SIGKILL — bounded wait for SIGTERM
            return self._await_proc_ceased(pid, 2.5, sleep)   # True ONLY if cessation is PROVEN
        # With the KILL leg (the operator's kill) the whole group must cease, not only its leader: a
        # member that ignores SIGTERM outlives a leader that exits on it (G2-B2 F2).
        sid = int(launch_ident["sid"])
        if self._await_group_ceased(pid, sid, kill_after, sleep):
            return True
        # The KILL leg: the identity is read again, so a pid that died and was reused during
        # the grace is never signalled; once the leader is gone, each member by its own identity.
        now = self._proc_identity(pid)
        if now is not None and str(now["starttime"]) != str(launch_ident.get("starttime")):
            return self._proc_ceased(pid)       # another process holds the pid: not ours, never signalled
        if now is not None and self._same_session(pid, now, launch_ident):
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
        else:
            self._signal_members(pid, sid, signal.SIGKILL)
        return self._await_group_ceased(pid, sid, 2.5, sleep)

    @staticmethod
    def _same_session(pid: int, now: dict, launch_ident: dict) -> bool:
        """Whether `now` (the pid's identity read just now) is still the launched process: same
        start time, pgid and sid, and still the leader of its own process group."""
        for k in ("starttime", "pgid", "sid"):
            if str(now.get(k)) != str(launch_ident.get(k)):
                return False
        try:
            return os.getpgid(pid) == pid       # must still lead its own process group
        except OSError:
            return False

    @staticmethod
    def _group_members(pgid: int, sid: int) -> list[dict] | None:
        """The live (not zombie) processes of process group `pgid` and sid `sid`, each with its start
        time; None when /proc cannot be listed or a process's stat cannot be read for another reason than
        its being gone (not proof that none is left, C29). Linux does not reuse a pid while a live process
        still has it as its pgid or sid, so these are the group's own members."""
        try:
            names = os.listdir("/proc")
        except OSError:
            return None
        out = []
        for name in names:
            if not name.isdigit():
                continue
            try:
                stat = Path(f"/proc/{name}/stat").read_text()
            except (FileNotFoundError, ProcessLookupError):
                continue                        # gone while listed: not a member now
            except OSError:
                return None                     # unreadable is no proof that it ended
            try:
                rest = stat[stat.rindex(")") + 2:].split()
                pg, se, start = int(rest[2]), int(rest[3]), int(rest[19])
            except (ValueError, IndexError):
                return None
            if pg == pgid and se == sid and not procident.pid_dead(int(name), stat, procident.task_list(int(name))):
                out.append({"pid": int(name), "starttime": start})
        return out

    def _signal_members(self, pgid: int, sid: int, sig) -> None:
        """`sig` to each live member of the group, each only after its own identity is read again (the
        group's leader is gone, so the group is reached by its members, never by a bare pgid)."""
        for m in self._group_members(pgid, sid) or []:
            now = self._proc_identity(m["pid"])
            if now is not None and (now["pgid"], now["sid"], now["starttime"]) == (pgid, sid, m["starttime"]):
                with contextlib.suppress(OSError):
                    os.kill(m["pid"], sig)

    def _await_group_ceased(self, pgid: int, sid: int, seconds: float, sleep=time.sleep) -> bool:
        """Bounded wait, in 0.1 s steps of `sleep`, until no live member of the group is left (proven)."""
        for _ in range(round(seconds / 0.1)):
            if self._group_members(pgid, sid) == []:
                return True
            sleep(0.1)
        return self._group_members(pgid, sid) == []

    # C1: a stopped component's process-group members that outlive its main process. Default grace 30 s: kept long on
    # purpose, about 3 x the slowest measured full stop on a Pi Zero (10.8 s), far above every measured self-ended gap
    # (0 s); a member that ends earlier ends the wait at once. Then SIGKILL rounds over fresh, anchored scans.
    GROUP_GRACE_S = 30.0
    GROUP_KILL_ROUNDS = 3
    GROUP_KILL_WAIT_S = 1.0

    @staticmethod
    def _boot_ticks() -> int:
        """Now on the clock of /proc/<pid>/stat starttime: CLOCK_BOOTTIME in clock ticks, rounded down."""
        return int(clock_gettime(CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK"))

    @staticmethod
    def _stat_ident(pid: int):
        """(pgid, sid, starttime) of `pid` read from /proc now, or None when it cannot be read."""
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            rest = stat[stat.rindex(")") + 2:].split()
            return int(rest[2]), int(rest[3]), int(rest[19])
        except (OSError, ValueError, IndexError):
            return None

    def _pidfd_kill(self, member: dict, pgid: int, sid: int):
        """SIGKILL one scanned member through a pidfd: the fd names one process, and its identity is read again AFTER
        the open, so a member that ended, or a pid now held by another process, is never signalled. True = sent,
        False = ended or not the scanned process any more, None = no pidfd here (the caller fails closed)."""
        try:
            fd = os.pidfd_open(member["pid"])
        except ProcessLookupError:
            return False
        except (OSError, AttributeError):
            return None
        try:
            if self._stat_ident(member["pid"]) != (pgid, sid, member["starttime"]):
                return False
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                return False
            except (OSError, AttributeError):
                return None
            return True
        finally:
            os.close(fd)

    def _end_group_survivors(self, rec: dict, comp: Component, t_bound: int):
        """After a verified stop's main process ended: the members of its OWN process group still running get the
        grace, then SIGKILL. Returns (status, killed, left, why): "none" (no survivor, or all ended within the grace),
        "killed", "left" (not ended or not signalled: `why`), "unverified" (the group could not be listed).

        Only pgid == sid == the record's pid (LHPC's own session, verified just before the SIGTERM at `t_bound`). A
        scan is killed only with an ANCHOR in it: a member born before `t_bound` and still the same process when read
        again after the scan. It kept the group's number allocated from its birth through the scan (Linux frees a pid
        number only when no process holds it as pid, pgid or sid), so every member of that scan is ours. Each later
        round needs its own anchor against the moved bound."""
        n, sid = int(rec["pgid"]), int(rec["sid"])
        scan = self._group_members(n, sid)
        if scan is None:
            return "unverified", [], [], "its process group could not be listed"
        if not scan:
            return "none", [], [], ""
        grace = comp.stop_group_grace or self.GROUP_GRACE_S
        if self._await_group_ceased(n, sid, grace, time.sleep):
            return "none", [], [], ""
        killed: list[int] = []
        for _ in range(self.GROUP_KILL_ROUNDS):
            scan = self._group_members(n, sid)          # fresh: a child forked during the grace is in it
            if scan is None:
                return "unverified", killed, [], "its process group could not be listed"
            if not scan:
                return "killed", killed, [], ""
            t_r = self._boot_ticks()
            if not any(m["starttime"] < t_bound and self._stat_ident(m["pid"]) == (n, sid, m["starttime"])
                       for m in scan):
                return "left", killed, [m["pid"] for m in scan], "no member provably predates the stop"
            for m in scan:
                sent = self._pidfd_kill(m, n, sid)
                if sent is None:
                    return "left", killed, [m["pid"] for m in scan], "no pidfd to signal them safely"
                if sent and m["pid"] not in killed:
                    killed.append(m["pid"])
            t_bound = t_r
            if self._await_group_ceased(n, sid, self.GROUP_KILL_WAIT_S, time.sleep):
                return "killed", killed, [], ""
        scan = self._group_members(n, sid)
        if scan is None:
            return "unverified", killed, [], "its process group could not be listed"
        return ("killed", killed, [], "") if not scan else \
            ("left", killed, [m["pid"] for m in scan], "still running after SIGKILL")

    def _await_proc_ceased(self, pid: int, seconds: float, sleep=time.sleep) -> bool:
        """Bounded wait, in 0.1 s steps of `sleep`, for PROVEN cessation of `pid`."""
        for _ in range(round(seconds / 0.1)):
            if self._proc_ceased(pid):
                return True
            sleep(0.1)
        return self._proc_ceased(pid)

    def _verified_main_record(self, comp_id: str, band: str, inst=None):
        """The currently VERIFIED main (role="") ownership record of this component+band and instance (its radio),
        or None. A detached post-runner is bound to this exact launch so it can never act for
        a later one, nor for another instance's."""
        for rec in self.owned_records(comp_id, band, role="", rid=getattr(inst, "rid", "") or None):
            ok, _why = self.verify_owned(rec)
            if ok:
                return rec
        return None

    def _binding_for(self, comp_id: str, band: str, inst=None) -> dict | None:
        """Strictly-validated binding to the copy's currently VERIFIED main launch, or None: a non-empty
        launch id and POSITIVE, non-boolean integer pid/starttime/pgid/sid."""
        main = self._verified_main_record(comp_id, band, inst)
        if main is None:
            return None
        lid = main.get("launch_id")
        if not isinstance(lid, str) or not lid:
            return None
        out = {"main_launch_id": lid}
        for src, dst in (("pid", "main_pid"), ("starttime", "main_starttime"),
                         ("pgid", "main_pgid"), ("sid", "main_sid")):
            v = main.get(src)
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                return None
            out[dst] = v
        return out

    def spawn_post_start(self, stack: Stack, comp: Component,
                         params: dict | None = None, band: str = "", inst=None,
                         daemon: dict | None = None) -> PostStartSchedule:
        """Schedule typed OPTIONAL post-start steps detached, with NO shell: a self-
        contained Python launcher (delay/exec/tcp_wait/tcp_send) is generated and spawned
        via `python3 <launcher>`. NON-GATING, but every scheduling-stage failure (render,
        launcher write, log/dir setup, spawn, runtime containment) is RETURNED typed —
        never silently swallowed."""
        if not comp.post_steps:
            return PostStartSchedule(True, "")
        op = self.config.operator
        runtime, src = str(self.paths.runtime_root), str(self.source_dir(comp))
        # A detached runner MUST be bound to a currently verified main launch — never BINDING=None.
        # No verified main record -> spawn nothing (no launcher) and return a typed integrity
        # failure that gates the main VERIFIED result.
        binding = self._binding_for(comp.id, band, inst)
        if binding is None:
            return PostStartSchedule(False, "no verified main launch to bind the post-start runner "
                                     "to — refusing to spawn an unbound runner", unverified=True)
        # Unique runtime-owned launcher so concurrent post-start actions never
        # overwrite each other (written via the safe no-follow path API). The uid-scoped
        # RESULT sidecar is where the runner reports its terminal outcome (acked/exhausted/…)
        # for the status view; its lifetime is tied to the ownership record.
        uid = self._launch_uid(comp.id)
        launcher = self.paths.under("state", "post", f"{uid}.py")
        result = self.paths.under("state", "post", f"{uid}.result.json")
        try:
            script = commands.render_post_launcher(comp.post_steps, comp, params, op, runtime, src, band,
                                                   binding=binding, gated=True, inst=inst or commands.TEMPLATE,
                                                   result_path=str(result), daemon=daemon,
                                                   gps=self._gps_post_values(getattr(stack, 'id', ''), inst))
        except (commands.CommandError, validators.ValidationError) as exc:
            return PostStartSchedule(False, f"launcher render failed: {exc}")
        try:
            runtime_fs.write_launcher(self.paths, launcher, script)
        except (OSError, PathContainmentError) as exc:
            return PostStartSchedule(False, f"launcher write failed: {exc}")
        # ARM GATE: spawn the runner BLOCKED on a controller-owned pipe. It performs NO post-step
        # side effect until we capture its identity, durably write its ownership record, and ARM it.
        try:
            log = self.paths.under("logs", f"post-{uid}.log")   # may raise on symlinked logs/
            runtime_fs.ensure_dir(self.paths, self.logs_dir())
            pid, arm = self._spawn_post_runner(["python3", str(launcher)], log)
        except (OSError, PathContainmentError) as exc:
            return PostStartSchedule(False, f"launcher spawn/log setup failed: {exc}")
        ident = self._capture_identity(pid)
        rid = getattr(inst, "rid", "") or ""             # its radio, for an instance's booting badge (G1-B1-PLAN N8)
        if self.record_launch(stack, comp, pid, band, ident=ident, role="post", binding=binding,
                              extra={"post_uid": uid, "result_path": str(result), "launcher_path": str(launcher),
                                     "log_path": str(log), **({"rid": rid} if rid else {})}):
            # Record durable -> ARM the runner with exactly one byte (it may now act for THIS launch
            # only). An arming FAILURE (exception OR a short/zero write) must NEVER be reported as
            # "scheduled": close the gate and unwind via the identity-safe SIGTERM cessation
            # machinery, dropping the just-created record only once cessation is proven.
            try:
                armed = self._arm(arm)
            except OSError:
                armed = False
            finally:
                try:
                    os.close(arm)
                except OSError:
                    pass
            if armed:
                return PostStartSchedule(True, "scheduled", log_path=str(log))
            notes, unverified = self._cancel_post_runners(comp, band, rid=getattr(inst, "rid", "") or None)
            if unverified:
                return PostStartSchedule(False, "post-start runner could not be armed AND could not "
                                         "be verified stopped/removed — ownership retained ("
                                         + "; ".join(notes) + ")", unverified=True)
            return PostStartSchedule(False, "post-start runner could not be armed — terminated, no "
                                     "side effect (" + "; ".join(notes) + ")")
        # Record NOT durable -> do NOT arm: closing the gate makes the runner exit having done
        # NOTHING (no exec/--setcall). Prove cessation via the ACTUAL terminate result:
        #  * cessation PROVED     -> typed SCHEDULING failure, no runner left;
        #  * cessation NOT proved -> typed UNVERIFIED lifecycle-integrity failure (gates VERIFIED).
        os.close(arm)
        if self._terminate_unobserved(pid, ident):
            return PostStartSchedule(False, "post-start runner could not be owned — terminated "
                                     "(never armed, no side effect)")
        return PostStartSchedule(False, "post-start runner could not be owned AND could not be "
                                 "proven stopped", unverified=True)

    @staticmethod
    def _launch_uid(comp_id: str) -> str:
        """A unique, filename-safe launch id for a generated launcher/log."""
        return f"{comp_id}-{os.getpid()}-{time.monotonic_ns()}"

    def has_required_post_start(self, comp: Component) -> bool:
        return any(s.get("required") for s in (comp.post_steps or ()))

    def _gps_enabled_for(self, stack_id: str, inst=None) -> bool:
        """The instance's saved `use_gps` switch (K6, DEC-W384k: its own file). Duplicated here (rather than reaching
        for the controller) because Lifecycle owns no service reference — same file, same key,
        one line."""
        try:
            from .config import load_stack_config
            cfg = load_stack_config(self.paths, stack_id, inst=inst)
        except (OSError, ValueError, KeyError, AttributeError):
            return False                                   # advisory read; never blocks a start
        raw = str(cfg.get("use_gps", "")).strip().lower()
        if raw in ("on", "off"):
            return raw == "on"
        # Unset = the MANIFEST default (shared helper, so this cannot drift from the service).
        from .gps import use_gps_default
        return use_gps_default(self.stacks, stack_id) == "on"

    def _gps_post_values(self, stack_id: str = "", inst=None) -> dict:
        """Controller-owned GPS values for post-start steps, from the ONE resolver.

        Read here rather than threaded in from the caller so the launcher can never be
        rendered against a different plan than the one lifecycle planning used — they both
        derive from `[gps]` at the same moment.
        """
        try:
            from .config import load_config
            from .gps import (
                graywolf_post_step_values,
                meshtastic_post_step_values,
                plan_from_config,
            )
            plan = plan_from_config(load_config(self.paths))
            # The stack's own switch decides whether THIS node reports a position. Pushing
            # ENABLED from the bare global plan set gps_mode on a node whose GPS was off.
            if stack_id and plan.enabled and not self._gps_enabled_for(stack_id, inst):
                plan = plan.disabled_for_stack()
            # Both consumers' token sets from the SAME plan (disjoint keys) — one resolver, so
            # two stacks can never be rendered against different decisions.
            return {**meshtastic_post_step_values(plan), **graywolf_post_step_values(plan)}
        except (OSError, ValueError, AttributeError):
            # A post-step that cannot resolve its GPS value must not silently become a no-op;
            # NOT_PRESENT is the safe direction (GPS off), and the step is `required`, so a
            # genuinely broken push still fails the start rather than reporting success.
            return {"gps_mode": "NOT_PRESENT", "gps_fixed_args": ["--remove-position"],
                    "gps_args": ["--gps-source", "none"]}

    @staticmethod
    def required_result_leaf(binding: dict) -> str:
        """The sidecar leaf for a SYNCHRONOUS (required) post-start run, derived from the main
        launch it belongs to. Unique per launch — a new launch writes a NEW leaf, so nothing
        pre-existing is ever removed and a previous launch's file is simply never looked up.
        Hashed so an arbitrary launch id can never shape a filename."""
        import hashlib
        lid = str((binding or {}).get("main_launch_id", ""))
        return f"required-{hashlib.sha256(lid.encode()).hexdigest()[:16]}.result.json"

    def run_required_post_start(self, stack: Stack, comp: Component,
                                params: dict | None = None, band: str = "",
                                timeout: float = REQUIRED_POST_TIMEOUT_S, on_log_open=None,
                                require_all: bool = False, while_running=None, inst=None,
                                daemon: dict | None = None) -> JobResult:
        """Run a component's REQUIRED post-start steps SYNCHRONOUSLY and bounded (no
        shell): the generated Python launcher exits non-zero if any required step
        fails, so its return code is a typed pass/fail the caller gates VERIFIED on.

        BOUND to the verified main launch exactly like the detached path: without a binding the
        runner's `_main_ok()` is a no-op and it would happily push settings at a main that died
        or was replaced mid-run. It also writes the same typed result sidecar, so an OPTIONAL
        step that failed inside an otherwise-passing required run stays visible in `lhpc status`.

        The default is `REQUIRED_POST_TIMEOUT_S` (see its comment for the sizing).

        `while_running` is an optional context manager wrapped around the EXECUTION only. The start
        path passes the config-stability release: everything config-derived is already rendered into
        the launcher above, so a retry window lasting minutes need not lock config saves out."""
        op = self.config.operator
        runtime, src = str(self.paths.runtime_root), str(self.source_dir(comp))
        binding = self._binding_for(comp.id, band, inst)
        if binding is None:
            return JobResult(name=f"post-{comp.id}", state=JobState.FAILED, returncode=1,
                             log_path="", tail=["no verified main launch to bind the required "
                                                "post-start runner to — refusing to run unbound"])
        result = self.paths.under("state", "post", self.required_result_leaf(binding))
        try:
            script = commands.render_post_launcher(
                comp.post_steps, comp, params, op, runtime, src, band, binding=binding, inst=inst or commands.TEMPLATE,
                result_path=str(result), gps=self._gps_post_values(getattr(stack, 'id', ''), inst), daemon=daemon,
                meta={"comp": comp.id, "band": band or "", "role": "required"},
                require_all=require_all)
        except (commands.CommandError, validators.ValidationError) as exc:
            return JobResult(name=f"post-{comp.id}", state=JobState.FAILED, returncode=1,
                             log_path="", tail=[f"post-start build error: {exc}"])
        uid = self._launch_uid(comp.id)
        launcher = self.paths.under("state", "post", f"{uid}.py")
        # Every failure source (safe launcher write, log creation, runner spawn,
        # execution) becomes a TYPED required-post-start failure — never an exception
        # raised past the lifecycle boundary.
        try:
            runtime_fs.write_launcher(self.paths, launcher, script)
        except (OSError, PathContainmentError) as exc:
            return JobResult(name=f"post-{comp.id}", state=JobState.FAILED, returncode=1,
                             log_path="", tail=[f"post-start launcher write failed: {exc}"])
        try:
            with (while_running if while_running is not None else contextlib.nullcontext()):
                return run_job(self.system.runner, name=f"post-{uid}", paths=self.paths,
                               argv=["python3", str(launcher)], cwd=src,
                               logs_dir=self.logs_dir(), timeout=timeout,
                               on_log_open=on_log_open)
        except (OSError, PathContainmentError) as exc:
            return JobResult(name=f"post-{comp.id}", state=JobState.FAILED, returncode=1,
                             log_path="", tail=[f"post-start runner failed to start: {exc}"])

    # -- verified owned-launch records (B) --------------------------------
    #
    # Each launch LHPC starts is recorded by a UNIQUE launch id (not one mutable
    # marker per component — a daemon can own independent 433/868 instances).
    # A stop only ever signals a process group whose FULL identity (pid, start
    # time, pgid, sid, executable, argv fingerprint) still matches the record AND
    # that is an LHPC-owned session leader and not the controller's own group.
    # Process scanning detects manual processes but NEVER authorizes a kill.

    STOP_WAIT_S = 5.0          # bounded wait for verified cessation after SIGTERM
    STOP_POLL_S = 0.2
    STOP_ENDPOINT_GRACE_S = 3.0  # bounded extra wait for a ready endpoint to close after the
                                 # owned process ceased (a child listener may lag the wrapper)

    def _owned_dir(self) -> Path:
        return self.paths.under("state", "owned")

    @staticmethod
    def _controller_pgid() -> int:
        return os.getpgid(0)

    # Process identity lives in the shared `procident` helper so ownership records and
    # job markers use ONE tested implementation (PID-reuse resistance is consistent).
    _proc_alive = staticmethod(procident.proc_alive)
    _proc_identity = staticmethod(procident.proc_identity)

    _identity_complete = staticmethod(procident.identity_complete)   # THE shared predicate

    CAPTURE_WAIT_S = 2.0       # bounded wait for a just-spawned process's identity to complete
    CAPTURE_POLL_S = 0.05

    def _capture_identity(self, pid: int) -> dict | None:
        """Capture one COMPLETE process identity, waiting up to `CAPTURE_WAIT_S` so the exec
        window right after a spawn (an empty /proc/<pid>/exe or cmdline, longer on a loaded
        box) doesn't record a weak identity. A process that has already ended is not waited
        for. Still fail-closed: an identity that is not complete by then is returned as it is,
        and no record is made from it."""
        deadline = time.monotonic() + self.CAPTURE_WAIT_S
        while True:
            ident = self._proc_identity(pid)
            # A process that already ended (a zombie still has a /proc entry, with an empty
            # exe and argv) will never complete: waiting for it only delays a failed start.
            if (ident is None or self._identity_complete(ident) or not self._proc_alive(pid)
                    or time.monotonic() >= deadline):
                return ident
            time.sleep(self.CAPTURE_POLL_S)

    def record_launch(self, stack: Stack, comp: Component, pid: int | None,
                      band: str = "", ident: dict | None = None, role: str = "",
                      binding: dict | None = None, extra: dict | None = None, *,
                      requested_target: str = "", start_scope: str = "") -> bool:
        """Atomically persist an LHPC-owned launch with its full process identity, via
        the safe runtime FS (no symlink-leaf, fsync'd). Returns True ONLY when the
        record was durably written. A start must NOT be reported owned/verified unless
        this returns True (a process we cannot record is one we cannot later safely stop).

        `ident`, when given, is the COMPLETE identity captured at command-observation
        time — it is used as-is rather than re-reading a possibly-weaker one (no silent
        substitution before persistence). When omitted (direct callers) it is captured."""
        if not pid:
            return False
        if ident is None:
            ident = self._capture_identity(pid)
        # Ownership requires a COMPLETE identity (`ident is None`, a missing field, or an
        # empty observed argv is never a valid record).
        if not self._identity_complete(ident):
            return False
        # Persist the record. The WRITE is the mandatory guarantee (P0.2). A record
        # whose identity later fails to verify is treated as stale by `stop`/
        # `verify_owned`, never falsely owned.
        # A post-start RUNNER is recorded under the SAME component (so a component stop cancels it)
        # but tagged role="post" and given a role-scoped launch_id, so it never collides with the
        # main record and is filtered out of status (the main component never looks duplicated).
        tag = f"{role}-" if role else ""
        # Per-launch 128-bit nonce in the filename: a reused pid can never overwrite (or later prune) another launch's record.
        nonce = secrets.token_hex(16)
        rec = {**(extra or {}), **(binding or {}), **(ident or {})}
        # RESERVED core identity — constructed LAST so no extra/binding/identity key can ever
        # override it (schema v1). `requested_target`/`start_scope` record what the operator's
        # ORIGINAL operation was: a direct main-component start is otherwise indistinguishable
        # from a full-stack start, and boot-restore must never widen a component start into a
        # stack restore. Post-runner records (role="post") carry defaults — they are never
        # restore evidence (eligibility requires role=="").
        rec.update({
            "version": 1,
            "launch_id": f"{comp.id}__{band or 'x'}__{tag}{pid}__{nonce}",
            "stack": stack.id, "component": comp.id,
            "requested_target": requested_target, "start_scope": start_scope,
            "band": band or "", "pid": pid, "role": role,
            "launched_at": int(time.time()),
            "boot_id": current_boot_id(),
        })
        path = self._owned_dir() / f"{rec['launch_id']}.json"
        try:
            runtime_fs.atomic_write(self.paths, path, json.dumps(rec), 0o600)
            return True
        except (OSError, PathContainmentError):
            return False                 # could not persist ownership -> not owned

    # Bounded ownership-record size: far above any real record (~1 KiB), far below abuse.
    _OWNED_MAX_BYTES = 64 * 1024
    # Schema-v1 record fields (reserved core identity, in two groups). ONE definition for the stop AND restore paths.
    _OWNED_V0_KEYS = ("launch_id", "stack", "component", "band", "pid", "role", "launched_at")
    _OWNED_V1_EXTRA = ("requested_target", "start_scope", "boot_id")

    def _validate_owned_record(self, name: str, rec) -> str:
        """"" when valid (schema v1), else a short reason. `name` is the filename leaf."""
        if not isinstance(rec, dict):
            return "not a JSON object"
        # 13.8 (K4b): a record from the slot builds is refused, never resolved. W328 grep exemption: the old key is
        # read here only to refuse it.
        if "slot" in rec:
            return (f"a record from before per-radio instances (slot {rec['slot']!r}): stop its process by hand and "
                    f"start it by name ({rec.get('stack') or '<stack>'}@<rid>)")
        for k in self._OWNED_V0_KEYS:
            if k not in rec:
                return f"missing field {k!r}"
        if not all(isinstance(rec[k], str) for k in
                   ("launch_id", "stack", "component", "band", "role")):
            return "core string field has wrong type"
        if not isinstance(rec["pid"], int) or isinstance(rec["pid"], bool) or rec["pid"] <= 0:
            return "invalid pid"
        if not isinstance(rec["launched_at"], (int, float)) or isinstance(rec["launched_at"], bool):
            return "invalid launched_at"
        if name != f"{rec['launch_id']}.json":
            return "filename does not match launch_id"
        version = rec.get("version")
        if version != 1:
            return f"unknown record version {version!r}"
        for k in self._OWNED_V1_EXTRA:
            if not isinstance(rec.get(k), str):
                return f"v1 field {k!r} missing or wrong type"
        if rec["start_scope"] not in ("stack", "component", ""):
            return "invalid start_scope"
        return ""

    def owned_inventory(self) -> tuple[list[dict], list[dict], str]:
        """THE single owned-records enumerator/validator: `(valid_records, integrity_issues,
        directory_state)`. `directory_state`: "ok" | "missing" (valid empty inventory) |
        "unsafe" (containment/symlink failure — boot restore must BLOCK, the stop path simply
        sees no records). One malformed leaf is reported and skipped; unrelated valid records
        stay usable. `_path` is injected here, never trusted from JSON."""
        valid: list[dict] = []
        issues: list[dict] = []
        d = self._owned_dir()
        try:
            if not d.parent.exists() or not os.path.lexists(d):
                return valid, issues, "missing"
        except OSError:
            return valid, issues, "unsafe"
        try:
            entries = runtime_fs.scandir_nofollow(self.paths, d)
        except PathContainmentError:
            return valid, issues, "unsafe"
        except OSError as exc:
            # ONLY a genuinely absent directory is a valid empty inventory. Any other I/O
            # failure (EACCES, EIO, …) must read as UNSAFE: records may exist but be unreadable,
            # and a fail-open "missing" here would let the boot-restore claim hook consume items
            # as "evidence removed" and then prune evidence that still exists.
            import errno
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                return valid, issues, "missing"
            return valid, issues, "unsafe"
        for name, is_link in sorted(entries):
            if is_link:
                issues.append({"name": name, "reason": "symlinked leaf"})
                continue
            if not name.endswith(".json"):
                issues.append({"name": name, "reason": "not a .json record"})
                continue
            f = d / name
            try:
                raw = runtime_fs.read_text(self.paths, f, max_bytes=self._OWNED_MAX_BYTES)
                rec = json.loads(raw)
            except (OSError, ValueError, PathContainmentError) as exc:
                issues.append({"name": name, "reason": f"unreadable/malformed: {exc}"})
                continue
            why = self._validate_owned_record(name, rec)
            if why:
                issues.append({"name": name, "reason": why})
                continue
            rec["_path"] = str(f)
            valid.append(rec)
        return valid, issues, "ok"

    def owned_records(self, comp_id: str, band: str | None = None,
                      role: str | None = "", rid: str | None = None) -> list[dict]:
        """Records for a component, optionally scoped to a band (a band-less `""` record matches any
        band request). `role` selects the record class: "" = MAIN launches (default — so status and
        the ordinary stop never see auxiliary runners), "post" = detached post-start runners,
        None = every role. Filters THE shared validated inventory (`owned_inventory`) — the stop
        path and the boot-restore path share one definition of a valid record."""
        valid, _issues, _state = self.owned_inventory()
        out = []
        for rec in valid:
            if rec.get("component") != comp_id:
                continue
            if role is not None and rec.get("role", "") != role:
                continue
            if band is not None and rec.get("band") not in (band, ""):
                continue
            if rid is not None and rec.get("rid", "") != rid:      # item 7c2: one instance's launches only
                continue
            out.append(rec)
        return out

    def _remove_record(self, rec: dict) -> bool:
        """Delete an ownership record via the safe runtime FS. Returns False if the
        record could NOT be removed (so the typed stop result reflects that the on-disk
        ownership evidence persists, rather than silently swallowing the failure)."""
        try:
            p = Path(rec["_path"])
        except KeyError:
            return False
        # COMPARE-BEFORE-DELETE: re-read the leaf and prove it still holds THIS record. A path
        # collision could otherwise let the prune
        # of an old record unlink a NEWER one written at the same path.
        try:
            on_disk = json.loads(runtime_fs.read_text(self.paths, p))
        except (OSError, ValueError, PathContainmentError):
            return False               # unreadable/other content: never blind-delete evidence
        if on_disk.get("launch_id") != rec.get("launch_id"):
            return False               # the path now holds a different record — leave it
        try:
            runtime_fs.unlink(self.paths, p)
        except (OSError, PathContainmentError):
            return False
        # A post-runner record owns uid-scoped sidecars (launcher + terminal-result file);
        # their lifetime is exactly the record's, so drop them with it. Best-effort: once
        # the record is gone the sidecars are unreachable — a leftover is disk noise, not
        # stale ownership evidence, and must never turn a proven removal into a failure.
        for key in ("result_path", "launcher_path"):
            sp = rec.get(key)
            if sp:
                try:
                    runtime_fs.unlink(self.paths, Path(sp))
                except (OSError, PathContainmentError):
                    pass
        return True

    def _original_ceased(self, rec: dict) -> bool:
        """True ONLY when the originally-launched process is PROVABLY gone: its /proc is
        gone or a zombie, OR the pid is alive but its start-time no longer matches (the
        number was recycled — confirmed PID reuse). A transient /proc read failure is
        NEVER treated as proof of cessation."""
        pid = rec.get("pid")
        if not pid:
            return True
        # A record stamped with a DIFFERENT boot id is provably from a previous boot — the
        # original process cannot have survived a reboot. Without this, a recycled pid with a
        # coincidentally identical numeric starttime (jiffies since boot restart from 0) would
        # keep the record permanently "unverified". Both ids must be non-empty: an unreadable
        # CURRENT boot id proves nothing.
        rec_boot = str(rec.get("boot_id") or "")
        cur_boot = current_boot_id()
        if rec_boot and cur_boot and rec_boot != cur_boot:
            return True
        if self._proc_ceased(pid):
            return True
        live = self._proc_identity(pid)
        # confirmed PID reuse -> original ceased
        return bool(live is not None and str(live.get("starttime")) != str(rec.get("starttime")))

    def owned_running(self) -> dict:
        """{component: pids} of the main launches whose ownership record still verifies, as stop
        verifies it (`verify_owned`): status counts them running even when the spec misses them."""
        out: dict = {}
        for rec in self.owned_inventory()[0]:
            if rec.get("role", "") == "" and self.verify_owned(rec)[0]:
                out.setdefault(rec.get("component", ""), []).append(rec["pid"])
        return out

    def ended_launches(self) -> list[dict]:
        """The main launch records of THIS boot whose process provably ended while no stop removed its record (a
        crash, a kill): the evidence that an instance was started and is gone (STATUS-DEAD-SOCKET). Never a record of
        another boot (boot restore owns those), never one whose cessation is not proven (`_original_ceased`), and never
        one whose rid is no instance id (r1..r99; G1-STATUS-DEAD-SOCKET NOTE)."""
        boot = current_boot_id()
        return [rec for rec in self.owned_inventory()[0]
                if boot and rec.get("role", "") == "" and commands.is_rid(rec.get("rid"))
                and str(rec.get("boot_id") or "") == boot
                and not self.verify_owned(rec)[0] and self._original_ceased(rec)]

    def verify_owned(self, rec: dict) -> tuple[bool, str]:
        """All-or-nothing identity check before any signal is sent.

        BOOT AWARENESS: a record whose stored boot_id differs from the current boot's id is
        NEVER live — pid+starttime alone are reusable across reboots (starttime restarts from
        boot). Rejected ONLY when BOTH ids are non-empty: an unreadable current boot id must
        never disown a possibly-live process. Ownership records are removed only through `_remove_record` — by `stop` / `_cancel_post_runners` and by boot-restore's journalled prune of CONSUMED evidence — and the status prober never reads state/owned/, so this rule cannot prune evidence before it is consumed; an operator
        stop before the restore runs is intent NOT to restore. Enforced by
        test_verify_owned_rejects_foreign_boot, test_foreign_boot_identical_starttime_is_ceased
        and test_unreadable_boot_id_preserves_ownership (tests/test_boot_restore.py)."""
        pid = rec.get("pid")
        rec_boot = str(rec.get("boot_id") or "")
        cur_boot = current_boot_id()
        if rec_boot and cur_boot and rec_boot != cur_boot:
            return False, "record from a previous boot"
        if not pid or not self._proc_alive(pid):
            return False, "process gone"
        live = self._proc_identity(pid)
        if live is None:
            return False, "no /proc identity"
        # START TIME is the reuse-proof identity (a recycled pid gets a NEW start time), and an
        # LHPC-launched session leader has pgid == sid == pid. exec/argv are NOT part of the hard
        # identity: a process may legitimately exec into a different image AFTER launch (e.g. a
        # `#!/usr/bin/env bash` script goes env → bash), which a matching start time already proves
        # is the SAME process — requiring exec/argv here wrongly disowns it and blocks its stop.
        for k in ("starttime", "pgid", "sid"):
            if str(rec.get(k)) != str(live.get(k)):
                return False, f"{k} mismatch (stale/reused pid)"
        if live["pgid"] == self._controller_pgid():
            return False, "would be the controller's own group"
        if live["sid"] != pid:
            return False, "not an LHPC-owned session leader"
        return True, "verified"

    def _wait_ceased(self, rec: dict, timeout: float = 0.0) -> bool:
        """Bounded wait for PROVEN cessation of the original process. A transient /proc
        error during the wait does not count as cessation (it keeps waiting, and the
        final answer is still proof-based — UNVERIFIED if never proven). `timeout` is the
        component's own `stop_timeout` (0 = STOP_WAIT_S) — a process whose graceful shutdown
        is longer than the default gets its declared budget, every other one the default."""
        waited = 0.0
        limit = timeout if timeout > 0 else self.STOP_WAIT_S
        while waited < limit:
            if self._original_ceased(rec):
                return True
            time.sleep(self.STOP_POLL_S)
            waited += self.STOP_POLL_S
        return self._original_ceased(rec)

    def _ready_endpoints_gone(self, comp: Component, given: bool = False) -> tuple[bool, list[str]]:
        """Probe a component's `ready=true` endpoints after a stop. Returns
        (all_gone, lingering-evidence) — a readiness endpoint that is still present
        after the owned process ceased means the stop is NOT verified. `given`: an instance
        stop's own endpoints, checked as they are; else the whole component's (expected_endpoints)."""
        from .probes.endpoints import tcp_endpoint_present
        from .probes.unixsock import probe_socket
        lingering = []
        for e in (comp.endpoints if given else self.expected_endpoints(comp)):
            if not getattr(e, "ready", False):
                continue
            if e.kind == "tcp":
                # Host/family-aware: only a listener of the DECLARED family on the port
                # counts as the endpoint still lingering.
                present, _ = tcp_endpoint_present(self.system, e.address)
            elif getattr(e, "external", False):
                continue                       # external never gates cessation
            elif not self.paths.contains(Path(e.address)):
                continue                       # outside-root ready endpoint can't gate
            elif e.kind == "unix":
                present = probe_socket(self.system, e.address).is_socket
            else:
                present = self.system.fs.exists(e.address)
            if present:
                lingering.append(e.address)
        return (not lingering), lingering

    def _await_ready_endpoints_gone(self, comp: Component, given: bool = False) -> tuple[bool, list[str]]:
        """`_ready_endpoints_gone` with a BOUNDED grace poll. A ready endpoint is often owned
        by a CHILD that exits a beat after the tracked process: e.g. the meshcom-qemu wrapper
        `run.sh` backgrounds `qemu-system-xtensa` in the same process group, so a `killpg`
        SIGTERM reaches both, but the shell wrapper dies immediately while QEMU takes a moment
        to shut down and close its `127.0.0.1:12323` listener. A single immediate check would
        race and spuriously report ENDPOINT_STILL_PRESENT. Polling up to `STOP_WAIT_S` lets a
        normal slow port release converge to STOPPED; a genuinely orphaned listener (e.g. a
        detached child outside the killed group) still survives the wait and is reported."""
        gone, lingering = self._ready_endpoints_gone(comp, given)
        waited = 0.0
        while not gone and waited < self.STOP_ENDPOINT_GRACE_S:
            time.sleep(self.STOP_POLL_S)
            waited += self.STOP_POLL_S
            gone, lingering = self._ready_endpoints_gone(comp, given)
        return gone, lingering

    def _cancel_post_runners(self, comp: Component, band: str | None, rid: str | None = None) -> tuple[list, bool]:
        """Stop every detached post-start runner owned for this component (with `rid` one instance's, as `stop`)
        (identity-verified SIGTERM, no SIGKILL, bounded verified cessation). Returns (notes, unverified) —
        `unverified` True when a still-live runner could NOT be proven stopped (so the caller reports a non-success
        stop and never lets an old runner survive to mutate a subsequent launch)."""
        notes, unverified = [], False
        for rec in self.owned_records(comp.id, band, role="post", rid=rid):
            ok, why = self.verify_owned(rec)
            if not ok:
                if self._original_ceased(rec):
                    # Runner already ended: harmless, BUT failing to remove its stale record is a
                    # typed UNVERIFIED (same as a lingering main record).
                    if self._remove_record(rec):
                        notes.append(f"post-runner pid {rec['pid']}: already ceased — record dropped")
                    else:
                        notes.append(f"post-runner pid {rec['pid']}: ceased but stale record could "
                                     "NOT be removed")
                        unverified = True
                else:
                    notes.append(f"post-runner pid {rec['pid']}: unverified ({why}) — not signalled")
                    unverified = True
                continue
            try:
                os.killpg(rec["pgid"], signal.SIGTERM)
            except OSError as exc:
                notes.append(f"post-runner pid {rec['pid']}: signal failed: {exc}")
                unverified = True
                continue
            if self._wait_ceased(rec) and self._remove_record(rec):
                notes.append(f"post-runner pid {rec['pid']}: cancelled")
            else:
                notes.append(f"post-runner pid {rec['pid']}: SIGTERM sent but NOT verified stopped")
                unverified = True
        # The SYNCHRONOUS (required) run leaves a sidecar but no ownership record, so
        # `_remove_record` — which reaps the detached ones — never sees it. Drop the leaf belonging
        # to the launch being cancelled, computed from ITS binding (never a guessed/shared name).
        binding = self._binding_for(comp.id, band or "", commands.Instance(rid) if rid else None)
        if binding is not None:
            try:
                runtime_fs.unlink(self.paths,
                                  self.paths.under("state", "post",
                                                   self.required_result_leaf(binding)))
            except (OSError, PathContainmentError):
                pass                    # best-effort: an orphan is inert, never ownership evidence
        return notes, unverified

    def stop(self, comp: Component, band: str | None = None, rid: str | None = None,
             token=None, endpoints=None) -> CompResult:
        """Stop the LHPC-owned launch(es) for this component (optionally one band),
        returning a TYPED outcome.

        Record-driven: only a process whose full identity still matches an ownership
        record is signalled: SIGTERM to its process group; members of that group still running
        after the main process ended get a grace, then SIGKILL (the main process itself is never
        SIGKILLed). A matching but UNOWNED process is never
        signalled (MANUAL_REQUIRED). A verified stop requires both process cessation
        AND disappearance of every `ready=true` endpoint — a lingering readiness
        endpoint yields ENDPOINT_STILL_PRESENT (record retained, not a green stop)."""
        # FIRST cancel any detached post-start RUNNER bound to this component — it must never
        # outlive the component (an old `--setcall` retry could hit a freshly restarted node).
        # Identity-verified SIGTERM only, no SIGKILL, bounded verified cessation.
        post_notes, post_unverified = self._cancel_post_runners(comp, band, rid=rid)
        # If a live runner could NOT be verified stopped/removed, DO NOT touch the main component:
        # never orphan the main behind a rogue runner. Typed non-success, all evidence retained, no
        # markers cleared (the caller leaves band/interactive markers intact on a non-success stop).
        if post_unverified:
            return CompResult(component=comp.id, action="stop", outcome=Outcome.UNVERIFIED,
                summary="post-start runner(s) could NOT be verified stopped — main NOT signalled; "
                        "ownership retained", details=tuple(post_notes))

        def result(outcome, summary, killed=(), details=()):
            return CompResult(component=comp.id, action="stop", outcome=outcome,
                              summary=summary, details=tuple(details) + tuple(post_notes),
                              pid=(killed[0] if killed else None))
        recs = self.owned_records(comp.id, band, rid=rid)
        # B5 M8: a node member's record carries its owner's pid and pgid: never signalled here. It goes with its owner's
        # stop; alone it is refused (its stop disconnects it from the running node instead).
        from .instances import MEMBER_OF
        members, recs = [r for r in recs if r.get(MEMBER_OF)], [r for r in recs if not r.get(MEMBER_OF)]
        if members and not recs:
            return result(Outcome.MANUAL_REQUIRED, f"{comp.id} on {members[0].get('rid', '?')} is a member of the node on "
                          f"{members[0][MEMBER_OF]}: never signalled — its stop disconnects it from the node")
        # 7c2b: one instance's stop verifies ITS endpoints (127.0.0.1:8011), never another instance's that still serve.
        ep_comp = comp if endpoints is None else dataclasses.replace(comp, endpoints=tuple(endpoints))
        if not recs:
            # No ownership record. A matching foreign process is MANUAL_REQUIRED; a
            # lingering readiness endpoint means the stop is NOT verified (never claim
            # ALREADY_STOPPED while a ready=true endpoint is still present).
            if comp.process is not None:
                pm = probe_process(self.system, comp.process, instance=token)    # 7c2b: this instance's own
                # K4b fail-safe: a matching process no record claims (any radio's) cannot be told to be another
                # instance's, so a stop never calls it gone; a token-less spec's other instance is claimed by its record.
                owned = {r.get("pid") for r in self.owned_records(comp.id, role=None)}
                opt = comp.process.instance_arg[0] if comp.process.instance_arg else None
                bare = [p for p, a in self.system.procfs.cmdlines().items()        # no instance token at all
                        if p not in owned and _matches(comp.process, a, None) and (opt is None or opt not in a)]
                if foreign := sorted({*(p for p in pm.pids if p not in owned), *bare}):
                    return result(Outcome.MANUAL_REQUIRED,
                                  "a matching process is running but not owned by LHPC — "
                                  f"stop it yourself: kill {' '.join(map(str, foreign))}")
            gone, lingering = self._await_ready_endpoints_gone(ep_comp, endpoints is not None)
            if not gone:
                return result(Outcome.ENDPOINT_STILL_PRESENT,
                              "no owned process, but readiness endpoint(s) still present: "
                              f"{', '.join(lingering)}")
            return result(Outcome.ALREADY_STOPPED, "no owned process")
        killed, notes, persisted, unverified, group_left = [], [], False, False, False
        gkilled_all: list[int] = []      # C1: every process-group member SIGKILLed by this stop, over all its records
        left_killed: list[int] = []      # ... of them, the ones a "did not end" note already names

        def sk(skip=()):
            pids = [p for p in gkilled_all if p not in skip]
            return f"; SIGKILLed {' '.join(map(str, pids))}" if pids else ""
        ceased: list[dict] = []          # records whose process ceased (removed only
        stale: list[dict] = []           # after endpoint cessation is also confirmed)
        for rec in recs:
            # C1: the bound is read BEFORE the verify: a verified leader proves its number N ours at t_bound
            t_bound = self._boot_ticks()
            ok, why = self.verify_owned(rec)
            if not ok:
                if self._original_ceased(rec):
                    # The originally-launched process is PROVABLY gone (dead/zombie/reused
                    # pid): this is a STALE record, not a live ownership we failed to verify.
                    # Drop it — do NOT flag unverified, so a stop of an already-dead process
                    # converges to STOPPED instead of being blocked forever by its own leftovers.
                    notes.append(f"pid {rec['pid']}: stale record ({why}) — original ceased, dropping")
                    stale.append(rec)
                else:
                    # Cannot PROVE cessation (transient /proc error, or a live process whose
                    # identity we can't verify) -> genuinely unverified; retain as evidence.
                    notes.append(f"pid {rec['pid']}: unverified ({why}) — not signalled")
                    unverified = True
                continue
            try:
                os.killpg(rec["pgid"], signal.SIGTERM)
            except OSError as exc:
                notes.append(f"pid {rec['pid']}: signal failed: {exc}")
                unverified = True
                continue
            if self._wait_ceased(rec, comp.stop_timeout):
                killed.append(rec["pid"])
                status, gkilled, gleft, why = self._end_group_survivors(rec, comp, t_bound)
                grace = comp.stop_group_grace or self.GROUP_GRACE_S
                gkilled_all.extend(p for p in gkilled if p not in gkilled_all)
                if status == "unverified":
                    notes.append(f"pid {rec['pid']}: stopped, but {why} — not verified"
                                 + (f"; SIGKILLed {' '.join(map(str, gkilled))}" if gkilled else ""))
                    unverified = True
                elif status == "left":
                    notes.append(f"pid {rec['pid']}: stopped, but process-group member(s) did not end: "
                                 f"{' '.join(map(str, gleft))} ({why})"
                                 + (f"; SIGKILLed {' '.join(map(str, gkilled))}" if gkilled else ""))
                    left_killed.extend(gkilled)
                    group_left = True
                else:
                    notes.append(f"pid {rec['pid']}: stopped" + (
                        f"; {len(gkilled)} process-group member(s) outlived the SIGTERM by {grace:g} s: SIGKILLed "
                        f"{' '.join(map(str, gkilled))}" if gkilled else ""))
                    ceased.append(rec)
            else:
                notes.append(f"pid {rec['pid']}: SIGTERM sent but cessation NOT verified")
                persisted = True
        # On ANY unverified/persisting record, RETAIN all ownership evidence (so the
        # operator can still diagnose) — do not partially discard records.
        if persisted:
            return result(Outcome.STILL_RUNNING,
                          "main process did not cease after SIGTERM (the main process is never SIGKILLed)"
                          + sk() + " — ownership retained", killed, notes)
        if group_left:
            return result(Outcome.STILL_RUNNING, "; ".join(n for n in notes if "did not end" in n)
                          + sk(left_killed) + " — ownership retained", killed, notes)
        if unverified:
            return result(Outcome.UNVERIFIED,
                          "an owned record could not be verified" + sk() + " — ownership retained",
                          killed, notes)
        # All owned processes ceased. A verified stop ALSO requires every ready=true
        # endpoint to be gone — only THEN are records/markers cleared. Poll with a bounded
        # grace so a child that outlives the tracked wrapper by a beat (e.g. run.sh's
        # backgrounded qemu closing its 12323 listener) converges to STOPPED instead of a
        # spurious ENDPOINT_STILL_PRESENT.
        gone, lingering = self._await_ready_endpoints_gone(ep_comp, endpoints is not None)
        if not gone:
            return result(Outcome.ENDPOINT_STILL_PRESENT,
                          f"process ceased but readiness endpoint(s) still present: "
                          f"{', '.join(lingering)}" + sk() + " — ownership retained", killed, notes)
        gone_pids = {r["pid"] for r in ceased + stale}
        remove_failed = [rec for rec in ceased + stale + [m for m in members if m["pid"] in gone_pids]
                         if not self._remove_record(rec)]
        if remove_failed:
            # The processes ceased, but ownership evidence could NOT be cleared — report
            # UNVERIFIED rather than a clean STOPPED, so the discrepancy is visible.
            notes.append(f"{len(remove_failed)} ownership record(s) could not be removed")
            return result(Outcome.UNVERIFIED,
                          "processes ceased but ownership record removal failed" + sk()
                          + " — records retained", killed, notes)
        return result(Outcome.STOPPED, "; ".join(notes) if notes else "no owned process", killed)

    def _cap_start_log(self, log: Path) -> None:
        try:
            runtime_fs.cap_start_log(self.paths, log)
        except Exception as exc:                   # never let the cap block a start
            try:
                with runtime_fs.open_log_append(self.paths, log) as fh:
                    fh.write(f"[lhpc] start-log cap skipped for {log.name}: {exc}\n".encode())
            except Exception:
                pass

    def start_log(self, comp: Component, band: str = "", rid: str = "") -> Path | None:
        """The captured process log for `comp`, band-aware. A start on a radio writes `start-<id>-<band>-<rid>.log`
        (item 16, radio_start.start_log_name); a band-agnostic one writes `start-<id>.log`. Resolution order:

          1. the EXACT log of radio `rid`, or of the band's first radio, when the caller knows the band;
          2. else the NEWEST `start-<id>-*.log` — a band-less caller (`lhpc logs`, the GUI "logs"
             link) has no band to offer and must not come up empty for a banded component;
          3. else the band-agnostic name `start-<id>.log` (what a band-less start writes).

        Returns None when nothing exists. Symlinked entries are skipped (`runtime_fs.tail` would
        refuse them anyway); the read stays no-follow.
        """
        d = self.logs_dir()
        if band:
            p = d / radio_start.start_log_name(comp.id, band, rid or "".join(radio_start.band_rids(self.paths, band)[:1]))
            if p.is_file():
                return p
            if rid:
                return None                 # G1-C21 note 3: a named radio's log, never another radio's
        prefix = f"start-{comp.id}-"
        newest: Path | None = None
        newest_mtime = -1.0
        try:
            entries = runtime_fs.scandir_nofollow(self.paths, d)
        except (OSError, PathContainmentError):
            entries = []
        for name, is_symlink in entries:
            if (is_symlink or not name.startswith(prefix) or not name.endswith(".log")
                    or name.endswith(".prev.log")      # the cap's older half, never the live log
                    or not self._owns(comp.id, name[len("start-"):-len(".log")])):   # not another component's
                continue
            p = d / name
            try:
                mtime = p.stat().st_mtime
            except OSError:                       # vanished between scandir and stat
                continue
            if mtime > newest_mtime:
                newest, newest_mtime = p, mtime
        if newest is not None:
            return newest
        plain = d / f"start-{comp.id}.log"
        return plain if plain.is_file() else None

    def _owns(self, comp_id: str, tail: str) -> bool:
        """Whether a job log whose name after `<kind>-` is `tail` (no .log) is `comp_id`'s: the LONGEST known
        component id that is `tail` or starts it at a "-" boundary owns it (start-<c>-433-r1, post-<c>-<pid>-<ns>,
        build-<c>-2 are <c>'s; build-meshtastic-web is meshtastic-web's, never meshtastic's)."""
        ids = {comp_id} | {c.id for s in self.stacks for c in s.components}
        return max((i for i in ids if tail == i or tail.startswith(i + "-")), key=len, default="") == comp_id

    _INSTALL_LOG = r"(auto-install-[0-9a-f]{32}-)?(adopt|build|test)-%s(-[0-9]+)?\.log"

    def install_log(self, comp_id: str) -> str:
        """UI-REORG c13 (his OPEN-UX2-2 = A): the file name of `comp_id`'s NEWEST (mtime) install log -- its clone
        (`adopt-`), build or host-test log, an auto-install run's included -- or "" (start/post logs never)."""
        pat = re.compile(self._INSTALL_LOG % re.escape(comp_id))
        try:
            entries = runtime_fs.scandir_nofollow(self.paths, self.logs_dir())
        except (OSError, PathContainmentError):
            return ""
        newest, newest_mtime = "", -1.0
        for name, is_symlink in entries:
            if is_symlink or not pat.fullmatch(name):
                continue
            try:
                mtime = (self.logs_dir() / name).stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest, newest_mtime = name, mtime
        return newest

    def _newest_job_log(self, comp_id: str,
                        kinds=("start", "build", "test", "post", "adopt")) -> Path | None:
        """The NEWEST (by mtime) non-symlink `<kind>-<comp_id>[-*].log` across the given job kinds —
        so `lhpc logs <comp>` names the SAME file the newest job actually wrote (a running start log,
        a fresh build/host-test log, a detached post-start runner's `post-<comp>-<pid>-<ns>.log`, or
        a source-adoption `adopt-<comp>.log`), never a stale unsuffixed sibling from a prior run.
        Every one of these is a file a `[log] … tail -f` line may have announced — `lhpc logs` must
        resolve to that same newest file."""
        d = self.logs_dir()
        try:
            entries = runtime_fs.scandir_nofollow(self.paths, d)
        except (OSError, PathContainmentError):
            return None
        newest, newest_mtime = None, -1.0
        for name, is_symlink in entries:
            if is_symlink or not name.endswith(".log") or name.endswith(".prev.log"):
                continue                          # (the cap's older half is never the newest job log)
            stem = name[:-4]                      # drop ".log"
            if not any(stem.startswith(k + "-") and self._owns(comp_id, stem[len(k) + 1:]) for k in kinds):
                continue
            p = d / name
            try:
                mtime = p.stat().st_mtime
            except OSError:                       # vanished between scandir and stat
                continue
            if mtime > newest_mtime:
                newest, newest_mtime = p, mtime
        return newest

    def logs(self, comp: Component, lines: int = 200, rid: str = "") -> tuple[str, list[str]]:
        for path in comp.log_paths:
            p = Path(path)
            if p.exists():
                return str(p), tail_log(p, lines)
        # A radio's caller (the log page's ?radio=, W4) wants that instance's start log; a radio-less
        # `lhpc logs <comp>` wants the NEWEST job log across start/build/test — so it resolves to the
        # very file a just-finished build wrote, matching the [log] line the job announced.
        from . import radios
        band = next((r.band for r in radios.load(self.paths).radios if r.id == rid), "") if rid else ""
        job_log = self.start_log(comp, band, rid) if band else self._newest_job_log(comp.id)
        if job_log is not None:
            # runtime-owned log -> no-follow tail through the authoritative API.
            return str(job_log), runtime_fs.tail(self.paths, job_log, lines)
        return "", []

    # -- host test ---------------------------------------------------------

    def spawn_job(self, name: str, argv: list[str], cwd: str | None,
                  env: dict | None = None):
        """Run a structured argv (shell=False) detached, streaming combined output to
        logs/<name>.log. The log is created/truncated WITHOUT following a symlink leaf
        (P0.3): if it cannot be created safely the job does not start (returns
        (None, None)). Returns (log_name, pid) or (None, None)."""
        try:
            safe_name = validators.path_component(name, field="job log")
            log = self.paths.under("logs", f"{safe_name}.log")     # contained leaf
        except (validators.ValidationError, PathContainmentError):
            return None, None
        try:
            # Descriptor-anchored create/truncate (O_NOFOLLOW, parent walked by dir_fd):
            # fresh log per run, never through a symlinked leaf OR a swapped parent.
            runtime_fs.open_log_truncate(self.paths, log).close()
        except (OSError, PathContainmentError):
            return None, None           # cannot safely create the log -> don't spawn
        full_env = {**os.environ, **env} if env else None
        cwd = cwd if (cwd and os.path.isdir(cwd)) else None   # absent source -> run from cwd, log the failure
        try:
            pid = self._spawn(argv, log, cwd=cwd, env=full_env)
        except (OSError, PathContainmentError):
            return None, None
        return log.name, pid

    TEST_TIMEOUT_S = 600.0      # default host-test timeout; hardware-realistic for a modest Pi. A
                                # known-slow suite overrides it with a manifest `test_timeout`.

    def host_test(self, comp: Component, timeout: float | None = None,
                  log_base: str | None = None, should_cancel=None, on_log_open=None) -> JobResult | None:
        # `log_base` (auto-install driver) overrides the default `test-<comp.id>` job/log name
        # with a RUN-SPECIFIC one, so a run's test log never collides with a prior run's.
        # `should_cancel` (auto-install Abort) is polled while the test runs — like build().
        # Timeout precedence mirrors build(): explicit arg > manifest `test_timeout` > TEST_TIMEOUT_S.
        base = log_base or f"test-{comp.id}"
        if not comp.test_argv:
            return None
        eff_timeout = timeout if timeout is not None else (comp.test_timeout or self.TEST_TIMEOUT_S)
        src = str(self.source_dir(comp))
        try:
            argv = commands.build_step_argv({"argv": list(comp.test_argv)},
                                            self.system.runner, str(self.paths.runtime_root), src)
        except commands.CommandError as exc:
            return JobResult(name=base, state=JobState.FAILED,
                             returncode=1, log_path="", tail=[str(exc)])
        return run_job(self.system.runner, name=base, argv=argv, paths=self.paths,
                       cwd=src, logs_dir=self.logs_dir(), timeout=eff_timeout,
                       should_cancel=should_cancel, on_log_open=on_log_open,
                       low_priority=True)

    # -- daemon readiness + bounded TX test --------------------------------

    # The daemon's raw data socket (daemon_protocol.h), resolved /run/loraham → /tmp by the same rule as the CONF
    # socket (`daemon_control.conf_socket`): the band's radio's `lora-<rid>.sock` at stage L5 (W3), else 0.13.x's.
    def raw_socket(self, band: str) -> str:
        from .daemon_control import _prefer_run_socket
        key = radio_start.socket_key(self.paths, band)
        if not key:                                                    # ledger L27: the list names no one radio
            return ""
        name = f"lora-{key}" if key != band else f"lora{band}"
        return _prefer_run_socket(f"/run/loraham/{name}.sock", f"/tmp/{name}.sock")

    def _stats_txok(self, band: str) -> int | None:
        """Read the daemon's TXOK counter through the ONE bounded CONF parser
        (`daemon_control._query`): an oversized/malformed/truncated STATS response
        fails closed to None rather than being parsed raw (P0.4)."""
        from . import daemon_control
        try:
            stats = daemon_control._query(self.system, radio_start.socket_key(self.paths, band), b"GET STATS\n", "STATS")
        except (OSError, ValueError):                                  # ValueError: no socket (InvalidBand, L27)
            return None
        val = stats.get("TXOK")
        if val is None:
            return None
        try:
            return int(val)
        except ValueError:
            return None

    def plan_tx_test(self, stack_id: str, band: str, payload: str) -> TxTestPlan:
        return TxTestPlan(
            stack=stack_id, component=f"loraham-daemon ({band})", band=band,
            parameters="daemon-managed CAD/LBT; single frame",
            payload=payload,
        )

    def run_daemon_tx_test(self, band: str, payload: str) -> TxTestResult:
        """Send exactly one frame on `band` via the daemon's raw socket and verify
        TXOK++ via its CONF STATS. Real RF. The caller MUST confirm and ensure a
        dummy load is attached."""
        if (why := radio_start.socket_refusal(self.paths, band)):      # ledger L27: never the 0.13.x band socket
            return TxTestResult(False, band, None, None, f"refused: {why}")
        before = self._stats_txok(band)
        try:
            # Raw data socket: bytes written are transmitted as one LoRa frame.
            # Fire-and-forget — the data socket transmits but sends no reply.
            self.system.unix.send(self.raw_socket(band), payload.encode(), 2.0)
        except OSError as exc:
            return TxTestResult(False, band, before, None, f"send failed: {exc}")
        # CAD/LBT can hold a frame for several seconds before it goes out, so poll
        # the TXOK counter rather than sampling once after a fixed wait.
        after = before
        for _ in range(self.TX_TEST_POLLS):
            time.sleep(self.TX_TEST_POLL_S)
            after = self._stats_txok(band)
            if before is not None and after is not None and after > before:
                break
        ok = before is not None and after is not None and after > before
        return TxTestResult(
            ok=ok, band=band, txok_before=before, txok_after=after,
            detail=("TXOK incremented — one frame transmitted"
                    if ok else "TXOK did not increment (see daemon log)"),
            evidence={"txok_before": str(before), "txok_after": str(after),
                      "payload": payload},
        )
