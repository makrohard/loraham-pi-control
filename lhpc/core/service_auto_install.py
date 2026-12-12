"""auto-install driver: gates, claim, log streaming, markers, reconciliation.

Mixin of ControllerService (state/constants on the facade). Adapters import lhpc.core.services only."""
from __future__ import annotations

import contextlib
import os
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from . import binary_extras, instances, jobs, runtime_fs, stable_lane, validators
from . import lifecycle as lifecycle_mod
from .abortflag import AbortFlag
from .lifecycle import GUI_MISSING_HINT
from .model import RunState
from .paths import PathContainmentError
from .service_base import (
    ActionResult,
    AdmissionRefused,
    SourceTxnBlocked,
    admission_refusal,
)
from .snapshot_memo import invalidates_snapshot

# ---- cooperative Abort (shared AbortFlag): the detached driver installs SIGTERM/SIGINT handlers
# that ONLY set a flag via `_auto_install_abort.request` (signal-safe, no I/O); the driver polls it
# between stacks and threads it into each build/test as `should_cancel`. The web Abort route SIGTERMs
# the driver pid only. A distinct instance from HMAC's ⇒ the two features abort independently. ----
_auto_install_abort = AbortFlag()

# The ONE recovery verb, named in every acknowledgement-required refusal so a headless operator is
# never left to reverse-engineer which of the three leftover state files (reservation / lease /
# marker) to delete. `lhpc auto-install --recover` clears them all in one acknowledged action;
# `--confirm-orphan` is the explicit confirmation for an unproven-child (ORPHAN RISK) run.
_RECOVER_CMD = "lhpc auto-install --recover"


def _recover_cmd_hint(reason: str) -> str:
    """Append the exact recovery command to a refusal that requires acknowledgement (the only ones
    that contain 'acknowledge'); leave 'in progress'/'already reserved' live-run reasons and "" as
    they are. ORPHAN-RISK refusals additionally name --confirm-orphan."""
    if not reason or "acknowledge" not in reason:
        return reason
    flag = " --confirm-orphan" if "ORPHAN RISK" in reason else ""
    return f"{reason} — run `{_RECOVER_CMD}{flag}` to clear it (or acknowledge in the web console)"


@dataclass(frozen=True)
class StackWork:
    """The DISJOINT work lists for one auto-install row.

    Carrying a single mixed component list and re-filtering it at each use is how a source-less
    component reached source-only machinery (grouping, path resolution, adoption,
    update, transactions) and blew up on `c.source.path`. The partition is explicit instead:
    ONLY `source` may enter that machinery, `build` drives the build phase, `test` the host-test
    phase. A stack may legitimately have all three empty (a purely package-managed stack), which
    is a valid row — never a reason to drop it from the run."""

    source: tuple = ()      # components with a managed source (adopt / update / transaction)
    build: tuple = ()       # components with build steps (managed artifacts)
    test: tuple = ()        # components with host tests

    skipped: tuple = ()     # components excluded up-front (unavailable GUI deps) — NOT installed

    @classmethod
    def of(cls, stack, skip=()) -> StackWork:
        """`skip` names components excluded from ALL THREE lists. It is applied HERE, in the
        immutable planning partition, so the exclusion happens before source paths are collected,
        before any lock is taken and before any mutation — never by letting a build fail later."""
        skip = frozenset(skip or ())
        comps = tuple(c for c in stack.components if c.id not in skip)
        return cls(source=tuple(c for c in comps if c.source),
                   build=tuple(c for c in comps if c.build_steps),
                   test=tuple(c for c in comps if c.test_argv),
                   skipped=tuple(c.id for c in stack.components if c.id in skip))


class AutoInstallOpsMixin:

    AUTO_INSTALL_OP = "auto-install"

    # Keep in sync with COMPLOG_MAX in static/auto_install.js (the live window's scrollback cap, 1.5 MB):
    # a historical seed must not be larger than what the live view would keep.
    _COMPLOG_SEED_MAX_BYTES = 1_500_000
    _COMPLOG_SEED_MAX_READS = 512            # hard iteration bound (normal runs drain in <10 reads)

    def auto_install_status(self) -> dict | None:
        """Tri-state run state for GETs (file + /proc only, never mutates): None (absent),
        {"unsafe": True, reason}, or the marker dict — with a preparing/running marker
        whose identity-tracked job is provably GONE presented as `interrupted`."""
        from . import auto_install as ai_mod
        state, d = ai_mod.read_marker(self._paths)
        if state == "absent":
            return None
        if state == "unsafe":
            return {"unsafe": True, "reason": d["reason"]}
        if d["state"] in ("preparing", "running"):
            job = ai_mod.log_name_for(d["run_id"]) + ".log"
            if not self.log_running("all", job=job):
                d = dict(d, state="interrupted", derived_interrupted=True)
        return d

    def auto_install_running(self) -> bool:
        st = self.auto_install_status()
        return bool(st and not st.get("unsafe")
                    and st.get("state") in ("preparing", "running"))

    def _auto_install_bootstrap_refusal(self) -> ActionResult:
        return ActionResult(
            ok=False,
            summary="Runtime root is not bootstrapped yet.",
            details=[f"Run 'lhpc bootstrap' to create {self._paths.runtime_root}."],
            next_commands=["lhpc bootstrap"],
        )

    def _auto_install_gate(self) -> str:
        """Typed reason a NEW auto-install run must not start; "" when clear — with the exact
        recovery COMMAND appended to any acknowledgement-required refusal: `lhpc auto-install
        --recover` clears every leftover state file in one acknowledged action, and naming it HERE
        means every consumer (start refusal, doctor, dashboard, status) tells the operator how."""
        return _recover_cmd_hint(self._auto_install_gate_raw())

    def _auto_install_gate_raw(self) -> str:
        """The typed reason itself. A DEAD lease, a dead/foreign auto-install-start reservation, and
        an interrupted/unsafe marker are all MUTATION-BLOCKING until explicitly acknowledged."""
        from . import auto_install as ai_mod
        from . import procident
        rstate, res = ai_mod.read_reservation(self._paths)
        if rstate == "unsafe":
            return ("the auto-install-start reservation is unreadable or malformed — acknowledge "
                    "(recover) it before starting a new run")
        if rstate == "valid":
            if res.get("phase") == "spawning":
                # `spawning` is an IN-LOCK transition only: a persisted record is always
                # recovery evidence, never a live web-server-owned run.
                if res.get("child") == "none":
                    return ("a previous auto-install start did not complete (no child process "
                            "remains) — acknowledge (recover) it before starting a "
                            "new run")
                return ("a previous auto-install start may have spawned a child that was never "
                        "confirmed (ORPHAN RISK"
                        f"{', pid ' + str(res.get('pid')) if res.get('pid', 0) > 1 else ''}"
                        ") — inspect/terminate any such process, then acknowledge "
                        "(recover) with the confirmation")
            if res.get("phase") == "orphan-risk":
                return ("a previous auto-install start left a child whose termination could not "
                        f"be proven (ORPHAN RISK{', pid ' + str(res.get('pid')) if res.get('pid', 0) > 1 else ''}"
                        f"): {res.get('reason', '')} — inspect/terminate the process, "
                        "then acknowledge (recover) with the confirmation")
            if procident.identity_matches(res.get("ident", {}), res.get("pid", -1)):
                return "an auto-install run is already reserved/in progress"
            return ("a previous auto-install start died holding its reservation — acknowledge "
                    "(recover) it before starting a new run")
        lstate, lease = ai_mod.read_lease(self._paths)
        if lstate == "unsafe":
            return ("the auto-install-operation lease is unreadable or malformed — acknowledge "
                    "(recover) it before starting a new run")
        if lstate == "valid":
            if procident.identity_matches(lease.get("ident", {}), lease.get("pid", -1)):
                return "an auto-install run is already in progress (lease held)"
            return ("a previous auto-install run died while holding its operation lease — "
                    "acknowledge (recover) it before starting a new run")
        st = self.auto_install_status()
        if st is None:
            return ""
        if st.get("unsafe"):
            return ("the auto-install run state is unreadable or malformed — acknowledge "
                    "(recover) it before starting a new run")
        if st["state"] in ("preparing", "running"):
            return "an auto-install run is already in progress"
        if st["state"] == "interrupted":
            return ("the previous auto-install run was interrupted — acknowledge (recover) it "
                    "before starting a new run")
        if st["state"] == "unsafe":
            return ("the previous auto-install run stopped with process cessation UNPROVEN — "
                    "acknowledge (recover) it before starting a new run")
        return ""

    def _auto_install_claim(self, run_id: str) -> str:
        """Claim (or, for a manual CLI run, create) the auto-install-start reservation for this
        driver process under the dedicated auto-install-start lock. Returns "" when the slot is
        bound to us, else a typed refusal. Handles every reservation state fail-closed."""
        from . import auto_install as ai_mod
        from . import procident, reslock
        ident = procident.proc_identity(os.getpid()) or {}
        if not procident.identity_complete(ident):
            return "auto-install run refused: process identity incomplete"
        try:
            with reslock.operation_lock(self._paths, "auto-install-start", "auto-install", ""):
                rstate, res = ai_mod.read_reservation(self._paths)
                if rstate == "unsafe":
                    return _recover_cmd_hint(
                        "the auto-install-start reservation is unreadable or malformed — "
                        "acknowledge (recover) it before starting a new run")
                if rstate == "valid":
                    if res.get("run_id") != run_id:
                        if procident.identity_matches(res.get("ident", {}),
                                                      res.get("pid", -1)):
                            return "an auto-install run is already reserved/in progress"
                        return _recover_cmd_hint(
                            "a previous auto-install start died holding its reservation — "
                            "acknowledge (recover) it before starting a new run")
                    # OUR run_id: the slot must be in phase `spawned` and bound to
                    # EXACTLY THIS process — a foreign or stale reservation is never
                    # overwritten by a claim.
                    if res.get("phase") != "spawned":
                        return ("the auto-install-start reservation is not in the spawned phase "
                                "— refusing to claim (stale or foreign slot)")
                    if not (res.get("pid") == os.getpid()
                            and procident.identity_matches(res.get("ident", {}),
                                                           os.getpid())):
                        return ("the auto-install-start reservation is bound to a different "
                                "process — refusing to claim a foreign slot")
                    if not ai_mod.bind_reservation(self._paths, run_id,
                                                     os.getpid(), ident, "claimed"):
                        return ("the auto-install-start reservation could not be claimed — "
                                "refusing to run unbound")
                    return ""
                # absent -> manual CLI start: gate, then create our own reservation
                gate = self._auto_install_gate()
                if gate:
                    return f"Refusing to start the auto-install run: {gate}"
                ok, why = ai_mod.write_reservation(self._paths, run_id,
                                                     os.getpid(), ident,
                                                     phase="claimed")
                return "" if ok else f"auto-install run refused: {why}"
        except reslock.ResourceBusy:
            return "an auto-install start is already in progress (start lock contended)"

    def auto_install_recovery_reason(self) -> str:
        """SAFE-SIDE recovery signal for GET rendering: the typed reason acknowledgement
        is required — derived from DEAD/UNSAFE reservation or lease evidence and from
        unsafe/interrupted run markers, EVEN when the run marker is absent or terminal.
        "" when nothing blocks. File + /proc reads only; never mutates."""
        gate = self._auto_install_gate()
        if gate and "acknowledge" in gate:
            return gate
        return ""

    def auto_install_log_chunk(self, run_id: str, offset: int) -> dict:
        """Byte-capped, cursor-based read of the primary run log for the run view. The
        filename is derived EXCLUSIVELY from the validated run_id (marker log fields are
        never opened); offsets are bounded non-negative ints. File-only, no-follow.

        FULLY FAIL-CLOSED (never raises through a GET route): path CONSTRUCTION (`under`
        can raise PathContainmentError when `logs/` is an escaping symlink), the no-follow
        parent walk, the O_NOFOLLOW open, and fstat/lseek/read are ALL guarded, and the
        whole body is wrapped as a backstop. An escaping/symlinked/non-regular/unreadable
        log yields bounded safe `error` data — the external target is never followed or
        read. Both /auto-install and /api/auto-install stay GET-safe (HTTP 200)."""
        import stat as stat_mod

        from . import auto_install as ai_mod
        try:
            try:
                name = ai_mod.log_name_for(run_id) + ".log"
            except ValueError:
                return {"error": "invalid run id", "offset": 0, "data": ""}
            if not isinstance(offset, int) or offset < 0 or offset > (1 << 40):
                return {"error": "invalid offset", "offset": 0, "data": ""}
            fd = -1
            try:
                # Path CONSTRUCTION is inside the guard: `under` raises
                # PathContainmentError for an escaping/symlinked `logs/` parent.
                path = self._paths.under("logs", name)
                with runtime_fs._walk_parent(self._paths, path, create=False) as (pfd, leaf):
                    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=pfd)
            except FileNotFoundError:
                return {"offset": 0, "data": "", "size": 0}
            except (OSError, PathContainmentError, ValueError) as exc:
                return {"error": f"log unreadable ({exc})", "offset": 0, "data": ""}
            try:
                stt = os.fstat(fd)
                if not stat_mod.S_ISREG(stt.st_mode):
                    return {"error": "log is not a regular file",
                            "offset": 0, "data": ""}
                size = stt.st_size
                if offset > size:
                    offset = 0                   # truncated/new run: client restarts
                os.lseek(fd, offset, os.SEEK_SET)
                data = os.read(fd, 64 * 1024)    # byte cap per poll
                return {"offset": offset + len(data),
                        "data": data.decode("utf-8", "replace"), "size": size}
            except OSError as exc:
                return {"error": f"log unreadable ({exc})", "offset": 0, "data": ""}
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        except Exception:
            return {"error": "run log temporarily unavailable", "offset": 0, "data": ""}

    def _auto_install_component_log_list(self, st) -> list:
        """The run's ordered (title, filename) component build/test logs read DIRECTLY
        from the marker's DURABLE, run-owned `component_logs` — recorded in exact creation
        order as each log was about to be written under a RUN-SPECIFIC name. Membership and
        order come ONLY from this list; there is NO mtime/timestamp/glob/manifest inference,
        so a prior run's generic log can never appear, the list is append-only (a new log
        only ever extends the end), and identical timestamps are irrelevant. Fail-closed:
        `auto-install.component_logs` validates each entry's run-id-bound filename and SKIPS (never
        raises on) any malformed/foreign one — the browser never influences this list."""
        from . import auto_install as ai_mod
        return ai_mod.component_logs(st)

    @staticmethod
    def _auto_install_log_frame(title: str, path: str) -> str:
        """The optical separator between streamed logs: an ASCII frame naming the
        component/log and its path."""
        width = 74
        def row(text: str) -> str:
            return "| " + text[:width - 4].ljust(width - 4) + " |"
        bar = "+" + "=" * (width - 2) + "+"
        return f"\n{bar}\n{row(title)}\n{row(path)}\n{bar}\n"

    def _read_named_log_chunk(self, fname: str, offset: int, cap: int) -> tuple:
        """Descriptor-safe, O_NOFOLLOW, byte-capped read of logs/<fname> from offset:
        returns (raw_byte_count, text, size); (-1, "", 0) when unreadable. FAIL-CLOSED:
        path CONSTRUCTION (`under` can raise PathContainmentError), the no-follow parent
        walk, and open/stat/read are ALL inside the guard; `fname` must additionally be a
        single safe leaf. A symlinked/escaping/malformed logs parent or leaf yields the
        unreadable sentinel — it is never followed and never raised to the caller."""
        import stat as stat_mod
        fd = -1
        try:
            # Defense-in-depth: even though marker entries are already run-id-validated,
            # never build a path from a name with separators/`..`/NULs.
            validators.path_component(fname, field="component log")
            path = self._paths.under("logs", fname)
            with runtime_fs._walk_parent(self._paths, path, create=False) as (pfd, leaf):
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=pfd)
        except FileNotFoundError:
            # ABSENT: the log leaf does not exist YET. An auto-install component's step logs are
            # registered in the marker before they are created (created one at a time as
            # the build runs), so an absent leaf is a FUTURE log — distinct from an unsafe
            # one, and the stream must WAIT at it, never frame or advance past it.
            return (-2, "", 0)
        except (OSError, PathContainmentError, ValueError, validators.ValidationError):
            return (-1, "", 0)                    # UNSAFE: present but symlink/non-regular/escaping
        try:
            stt = os.fstat(fd)
            if not stat_mod.S_ISREG(stt.st_mode):
                return (-1, "", 0)
            size = stt.st_size
            if offset > size:
                return (0, "", size)
            os.lseek(fd, offset, os.SEEK_SET)
            data = os.read(fd, cap)
            return (len(data), data.decode("utf-8", "replace"), size)
        except OSError:
            return (-1, "", 0)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def auto_install_component_log_chunk(self, run_id: str, index: int, offset: int) -> dict:
        """LIVE sequential stream over the run's DURABLE, run-owned component build/test
        logs (from the marker, run-id-bound): cursor = (index, byte offset) into that
        ordered list; each log begins with its ASCII-framed title, and a DRAINED log
        advances to the next. Stateless, GET-safe, byte-capped, NO mutation, NO network.

        FAIL-CLOSED (never raises through a GET route): the whole body is wrapped; an
        UNREADABLE log leaf (symlinked/malformed/escaping) is framed once with a bounded
        '[log unavailable — unsafe or unreadable]' notice and skipped if a successor
        exists, else surfaced as an explicit safe `error` — the browser is never given a
        500 and no unsafe evidence is followed or trusted."""
        try:
            st = self.auto_install_status()
            if (not st or st.get("unsafe") or st.get("run_id") != run_id
                    or not isinstance(index, int) or index < 0 or index > 4096
                    or not isinstance(offset, int) or offset < 0 or offset > (1 << 40)):
                return {"index": 0, "offset": 0, "data": ""}
            logs = self._auto_install_component_log_list(st)
            parts = []
            error = ""
            budget = 512 * 1024                  # keep up with verbose builds (PIO)
            hops = 0
            while index < len(logs) and budget > 0 and hops < 8:
                hops += 1
                title, fname = logs[index]
                nbytes, text, size = self._read_named_log_chunk(fname, offset, budget)
                if nbytes == -2:
                    # ABSENT: this log's step has not run yet — the live frontier. WAIT
                    # here (no frame, no advance); it is framed with its first bytes once
                    # created. This is what stops (a) re-framing the last registered step
                    # every poll and (b) skipping earlier steps before their content exists.
                    break
                if nbytes == -1:
                    # UNSAFE leaf (present but symlink/non-regular/escaping): frame a
                    # bounded notice ONCE, then advance past it if a successor exists
                    # (never stall, never follow it); no successor -> explicit safe error.
                    if offset == 0:
                        parts.append(self._auto_install_log_frame(
                            title, f"logs/{fname} — [log unavailable — unsafe or "
                                   f"unreadable]"))
                    if index < len(logs) - 1:
                        index += 1
                        offset = 0
                        continue
                    error = "a component log is unavailable (unsafe or unreadable)"
                    break
                if nbytes:
                    # The frame is emitted EXACTLY ONCE per file — with its first bytes
                    # (never for a still-empty live tail, which would re-frame each poll).
                    if offset == 0:
                        parts.append(self._auto_install_log_frame(title, f"logs/{fname}"))
                    parts.append(text)
                    offset += nbytes
                    budget -= nbytes
                    continue                     # maybe more of THIS file next loop
                # DRAINED (nbytes == 0, at EOF). Advance to the next log ONLY once the
                # successor actually EXISTS — because logs are created sequentially, a
                # created successor proves THIS step finished. If the successor is still
                # absent, THIS file is the live frontier: wait for more of it rather than
                # advancing past a step that may still be producing output.
                if offset >= size and index < len(logs) - 1:
                    succ_present = self._read_named_log_chunk(
                        logs[index + 1][1], 0, 1)[0] != -2
                    if succ_present:
                        if offset == 0:
                            # A COMPLETE empty file: frame it once while passing over it.
                            parts.append(self._auto_install_log_frame(title, f"logs/{fname}"))
                        index += 1               # drained and a successor exists
                        offset = 0
                        continue
                break                            # live tail / frontier: wait for more bytes
            out = {"index": index, "offset": offset, "data": "".join(parts)}
            if error:
                out["error"] = error
            return out
        except Exception:
            return {"index": 0, "offset": 0, "data": "",
                    "error": "component-log stream temporarily unavailable"}

    def auto_install_component_log_seed(self, run_id: str) -> str:
        """SERVER-SIDE seed of the historical component-log window (the '#ai-complog' second
        window): a bounded DRAIN of the live `auto_install_component_log_chunk` cursor API for a FINISHED
        run, so it inherits that method's run-id validation, safe no-follow reads, ASCII framing and
        unsafe-leaf handling (it never opens component logs / paths itself). Terminates when the
        cursor stops advancing (the chunk API exposes no explicit done flag — for a terminal run this
        coincides with empty data) or on a returned `error`. Hard-bounded by BOTH a byte cap and a
        read-count cap; front-trims with a visible notice on overflow. Fail-closed: returns "" (or the
        framed diagnostic the chunk API already produced) — never raises through a GET."""
        parts: list[str] = []
        total = 0
        index, offset = 0, 0
        truncated_reads = False
        try:
            for _ in range(self._COMPLOG_SEED_MAX_READS):
                chunk = self.auto_install_component_log_chunk(run_id, index, offset)
                data = chunk.get("data", "")
                if data:
                    parts.append(data)
                    total += len(data)
                ni, no = chunk.get("index", index), chunk.get("offset", offset)
                if chunk.get("error"):
                    break                                   # diagnostic already in `data`; stop
                if ni == index and no == offset:            # cursor did not advance -> drained
                    break
                index, offset = ni, no
                if total >= self._COMPLOG_SEED_MAX_BYTES:
                    break
            else:
                truncated_reads = True                      # exhausted the read cap without draining
        except Exception:
            return "".join(parts)
        seed = "".join(parts)
        if len(seed) > self._COMPLOG_SEED_MAX_BYTES:        # front-trim, keep the tail (matches auto_install.js)
            keep = self._COMPLOG_SEED_MAX_BYTES - 200_000
            cut = len(seed) - keep
            nl = seed.find("\n", cut)
            seed = "[… older output trimmed …]\n" + seed[(nl + 1) if nl >= 0 else cut:]
        if truncated_reads:
            seed += "\n[… stream truncated (read cap) …]\n"
        return seed

    @invalidates_snapshot
    def auto_install_ack(self, confirm_orphan: bool = False) -> ActionResult:
        """EXPLICIT recovery/acknowledgement of dead/unsafe auto-install state, SERIALIZED with
        launches: the dedicated auto-install-start lock is held from the liveness re-validation
        of reservation/lease/marker/job through the archival of every auto-install runtime leaf
        (LOCK ORDER: auto-install-start -> source-txn index; no code path acquires them in the
        reverse order). A start racing this either completed first — then the LIVE
        reservation/lease makes this refuse — or waits on the lock and starts fresh
        afterwards. A live run's evidence is NEVER archived."""
        from . import auto_install as ai_mod
        from . import procident, reslock
        inst = self._installer()
        try:
            with reslock.operation_lock(self._paths, "auto-install-start", "auto-install-ack", ""):
                lstate, lease = ai_mod.read_lease(self._paths)
                if lstate == "valid" and procident.identity_matches(
                        lease.get("ident", {}), lease.get("pid", -1)):
                    return ActionResult(False, "Cannot acknowledge: the auto-install run is "
                                        "still alive.")
                rstate, res = ai_mod.read_reservation(self._paths)
                needs_confirm = rstate == "valid" and (
                    res.get("phase") == "orphan-risk"
                    or (res.get("phase") == "spawning"
                        and res.get("child") != "none"))
                if needs_confirm and not confirm_orphan:
                    return ActionResult(
                        False, "Cannot acknowledge automatically: a spawned child's "
                        "termination was never proven (ORPHAN RISK"
                        + (f", pid {res.get('pid')}" if res.get("pid", 0) > 1 else "")
                        + "). Inspect/terminate the process manually, then acknowledge "
                        "WITH the explicit confirmation.")
                if rstate == "valid" \
                        and res.get("phase") not in ("orphan-risk", "spawning") \
                        and procident.identity_matches(
                        res.get("ident", {}), res.get("pid", -1)):
                    return ActionResult(False, "Cannot acknowledge: the auto-install start is "
                                        "still alive (reservation held by a live "
                                        "process).")
                st = self.auto_install_status()
                if st and not st.get("unsafe") and st["state"] in ("preparing",
                                                                   "running"):
                    return ActionResult(False, "Cannot acknowledge: the auto-install run is in "
                                        "progress.")
                # A VALID marker in `unsafe` state (process cessation UNPROVEN) is NEVER blindly
                # archived (mirror service_hmac.hmac_apply_recover): `session-unverified` clears only
                # once the session is PROVEN ceased; escaped-or-output / unknown-scope / an
                # unreconstructable identity need the explicit post-inspection confirmation.
                if st and not st.get("unsafe") and st.get("state") == "unsafe":
                    import os

                    from . import proctree
                    token = proctree.reconstruct_token(st.get("session_ident"))
                    if st.get("unsafe_scope") == "session-unverified" and token is not None:
                        if not proctree.session_ceased(token, os.getpid()):
                            return ActionResult(False, "Cannot acknowledge: the build/test session is "
                                                "STILL alive (or unprovable) — inspect/terminate it "
                                                "(ps), then retry.")
                    elif not confirm_orphan:
                        return ActionResult(False, "Cannot acknowledge automatically: a build/test "
                                            "process's termination was never proven. Inspect/terminate "
                                            "any surviving process, then acknowledge WITH the explicit "
                                            "confirmation.")
                with reslock.operation_lock(self._paths, inst._index_key(),
                                            "auto-install-ack", ""):
                    inst._recover_scan()
                    if inst._pending_journals():
                        return ActionResult(False, "Cannot acknowledge: an unresolved "
                                            "source transaction journal exists — "
                                            "resolve it first (see lhpc status).")
                    ok1, d1 = ai_mod.archive(self._paths, ai_mod.MARKER, "run")
                    ok2, d2 = ai_mod.archive(self._paths, ai_mod.LEASE, "lease")
                    ok3, d3 = ai_mod.archive(self._paths, ai_mod.RESERVATION,
                                               "start")
                    # the per-stack plan is transient (not archived) — drop the dead run's copy
                    pstate, pdata = ai_mod.read_plan(self._paths)
                    if pstate != "absent":
                        ai_mod.clear_plan(self._paths, (pdata or {}).get("run_id", ""))
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Cannot acknowledge: {busy}")
        ok = ok1 and ok2 and ok3
        return ActionResult(ok, "auto-install run state acknowledged and archived." if ok else
                            "Acknowledgement INCOMPLETE.",
                            details=[f"  marker: {d1}", f"  lease: {d2}",
                                     f"  reservation: {d3}"])

    @invalidates_snapshot
    def auto_install_abort(self, run_id: str) -> ActionResult:
        """REQUEST-ONLY abort (mirrors hmac_apply_abort): validate the EXACT live run + the driver's
        reservation identity, then SIGTERM the driver pid ONLY (never killpg). Writes no marker — the
        driver's cooperative handler stops the run and records the truthful terminal state."""
        import signal

        from . import auto_install as ai_mod
        from . import procident
        if not (run_id and ai_mod.RUN_ID_RE.match(run_id)):
            return ActionResult(False, "No live auto-install run matches — nothing to abort.")
        st = self.auto_install_status()
        if not (st and not st.get("unsafe") and st.get("state") in ("preparing", "running")
                and st.get("run_id") == run_id and self.auto_install_running()):
            return ActionResult(False, "No live auto-install run matches — nothing to abort.")
        rstate, res = ai_mod.read_reservation(self._paths)
        if rstate != "valid" or res.get("run_id") != run_id:
            return ActionResult(False, "The run's launch reservation is unavailable — cannot abort.")
        pid = res.get("pid", 0)
        if not (isinstance(pid, int) and pid > 1
                and procident.identity_matches(res.get("ident", {}), pid)):
            return ActionResult(False, "The run's driver identity no longer matches — cannot abort.")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            return ActionResult(False, f"Could not signal the driver: {exc}")
        return ActionResult(True, "Abort requested — the driver is stopping the run.")

    @invalidates_snapshot
    def spawn_auto_install_job(self, selection: dict) -> tuple:
        """Spawn the detached auto-install driver (`python -u -m lhpc auto-install --yes --run-id …`) with
        an identity-tracked job marker; the per-stack `selection` is carried via the plan file, not
        argv. Returns (log_name, error)."""
        from . import auto_install as ai_mod
        if not self._paths.runtime_root_exists:
            return None, ("Runtime root is not bootstrapped yet. "
                          "Run 'lhpc bootstrap' first.")
        scope = self._auto_install_scope()
        # Normalize the submitted selection to EXACTLY the current scope, then validate authoritatively.
        norm = {st.id: {"install": bool((selection or {}).get(st.id, {}).get("install", False)),
                        "version": (selection or {}).get(st.id, {}).get(
                            "version", self.default_channel(st.id)),
                        "tests": bool((selection or {}).get(st.id, {}).get("tests", False)),
                        "tx": bool((selection or {}).get(st.id, {}).get("tx", False))}
                for st, _ in scope}
        errs = self._auto_install_selection_errors(scope, norm)
        if errs:
            return None, errs[0]
        if not any(v["install"] for v in norm.values()):
            return None, "no stacks selected"
        if (any(v["tx"] for v in norm.values())
                and not getattr(self.config().operator, "callsign", "")):
            return None, ("TX requested but no operator callsign is configured — set it "
                          "in Settings before a transmitting run")
        from . import procident, reslock
        # ONE cross-process auto-install-start critical section: gate -> plan -> reservation
        # (no-clobber, run_id-bound) -> spawn -> job claim, all under the dedicated
        # auto-install-start lock. A second concurrent POST/CLI start is refused typed BEFORE spawn.
        try:
            # LOCK ORDER #1: task admission BEFORE the auto-install-start gate, plan/reservation and
            # spawn — a self-update/uninstall in progress refuses the spawn with ZERO reservation.
            with self._admission_guard("auto-install-spawn"), \
                 reslock.operation_lock(self._paths, "auto-install-start", "auto-install", ""):
                gate = self._auto_install_gate()
                if gate:
                    return None, gate
                run_id = uuid.uuid4().hex
                ident = procident.proc_identity(os.getpid()) or {}
                if not procident.identity_complete(ident):
                    return None, "auto-install start refused: process identity incomplete"
                # Plan written UNDER the held lock, immediately BEFORE the reservation, so two
                # concurrent starts can never overwrite the single fixed plan file.
                if not ai_mod.write_plan(self._paths, run_id, norm):
                    return None, "auto-install start refused: plan could not be persisted"
                ok, why = ai_mod.write_reservation(self._paths, run_id,
                                                     os.getpid(), ident,
                                                     phase="spawning")
                if not ok:
                    ai_mod.clear_plan(self._paths, run_id)
                    return None, f"auto-install start refused: {why}"
                argv = [sys.executable, "-u", "-m", "lhpc", "auto-install", "--yes",
                        "--run-id", run_id]
                # EXCEPTION-SAFE SETTLEMENT: from here, EVERY outcome — including
                # ordinary exceptions from spawn, identity capture, rebinding, tracking,
                # orphan-risk persistence, or clearing — settles the slot into exactly
                # one durable state before the lock releases: bound to the child,
                # safely removed, or a recovery-required record. A residual `spawning`
                # record is NEVER a live web-server-owned run.

                def settle_gone(msg: str) -> str:
                    """No child was created, or its cessation is identity-PROVEN."""
                    ai_mod.clear_plan(self._paths, run_id)   # no live child will consume the plan
                    if ai_mod.clear_reservation(self._paths):
                        return msg
                    if ai_mod.mark_reservation_child(self._paths, run_id,
                                                       os.getpid(), ident, "none"):
                        return (msg + " — the reservation could not be removed; "
                                "acknowledge (recover) it before the next run")
                    return (msg + " — the reservation could not be removed or marked; "
                            "acknowledge (recover) with the confirmation")

                def settle_unproven(pid0, cident, msg: str) -> str:
                    """A child may exist and cessation is UNPROVEN: durable orphan-risk
                    evidence (child identity where available); if even that cannot be
                    persisted, the residual `spawning`+uncertain record itself is the
                    mutation-blocking evidence."""
                    if not ai_mod.write_orphan_risk(
                            self._paths, run_id, pid0 or 0,
                            msg, cident):
                        return (msg + " — ORPHAN RISK; the orphan-risk record could "
                                "not be persisted either; the residual reservation "
                                "blocks new runs; acknowledge (recover) with the "
                                "confirmation")
                    return (msg + " — ORPHAN RISK; new auto-install runs stay blocked; "
                            "inspect/terminate the process, then acknowledge "
                            "(recover) with the confirmation")

                pid = None
                child_ident = None
                try:
                    if not ai_mod.mark_reservation_child(self._paths, run_id,
                                                           os.getpid(), ident,
                                                           "uncertain"):
                        # cannot durably record spawn INTENT -> do not spawn at all
                        return None, settle_gone(
                            "auto-install start refused: spawn intent could not be recorded")
                    life = self._lifecycle()
                    ln, pid = life.spawn_job(ai_mod.log_name_for(run_id), argv,
                                             str(self._paths.runtime_root))
                    if ln is None:
                        pid = None
                        return None, settle_gone("could not spawn the auto-install run "
                                                 "(see logs)")
                    child_ident = procident.proc_identity(pid)
                    bound = (bool(child_ident)
                             and procident.identity_complete(child_ident)
                             and ai_mod.bind_reservation(self._paths, run_id, pid,
                                                           child_ident, "spawned"))
                    if bound:
                        tracked, err = self._track_or_terminate(life, ln, pid, "all",
                                                                self.AUTO_INSTALL_OP)
                        if tracked is jobs.TrackOutcome.TRACKED:
                            return ln, None
                        if tracked is jobs.TrackOutcome.TERMINATION_UNVERIFIED:
                            return None, settle_unproven(
                                pid, child_ident,
                                "job tracking failed and cessation is unproven")
                        return None, settle_gone(err)
                    # identity capture or bind failed: SIGTERM-ONLY containment via the
                    # identity-verified primitive (never a signal to an unproven pid,
                    # never SIGKILL); cessation is either PROVEN or truthfully not.
                    if life._terminate_unobserved(pid, child_ident):
                        return None, settle_gone(
                            "spawned auto-install run could not be identity-bound — SIGTERM "
                            "sent and child exit PROVEN")
                    return None, settle_unproven(
                        pid, child_ident,
                        "child identity could not be captured/bound after spawn and "
                        f"cessation is unproven (pid {pid})")
                except Exception as exc:
                    if pid is None:
                        return None, settle_gone(
                            f"auto-install start failed before any child existed ({exc})")
                    proven = False
                    try:
                        proven = life._terminate_unobserved(pid, child_ident)
                    except Exception:
                        proven = False
                    if proven:
                        return None, settle_gone(
                            f"auto-install start failed ({exc}) — SIGTERM sent and child "
                            "exit PROVEN")
                    return None, settle_unproven(
                        pid, child_ident,
                        f"auto-install start failed ({exc}) and child cessation is unproven "
                        f"(pid {pid})")
        except AdmissionRefused as _adm:
            return None, _adm.reason
        except reslock.ResourceBusy:
            return None, "an auto-install start is already in progress"

    def auto_install_dep_preflight(self, source: str = "") -> dict:
        """Per-stack install-time dependency gate across the auto-install scope, for the /auto-install page.
        Returns {"block": [{stack, name, deps}], "warn": [{stack, name, deps}]} — `block` = stacks
        that WILL BE SKIPPED (a mandatory dep of a non-optional component is missing), `warn` =
        stacks with only optional deps missing. GET-safe (install_dep_gate runs no subprocess).

        These are BUILD dependencies, so a row that installs from a binary artifact is not gated by
        them — the page must not announce a skip the run will never make. `source` is the run-wide
        channel when one is chosen; otherwise each row's own preselected default decides."""
        block, warn = [], []
        for st, _comps in self._auto_install_scope():
            if (source or self.default_channel(st.id)) == self.BINARY_CHANNEL:
                continue
            gate = self.install_dep_gate(st.id, source=source or self.default_channel(st.id))
            if gate["block"]:
                block.append({"stack": st.id, "name": st.name, "deps": gate["block"]})
            if gate["warn"]:
                warn.append({"stack": st.id, "name": st.name, "deps": gate["warn"]})
        return {"block": block, "warn": warn}

    def _auto_install_tx_capable(self, stack_id: str) -> bool:
        """The daemon is the only TX-capable auto-install stack (one bounded frame per band)."""
        return stack_id == "daemon"

    def _auto_install_stack_installed(self, st) -> bool:
        """Is this stack's managed material actually present?

        Every SOURCED component must be on disk AND every managed BUILD ARTIFACT must exist. The
        artifact half matters because `all(...)` over an empty generator is True: without it a
        source-less stack answers "installed" unconditionally, and a package-managed stack whose
        managed CLI was never provisioned reports itself complete. Mandatory RUNTIME prerequisites
        (packaged binary, device groups, SPI, no conflicting service) are checked separately by
        `_auto_install_runtime_blockers` — they are a start gate, not an install fact."""
        from . import source_fs
        work = StackWork.of(st)
        # Binary-covered components have no clone (the artifact IS the build output); their
        # readiness is decided by the physical artifact check in `is_built` alone.
        if not all(source_fs.source_present(self._paths, self._paths.resolve_source(c.source.path))
                   for c in work.source if not self.binary_covers(c.id)):
            return False
        return all(self.is_built(c) for c in work.build if not self.binary_covers(c.id))

    def _auto_install_runtime_blockers(self, st) -> list[str]:
        """Mandatory start prerequisites that are STILL unmet after provisioning — the reason a
        row must not report success merely because a venv built. Reuses the single requirement
        checker (`missing_requirements`), which already covers the packaged binary, effective
        device groups, the SPI device, the must-not-run packaged service and the managed CLI.
        A configured-but-not-yet-effective group grant is reported as needs-restart, never as
        success."""
        life = self._lifecycle()
        out: list[str] = []
        for c in instances.stack_as(self, st, instances.in_use).components:     # B1 note M7
            if getattr(c, "optional", False):
                continue
            reqs = self.start_blocking_requirements(c)
            # A gui_optional component whose GUI toolkit is absent is DROPPED by build and
            # start (headless-safe default) — the same predicate must hold here, or a Lite
            # box's auto-install reads voice as BLOCKED over the GTK headers it deliberately
            # does not install . Non-GUI requirements of such a component still block normally.
            if getattr(c, "gui_optional", False) and any(getattr(r, "gui", False)
                                                         for r in reqs):
                continue
            for req in reqs:
                pending = bool(req.groups) and life.group_grant_pending(req)
                out.append(lifecycle_mod.req_remediation(req, pending))
        return out

    def _auto_install_dep_mandatory(self, st, dep_id: str) -> bool:
        """A dependency stack is MANDATORY when a NON-optional component of `st` requires it
        (depends_on / build_requires); optional-only requirers make it a recommendation."""
        by_comp = {c.id: s.id for s in self.stacks() for c in s.components}
        for c in instances.stack_as(self, st, instances.in_use).components:     # B1 note M7
            if getattr(c, "optional", False):
                continue
            for d in tuple(c.depends_on or ()) + tuple(c.build_requires or ()):
                if by_comp.get(d) == dep_id:
                    return True
        return False

    def auto_install_rows(self) -> list:
        """Per-stack rows for the auto-install selection table: id, name, installed (EVERY sourced
        component present), testable (has a host test that does NOT require a running stack),
        tx_capable, and the dependency descriptors {stack, mandatory, ready} for the client-side
        assistance. Read-only, GET-safe."""
        scope = self._auto_install_scope()
        _ids, edges = self._auto_install_scope_edges()
        by_id = {st.id: st for st, _ in scope}
        rows = []
        for st, _comps in scope:
            testable = any(c.test_argv and not c.test_requires_running
                           for c in st.components)
            deps = []
            for dep in sorted(edges.get(st.id, set())):
                dep_st = by_id.get(dep)
                if dep_st is None:
                    continue
                deps.append({"stack": dep,
                             "mandatory": self._auto_install_dep_mandatory(st, dep),
                             "ready": (self._auto_install_stack_installed(dep_st)
                                       and not self.unbuilt_components(dep))})
            _bin_ok, _bin_why = self.binary_available(st.id)
            rows.append({"id": st.id, "name": st.name,
                         "installed": self._auto_install_stack_installed(st),
                         "testable": testable,
                         "tx_capable": self._auto_install_tx_capable(st.id),
                         "binary_available": _bin_ok,
                         "binary_reason": _bin_why,
                         "channels": list(self.allowed_channels(st.id)),
                         "default_channel": self.default_channel(st.id),
                         "deps": deps})
        return rows

    def _auto_install_selection_errors(self, scope, selection) -> list:
        """AUTHORITATIVE per-stack selection validation (driver-side, not only the web POST). Returns
        typed refusal reasons ([] = ok): known ids + valid version; TX only on a TX-capable stack with
        install+tests; shared-checkout select-together coherence; skipped-dependency readiness."""
        errs: list = []
        ids = {st.id for st, _ in scope}
        for sid, sel in selection.items():
            if sid not in ids:
                errs.append(f"unknown stack in selection: {sid!r}")
                continue
            if sel.get("version") not in self.allowed_channels(sid):
                errs.append(f"{sid}: invalid version {sel.get('version')!r} "
                            f"(choose {', '.join(self.allowed_channels(sid))})")
            if sel.get("version") == self.BINARY_CHANNEL and sel.get("tests"):
                errs.append(f"{sid}: host tests need the source channel "
                            "(a binary install has no test tree)")
            if (sel.get("install") and sel.get("version") != self.BINARY_CHANNEL
                    and self.on_binary_channel(sid)):
                # A binary install has no source tree to reconcile; the channel switch is an
                # install (it retires the artifact transactionally), not an auto-install row.
                errs.append(f"{sid}: installed from a binary — switching to the "
                            f"{sel.get('version')} source channel is an install, not an "
                            f"auto-install run (lhpc install {sid} --source "
                            f"{sel.get('version')} --yes)")
            if sel.get("tx"):
                if not self._auto_install_tx_capable(sid):
                    errs.append(f"{sid}: the TX test is not available for this stack")
                elif not (sel.get("install") and sel.get("tests")):
                    errs.append(f"{sid}: the TX test requires install + host tests enabled")
        sel_ids = {st.id for st, _ in scope if selection.get(st.id, {}).get("install")}
        by_path: dict = {}
        for st, w in scope:
            for c in w.source:
                by_path.setdefault(c.source.path, set()).add(st.id)
        for path, decl in sorted(by_path.items()):
            chosen = decl & sel_ids
            if len(decl) > 1 and chosen and chosen != decl:
                skipped = ", ".join(sorted(decl - sel_ids))
                errs.append(f"shared checkout {path!r}: {', '.join(sorted(chosen))} selected but "
                            f"{skipped} skipped — stacks sharing a checkout must be selected "
                            "together or skipped together")
        _ids, edges = self._auto_install_scope_edges()
        by_id = {st.id: st for st, _ in scope}
        for sid in sorted(sel_ids):
            for dep in sorted(edges.get(sid, set())):
                if dep in sel_ids or dep not in by_id:
                    continue
                if not (self._auto_install_stack_installed(by_id[dep])
                        and not self.unbuilt_components(dep)):
                    errs.append(f"{sid}: dependency skipped and not ready: {dep}")
        return errs

    def auto_install_check_selection(self, selection) -> list:
        """Public early-validation for the web POST (surfaces the same authoritative refusals the
        driver enforces): [] = ok, else a list of typed reasons."""
        return self._auto_install_selection_errors(self._auto_install_scope(), selection)

    def _auto_install_load_plan(self, run_id, scope) -> tuple:
        """Load+validate the per-stack plan for `run_id` on the CLAIMED path. Returns (selection, why)
        — why == "" on success. Refuses on absent/malformed/mismatched run_id, or a stack-key set that
        does not exactly match the current scope."""
        from . import auto_install as ai_mod
        state, d = ai_mod.read_plan(self._paths)
        if state == "absent":
            return None, "no auto-install plan found for this run"
        if state != "valid":
            return None, (d or {}).get("reason", "auto-install plan malformed")
        if d.get("run_id") != run_id:
            return None, "auto-install plan run id does not match this run"
        stacks = d["stacks"]
        if set(stacks) != {st.id for st, _ in scope}:
            return None, "auto-install plan stack set does not match the current scope"
        return ({sid: {"install": bool(v["install"]), "version": str(v["version"]),
                       "tests": bool(v["tests"]), "tx": bool(v["tx"])}
                 for sid, v in stacks.items()}, "")

    @invalidates_snapshot
    def auto_install(self, source: str = "pinned", tests: bool = True, tx: bool = False,
                    run_id: str = "", apply: bool = False, emit=print,
                    selection=None, load_plan: bool = False) -> ActionResult:
        """THE auto-install driver ("Install and Build Stacks"): one outer auto-install boundary
        (config-stable + all source locks + durable lease), one immutable global plan,
        per-source-group reconciliation, dependency-aware continuation, durable run
        marker at every transition (a write failure STOPS the run), disclosed TX phase.
        stdout (`emit`) is the narrative log."""
        from . import auto_install as ai_mod
        if source and source not in self.CHANNEL_CHOICES:
            # The per-stack selection validates against each stack's OWN allowed channels;
            # this is only the run-wide default.
            return ActionResult(False, f"Unknown source choice {source!r}.")
        if tx and not tests:
            return ActionResult(False, "Refusing: the TX test requires host tests to be "
                                "enabled (the CLI's --tx implies --tests).")
        if run_id and not ai_mod.RUN_ID_RE.match(run_id):
            return ActionResult(False, "Refusing: invalid --run-id (32 lowercase hex).")
        scope = self._auto_install_scope()
        if not scope:
            return ActionResult(False, "No stacks with managed sources in the manifest.")
        if not apply:
            details = [f"  [{self.auto_install_mode()}] {st.id}: "
                       f"{', '.join(c.id for c in (w.source or w.build or st.components))}"
                       for st, w in scope]
            # No run-wide `--source` means every row uses its OWN default (binary where published,
            # else pinned) — say so instead of printing an empty value.
            details.append(f"  host tests: {'on' if tests else 'off'}; "
                           f"TX test: {'ON (real RF!)' if tx else 'off'}; "
                           f"source: {source or 'per stack (binary where published, else pinned)'}")
            # PRE-FLIGHT dep gate: mandatory-missing stacks will be SKIPPED at run time; optional
            # missing deps only warn. Surfaced here so the operator can abort (answer N) and install
            # the copyable commands first, or continue to skip the blocked stacks.
            blocked_any = False
            for st, _comps in scope:
                if (source or self.default_channel(st.id)) == self.BINARY_CHANNEL:
                    continue        # a download needs no toolchain (channel before dep gate)
                gate = self.install_dep_gate(st.id, source=source or self.default_channel(st.id))
                if gate["block"]:
                    blocked_any = True
                    cmds = "; ".join(sorted({d.get("install", "") for d in gate["block"]
                                             if d.get("install")}))
                    details.append(f"  [blocked] {st.id}: missing mandatory deps — "
                                   f"run: {cmds or 'see doctor'}")
                if gate["warn"]:
                    cmds = "; ".join(sorted({d.get("install", "") for d in gate["warn"]
                                             if d.get("install")}))
                    details.append(f"  [warn] {st.id}: optional deps missing"
                                   + (f" — run: {cmds}" if cmds else ""))
            if blocked_any:
                details.append("  NOTE: the [blocked] stacks above will be SKIPPED — abort (answer "
                               "N) and install their commands first, or continue to skip them.")
            if not self._paths.runtime_root_exists:
                details.append("  NOTE: runtime root is not bootstrapped yet — apply "
                               "requires 'lhpc bootstrap' first")
            return ActionResult(True, f"auto-install install/update plan: {len(scope)} stack(s) "
                                "in dependency order. This can take several minutes.",
                                details=details, data={"changes": len(scope)},
                                next_commands=["lhpc auto-install --yes"])
        if not self._paths.runtime_root_exists:
            # BEFORE any reservation/lease/marker/source/log/job mutation.
            return self._auto_install_bootstrap_refusal()
        run_id = run_id or uuid.uuid4().hex
        # Lock order #1: hold task admission across the claim AND the applied driver run (released in
        # the finally below), so a self-update/uninstall cannot begin between the claim and the run.
        from . import reslock
        _adm_stack = contextlib.ExitStack()
        try:
            self._admit(_adm_stack, "auto-install", "")
        except AdmissionRefused as _adm:
            _adm_stack.close()
            return admission_refusal(_adm)
        except reslock.ResourceBusy:
            _adm_stack.close()
            return ActionResult(False, "A task is starting right now (admission contended) — retry the "
                                "auto-install.", data={"contended": True})
        claim_err = self._auto_install_claim(run_id)
        if claim_err:
            _adm_stack.close()
            return ActionResult(False, claim_err if claim_err.startswith("Refusing")
                                else f"Refusing to start the auto-install run: {claim_err}")
        self._lock_state.auto_install_cleanup_failed = ""
        res = None
        try:
            # Resolve the per-stack selection AFTER claiming (a bad plan then settles the reservation
            # through the finally, never orphaning it). `--run-id`/web → load+validate the plan file;
            # else use the passed selection, else build a uniform one from the global flags.
            sel = selection
            if res is None and load_plan:
                sel, why = self._auto_install_load_plan(run_id, scope)
                if why:
                    res = ActionResult(False, f"Refusing the auto-install run: {why}")
            if res is None:
                if sel is None:
                    # An UNSET selector means "each stack's own default" (binary where
                    # published, else pinned) — a uniform global "dev" would compile the three
                    # heavy stacks from source on a fresh box.
                    sel = {st.id: {"install": True,
                                   "version": source or self.default_channel(st.id),
                                   "tests": tests and (source or self.default_channel(st.id))
                                            != self.BINARY_CHANNEL,
                                   "tx": bool(tx) and self._auto_install_tx_capable(st.id)}
                           for st, _ in scope}
                selerr = self._auto_install_selection_errors(scope, sel)
                if selerr:
                    res = ActionResult(False, "Refusing the auto-install run: " + selerr[0],
                                       details=[f"  {e}" for e in selerr])
                else:
                    run_scope = [(st, w) for st, w in scope if sel[st.id]["install"]]
                    if not run_scope:
                        res = ActionResult(False, "No stacks selected for the auto-install run.")
                    elif (any(sel[st.id].get("tx") for st, _ in run_scope)
                          and not getattr(self.config().operator, "callsign", "")):
                        # EARLY, NON-MUTATING: no boundary/running marker/source action yet.
                        res = ActionResult(False, "Refusing the TX-enabled auto-install run: no "
                                           "operator callsign is configured — set it in Settings first.")
                    else:
                        res = self._auto_install_claimed(run_scope, sel, run_id, emit)
        finally:
            _adm_stack.close()          # release task admission (held across claim + driver)
            # Clear OUR plan (run_id-matched) BEFORE releasing the reservation, so a stale driver can
            # never delete a subsequent run's plan.
            ai_mod.clear_plan(self._paths, run_id)
            # ONE converging cleanup path for EVERY claimed exit — pre-boundary refusals,
            # plan conflicts, post-lock refusals, marker-write aborts, lock contention,
            # and exceptions alike. A failed reservation/lease clear is never silent.
            failed = getattr(self._lock_state, "auto_install_cleanup_failed", "")
            if not failed and not ai_mod.clear_reservation(self._paths):
                failed = "auto-install-start reservation"
                self._lock_state.auto_install_cleanup_failed = failed
        failed = getattr(self._lock_state, "auto_install_cleanup_failed", "")
        if failed:
            detail = (f"auto-install cleanup INCOMPLETE ({failed} could not be cleared) — "
                      "the next run is blocked until you acknowledge (recover)")
            # best-effort SAFE-SIDE marker downgrade; status stays safe-side via the
            # lease/reservation evidence even if this final rewrite also fails.
            mstate, m = ai_mod.read_marker(self._paths)
            if mstate == "valid" and m.get("state") in ("completed",
                                                        "completed-with-failures"):
                m["state"] = "completed-with-failures"
                m["error"] = (m.get("error", "") + " " + detail).strip()
                ai_mod.write_marker(self._paths, m)
            base = res.summary if res is not None else "auto-install run did not complete."
            return ActionResult(False, f"{base} {detail}",
                                details=list(res.details) if res is not None else [],
                                next_commands=["lhpc status"])
        return res

    def _auto_install_claimed(self, scope, selection, run_id, emit) -> ActionResult:
        from . import auto_install as ai_mod
        from . import reslock
        # PER-STACK selection {sid: {install, version, tests, tx}} drives this run: version is
        # resolved per stack (source_of), host tests are per stack, TX is the tx-capable stack's
        # choice. Summary fields go into the marker for display.
        source_of = lambda sid: selection[sid]["version"]          # noqa: E731
        tx = any(selection[st.id].get("tx") for st, _ in scope)
        # Only a SOURCED stack has a meaningful version. A source-less row still carries an inert
        # valid value (the plan reader, the selection validator and the web form all require the
        # field), but counting it here would report a false "mixed" the moment its untouched
        # default differed from what the operator chose for the real sources.
        _versions = {selection[st.id]["version"] for st, w in scope if w.source}
        src_summary = (next(iter(_versions)) if len(_versions) == 1
                       else ("mixed" if _versions else "system"))
        tests_summary = any(selection[st.id]["tests"] for st, _ in scope)
        # cheap pre-lock preflight (typed early refusal; authoritative recheck post-lock)
        pre_running = self._auto_install_running_components(scope)
        if pre_running:
            return self._auto_install_running_refusal(pre_running)
        stacks_ids = [st.id for st, _ in scope]
        # Lock ONLY real source paths — a source-less row contributes none.
        all_paths = sorted({c.source.path for _, w in scope for c in w.source})

        class _Abort(Exception):
            pass

        class _Cancelled(Exception):
            """Cooperative operator Abort (SIGTERM) — distinct from _Abort (fatal marker-write)."""

        class _Unsafe(Exception):
            """A build/test stopped with process cessation UNPROVEN — the marker was already written
            `unsafe` (inside the boundary, before locks release); this just unwinds the driver."""

        marker = None

        def bw() -> None:
            if not ai_mod.write_marker(self._paths, marker):
                emit("FATAL: run marker could not be persisted — stopping (no work "
                     "without durable progress evidence)")
                raise _Abort()

        def register_log(title: str, log: str) -> None:
            # DURABLE, append-only registration of a component build/test log the run is
            # ABOUT to create — persisted (bw) before the file exists under its
            # run-specific name, so the live stream only ever shows this run's own logs.
            if ai_mod.is_component_log_for(run_id, log):
                marker["component_logs"].append({"title": title, "log": log})
                bw()

        def mark_unsafe(r, data, what) -> None:
            # Persist the UNSAFE block WHILE STILL INSIDE the boundary (locks/lease held), so the
            # blocking evidence exists before any source lock is released. `_safe_ident` keeps only
            # {pid,starttime,pgid,sid} — sanitized, yet exactly SessionToken's fields for recovery.
            from .jobresult import _safe_ident
            r["status"], r["detail"] = "fail", f"{what} stopped — process cessation UNPROVEN"
            marker["state"] = "unsafe"
            marker["unsafe_scope"] = data.get("unsafe_scope", "")
            marker["session_ident"] = _safe_ident(data.get("session_ident"))
            marker["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            marker["error"] = (f"{what} stopped but process cessation UNPROVEN "
                               f"({marker['unsafe_scope']}) — a process may still hold the checkout; "
                               "acknowledge (recover) before the next run")
            bw()                                     # durable BEFORE the boundary releases the locks
            raise _Unsafe()

        def run_build(r, target, head):
            # ONE build site for a source row and a binary row's extras: a build that stopped UNSAFE or on
            # request ends the run here, the same for both.
            emit(f"==== {head} ====")
            r["status"] = "building"
            bw()
            b = self.build(target, apply=True, auto_install_ctx=ctx, on_component_log=register_log,
                           should_cancel=_auto_install_abort.requested)
            for line in b.details:
                emit(line)
            if (b.data or {}).get("unsafe"):
                mark_unsafe(r, b.data, "build")         # persists + raises _Unsafe
            if (b.data or {}).get("cancelled"):
                raise _Cancelled()
            return b
        try:
            with self._auto_install_boundary(run_id, stacks_ids, all_paths) as ctx:
                # AUTHORITATIVE post-lock stopped recheck: zero mutation on refusal
                # (no run marker either — nothing was started).
                running = self._auto_install_running_components(scope)
                if running:
                    return self._auto_install_running_refusal(running)
                # own job marker (manual CLI runs; web spawns already tracked this pid)
                job = ai_mod.log_name_for(run_id) + ".log"
                if (not self.log_running("all", job=job)
                        and not jobs.write_job_marker(self._paths, job, os.getpid(), "all", self.AUTO_INSTALL_OP)):
                    return ActionResult(False, "Refusing: the auto-install run could not be "
                                        "identity-tracked (job marker not persisted).")
                # ONE immutable global plan (frozen selectors/remotes) + reconciliation —
                # conflicts refuse BEFORE any marker/candidate/source mutation.
                items = [(st, c) for st, w in scope for c in w.source]
                groups, conflicts = self._plan_source_groups(items, lambda sid, _c: source_of(sid), freeze=True)
                if conflicts:
                    return ActionResult(False, "Refusing the auto-install run: incompatible "
                                        "source resolutions for a shared checkout.",
                                        details=[f"  {c}" for c in conflicts])
                plan = {}                        # path -> (action, reason, comp, selector, resolved)
                for path, comp, selector, resolved in groups:
                    action, reason = self._reconcile_group(path, comp)
                    if action == "update" and (why := stable_lane.keeps(   # P-5: never back or sideways on its own
                            self._system.runner.run, self._paths, self._paths.resolve_source(path), comp,
                            self._effective_remote(comp), selector, resolved[0])):
                        action, reason = "keep", why
                    plan[path] = (action, reason, comp, selector, resolved)
                # STRICT TX ADMISSION GATE (tx=True): validated after the boundary +
                # immutable plan, BEFORE any candidate/install/update/build/test. The
                # run itself proceeds; an inadmissible TX is refused HERE — durable,
                # actionable, and terminal-truthful (completed-with-failures).
                tx_refused = ""
                if tx:
                    dstack = next(((st, w) for st, w in scope
                                   if st.id == "daemon"), None)
                    if not getattr(self.config().operator, "callsign", ""):
                        tx_refused = ("no operator callsign is configured — set it in "
                                      "Settings")
                    elif dstack is None:
                        tx_refused = "the daemon stack is not part of this run"
                    else:
                        blocked = [f"{c.source.path}: {plan[c.source.path][1]}"
                                   for c in dstack[1].source
                                   if plan[c.source.path][0] == "blocked"]
                        if blocked:
                            tx_refused = ("the daemon source group is blocked — "
                                          + "; ".join(blocked))
                        elif not any(c.build_steps for c in dstack[1].build):
                            tx_refused = "the daemon has no host build planned"
                        elif not any(c.test_argv for c in dstack[1].test):
                            tx_refused = "the daemon has no host test planned"
                mode = self.auto_install_mode()
                rows = [{"id": st.id, "name": st.name,
                         "op": ("+".join(sorted({plan[c.source.path][0] for c in w.source}))
                                or "system"),
                         "selected": {"version": selection[st.id]["version"],
                                      "tests": selection[st.id]["tests"],
                                      "tx": selection[st.id]["tx"]}}
                        for st, w in scope]
                marker = ai_mod.new_marker(run_id, mode, src_summary, tests_summary, tx, rows)
                if tx_refused:
                    marker["tx_phase"] = {"status": "fail",
                                          "detail": f"TX refused before source work: "
                                                    f"{tx_refused}"}
                    drow0 = next((r0 for r0 in marker["stacks"]
                                  if r0["id"] == "daemon"), None)
                    if drow0 is not None:
                        drow0["tx"] = {"ran": False, "ok": False,
                                       "detail": f"refused: {tx_refused}"}
                    emit(f"==== TX REFUSED before source work: {tx_refused} ====")
                bw()                             # 'preparing' BEFORE the first mutation
                marker["state"] = "running"
                bw()
                row = {r["id"]: r for r in marker["stacks"]}
                _, edges = self._auto_install_scope_edges()
                processed: dict = {}             # path -> (ok, detail)
                failed_stacks: set = set()
                inst = self._installer()
                for st, w in scope:
                    if _auto_install_abort.requested():
                        raise _Cancelled()                   # cooperative: stop before the next stack
                    r = row[st.id]
                    bad_deps = sorted(edges.get(st.id, set()) & failed_stacks)
                    if bad_deps:
                        r["status"] = "blocked"
                        r["detail"] = f"dependency failed: {', '.join(bad_deps)}"
                        failed_stacks.add(st.id)
                        emit(f"==== {st.id}: BLOCKED ({r['detail']}) ====")
                        bw()
                        continue
                    # GUI SKIP — decided during immutable planning (StackWork.of), applied here
                    # before ANY source path, lock or mutation for this row. A stack whose MANDATORY
                    # component needs an absent GUI toolkit is recorded `skipped` (an accepted
                    # outcome, never `success`); a stack that merely loses an OPTIONAL GUI component
                    # (the voice GTK app) proceeds with the rest — MeshCore stays usable via its CLI.
                    if w.skipped:
                        r["skipped_components"] = list(w.skipped)
                        # IMMUTABLE: the verdict comes ONLY from the frozen plan (`w.skipped`, decided
                        # in StackWork.of) plus the manifest's static `optional` flags. Re-probing here
                        # would let a dependency that appeared between planning and execution turn a
                        # planned Voice skip into an empty, falsely-successful install.
                        skipped_ids = set(w.skipped)
                        if any(c.id in skipped_ids and not (c.optional or c.gui_optional)
                               for c in st.components):
                            r["status"] = "skipped"
                            r["detail"] = (f"skipped ({', '.join(w.skipped)}): " + GUI_MISSING_HINT)
                            emit(f"==== {st.id}: SKIPPED ({r['detail']}) ====")
                            bw()
                            continue
                        emit(f"  [skip] {st.id}: optional GUI component(s) not installable here: "
                             f"{', '.join(w.skipped)} — {GUI_MISSING_HINT}")
                    # ---- BINARY channel row: download the artifact instead of adopting +
                    # building sources. The build/host-test phases below are skipped by
                    # construction (nothing buildable is left, and host tests need a source
                    # tree), and the mid-run failure is a BLOCKED row with the exact fallback
                    # command — an interactive "build from source instead?" confirm is
                    # impossible inside a detached run.
                    if selection[st.id].get("version") == self.BINARY_CHANNEL:
                        emit(f"==== {st.id}: binary channel ====")
                        r["status"] = "downloading"
                        bw()
                        br = self.binary_install(st.id, apply=True, locked=True)
                        for line in br.details:
                            emit(line)
                        if not br.ok:
                            r["status"] = "blocked"
                            src = f"lhpc install {st.id} --source pinned --yes"
                            # The refusal's own first way out leads (none compatible: self-update).
                            own = br.next_commands[0] if br.next_commands else src
                            first = ("update LHPC first (lhpc self-update --apply), or " if br.data.get(
                                "binary_refusal") == "none_compatible" else "" if own == src
                                else f"run `{own}`, or ")
                            # A failed extra (the binary IS installed) has its own retry; a source build is no remedy.
                            r["detail"] = (f"{br.summary} — run `{own}`" if br.data.get("binary_extras_failed")
                                           else f"{br.summary} — {first}install from source with: {src}")
                            failed_stacks.add(st.id)
                            emit(f"  [blocked] {st.id}: {r['detail']}")
                            bw()
                            continue
                        emit(f"  [ok] {st.id}: {br.summary}")
                        # The sources a binary install adopted (binary_extras) are built here, as a source row's are.
                        for x in binary_extras.components(self, st.id):
                            b = run_build(r, x.id, f"{st.id}: build {x.id}")
                            if not b.ok:
                                r["status"] = "blocked"
                                r["detail"] = f"{b.summary} — run `lhpc build {x.id} --yes`"
                                failed_stacks.add(st.id)
                                emit(f"  [blocked] {st.id}: {r['detail']}")
                                break
                        if r["status"] == "blocked":
                            bw()
                            continue
                        r["tests"] = {"ran": False, "ok": None,
                                      "detail": "skipped (binary install — no source tree)"}
                        # The SAME start-prerequisite gate the source path runs: a provisioned
                        # artifact with a missing device group, SPI device or packaged service
                        # still cannot start, and the row must not read success.
                        blockers = self._auto_install_runtime_blockers(st)
                        if blockers:
                            r["status"] = "blocked"
                            r["detail"] = "not startable — " + "; ".join(blockers[:3])
                            failed_stacks.add(st.id)
                            emit(f"==== {st.id}: BLOCKED ({r['detail']}) ====")
                            bw()
                            continue
                        # "success" is THE terminal token every consumer keys on (run verdict,
                        # counters, TX gate, web badge) — "ok" silently reported failure.
                        r["status"] = "success"
                        r["detail"] = br.summary
                        bw()
                        continue
                    # MANDATORY system-dep gate for the SOURCE path — BEFORE any clone/adopt.
                    # It runs AFTER the channel branch above on purpose: these are BUILD
                    # dependencies (compiler, cmake, dev headers), and a binary install must
                    # never be blocked by a toolchain it does not use — that is the whole point
                    # of the channel. A binary row checks only the artifact's runtime_deps.
                    gate = self.install_dep_gate(st.id, source=selection[st.id].get("version", ""))
                    for d in gate["warn"]:
                        _kind = "GUI-only (opt-in: --with-gui)" if d.get("gui") else "optional"
                        emit(f"  [warn] {st.id}: {_kind} dep not installed: {d['what']}"
                             + (f" -> {d['install']}" if d.get("install") else ""))
                    if gate["block"]:
                        cmds = "; ".join(sorted({d.get("install", "") for d in gate["block"]
                                                 if d.get("install")}))
                        r["status"] = "blocked"
                        r["detail"] = f"missing mandatory system deps — run: {cmds or 'see doctor'}"
                        failed_stacks.add(st.id)
                        emit(f"==== {st.id}: BLOCKED ({r['detail']}) ====")
                        bw()
                        continue
                    # A package-managed stack has nothing to adopt — say so once and skip the
                    # whole source phase rather than running an empty grouping/transaction pass.
                    if not w.source:
                        emit(f"==== {st.id}: system-managed (no sources to adopt) ====")
                    else:
                        emit(f"==== {st.id}: sources ====")
                    r["status"] = "downloading"
                    bw()
                    ok = True
                    for c in w.source:
                        path = c.source.path
                        if path not in processed:
                            action, reason, comp, selector, resolved = plan[path]
                            if action == "blocked":
                                processed[path] = (False, f"blocked: {reason}")
                            elif action == "keep":
                                processed[path] = (True, f"kept: {reason}")
                                emit(f"  [kept] {path}: {reason}")
                            else:
                                # The clone log first: the adoption may run minutes, silent off a TTY.
                                emit(f"  [log] {comp.id} -> tail -f {self._paths.under('logs', f'adopt-{comp.id}.log')}")
                                a = self._adopt_dev_fallback(inst, comp, selector, resolved,
                                                             force=(action == "update"), locked=True)
                                emit(f"  [{a.status}] {path}: {a.detail}")
                                # done, exists (healthy) and skipped (benign no-op) are OK; only "failed" fails.
                                processed[path] = (a.status != "failed", f"{action}: {a.detail}")
                        p_ok, p_detail = processed[path]
                        if not p_ok:
                            ok = False
                            r["detail"] = p_detail
                    if not ok:
                        r["status"] = ("blocked"
                                       if r["detail"].startswith("blocked:") else "fail")
                        failed_stacks.add(st.id)
                        bw()
                        continue
                    # (mandatory system-dep gate already ran BEFORE source adoption, above)
                    buildable = [c for c in w.build if c.build_steps]
                    # Password-auth by DEFAULT — at the LAST safe point: sources adopted, all refusals passed,
                    # and there is an actual build to perform. Enable atomically (override + xr_pw,
                    # one rollback-safe txn) so THIS build bakes the shared secret; the write reuses the
                    # boundary's EXCLUSIVE config lock. FAIL CLOSED: on failure mark the row fail + skip the
                    # build (never bake an empty password as success); do NOT roll HMAC back if a later build
                    # step fails.
                    if buildable and self.hmac_applies(st.id):
                        hr = self.hmac_set_secret(st.id, "enable")
                        if not hr.ok:
                            r["status"], r["detail"] = "fail", (
                                "HMAC password could not be enabled: "
                                f"{self._hmac_redact(hr.summary)}")
                            failed_stacks.add(st.id)
                            emit(f"  [fail] {st.id}: {r['detail']}")
                            bw()
                            continue
                    if buildable:
                        b = run_build(r, st.id, f"{st.id}: build")
                        if not b.ok:
                            r["status"], r["detail"] = "fail", b.summary
                            failed_stacks.add(st.id)
                            bw()
                            continue
                    testable = [c for c in w.test if c.test_argv]
                    # Integration tests that need the stack RUNNING can't run in a build sweep
                    # (nothing is started) — they are DEFERRED, never failed, here.
                    auto = [c for c in testable if not c.test_requires_running]
                    deferred = len(testable) - len(auto)
                    st_tests = selection[st.id]["tests"]
                    if st_tests and testable:
                        emit(f"==== {st.id}: host tests ====")
                        r["status"] = "testing"
                        bw()
                        t = self.test(st.id, tx=False, apply=True, auto_install_ctx=ctx,
                                      on_component_log=register_log,   # runs `auto`, defers the rest
                                      should_cancel=_auto_install_abort.requested)
                        for line in t.details:
                            emit(line)
                        tdata = t.data or {}
                        if tdata.get("unsafe"):
                            mark_unsafe(r, tdata, "host test")      # persists + raises _Unsafe
                        if tdata.get("cancelled"):
                            raise _Cancelled()
                        if auto:
                            detail = "passed" if t.ok else "FAILED"
                            if deferred:
                                detail += (f"; {deferred} deferred (run `lhpc test {st.id}` "
                                           "with it started)")
                            r["tests"] = {"ran": True, "ok": bool(t.ok), "detail": detail}
                            if not t.ok:
                                r["status"], r["detail"] = "fail", t.summary
                                failed_stacks.add(st.id)
                                bw()
                                continue
                        else:   # only integration tests -> deferred, NOT "no host tests"
                            r["tests"] = {"ran": False, "ok": None,
                                          "detail": (f"deferred — {deferred} test(s) need the "
                                                     f"running stack (run `lhpc test {st.id}` "
                                                     "after starting it)")}
                    else:
                        r["tests"] = {"ran": False, "ok": None,
                                      "detail": ("skipped (tests disabled)" if not st_tests
                                                 else "skipped (no host tests)")}
                    # READINESS GATE — the run promises each stack is STARTABLE, not merely that
                    # its artifacts built. A managed CLI that failed to provision, a missing
                    # packaged binary, an ungranted device group or a conflicting packaged service
                    # all leave the stack unable to start, so the row must NOT read success.
                    # (Before the build the same requirement is "needs build", which is why this
                    # runs only here, after provisioning had its chance.)
                    blockers = self._auto_install_runtime_blockers(st)
                    if blockers:
                        r["status"] = "blocked"
                        r["detail"] = "not startable — " + "; ".join(blockers[:3])
                        failed_stacks.add(st.id)
                        emit(f"==== {st.id}: BLOCKED ({r['detail']}) ====")
                        bw()
                        continue
                    r["status"] = "success"
                    bw()
                # DISCLOSED TX phase (the only start this run performs) — ELIGIBLE
                # only when not already refused at admission, the daemon row is
                # `success` and its required host test PASSED. Otherwise: no daemon start, no transmission — a truthful
                # refusal with an actionable detail.
                if tx and marker["tx_phase"]["status"] == "pending":
                    drow = next((r0 for r0 in marker["stacks"]
                                 if r0["id"] == "daemon"), None)
                    reason = ""
                    if drow is None or drow["status"] != "success":
                        reason = ("the daemon stack did not complete successfully "
                                  f"({(drow or {}).get('status', 'missing')}: "
                                  f"{(drow or {}).get('detail', '')})".strip())
                    elif not (drow["tests"].get("ran") and drow["tests"].get("ok")):
                        reason = ("the daemon host test did not pass "
                                  f"({drow['tests'].get('detail', 'not run')})")
                    if reason:
                        marker["tx_phase"] = {"status": "fail",
                                              "detail": "TX refused (no daemon start, "
                                                        f"no transmission): {reason}"}
                        if drow is not None:
                            drow["tx"] = {"ran": False, "ok": False,
                                          "detail": f"refused: {reason}"}
                            # the row is NEVER `success` while requested TX was refused;
                            # host build/test evidence stays intact in the tests field.
                            if drow["status"] == "success":
                                drow["status"] = "fail"
                                drow["detail"] = f"requested TX was refused: {reason}"
                        emit(f"==== TX REFUSED: {reason} ====")
                        bw()
                    else:
                        if _auto_install_abort.requested():
                            raise _Cancelled()               # poll immediately before the TX phase
                        self._auto_install_tx_phase(marker, ctx, emit, bw)
                        if _auto_install_abort.requested():
                            raise _Cancelled()               # Abort landed DURING TX -> aborted
                            # (daemon already stopped by the phase's finally; tx not marked passed)
                elif tx and marker["tx_phase"]["status"] == "fail":
                    # TX was refused at ADMISSION (before source work): if the daemon
                    # nevertheless completed its host work successfully, the row must
                    # still not read `success` — flip it with the actionable detail,
                    # preserving the separate host-test evidence.
                    drow = next((r0 for r0 in marker["stacks"]
                                 if r0["id"] == "daemon"), None)
                    if drow is not None and drow["status"] == "success":
                        drow["status"] = "fail"
                        drow["detail"] = ("requested TX was refused: "
                                          + marker["tx_phase"].get("detail", ""))
                        bw()
                # TRUTHFUL terminal state: `completed` ONLY when every row is success,
                # TX is skipped/successful, and required cleanup is complete. Blocked
                # rows are NOT success — the run did not do everything it was asked to.
                # `skipped` is an ACCEPTED outcome (GUI deps deliberately absent), so it does not
                # make the run a failure — but the row still says `skipped`, never `success`, so it
                # can never be read as installed. `blocked` remains a failure.
                any_bad = (any(r2["status"] not in ("success", "skipped") for r2 in marker["stacks"])
                           or marker["tx_phase"]["status"] == "fail"
                           or bool(marker["error"]))
                marker["state"] = ("completed-with-failures" if any_bad
                                   else "completed")
                marker["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                      time.gmtime())
                bw()
        except _Cancelled:
            # Cooperative operator Abort: the in-flight build/test was cancelled via should_cancel
            # (run_job proves subprocess cessation), so this is a clean, retryable terminal state.
            if marker is not None:
                marker["state"] = "aborted"
                marker["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                marker["error"] = ("aborted by operator — the run did not finish; "
                                   "re-run to complete")
                ai_mod.write_marker(self._paths, marker)
            return ActionResult(False, "auto-install run ABORTED by operator.")
        except _Unsafe:
            # The unsafe marker was ALREADY written inside the boundary (mark_unsafe), before locks
            # released — nothing more to persist here.
            return ActionResult(False, "auto-install run stopped UNSAFE (process cessation unproven) "
                                "— acknowledge (recover) before the next run.")
        except _Abort:
            return ActionResult(False, "auto-install run ABORTED: durable progress evidence "
                                "could not be persisted.")
        except SourceTxnBlocked as blocked:
            return ActionResult(False, f"auto-install run refused: {blocked}")
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"auto-install run refused: {busy}")
        cleanup_failed = getattr(self._lock_state, "auto_install_cleanup_failed", "")
        if cleanup_failed:
            # A retained lease/reservation blocks the NEXT run until acknowledged: the
            # result must be a durable INCOMPLETE, never a silent success.
            marker["state"] = "completed-with-failures"
            marker["error"] = (marker.get("error", "") +
                               f" boundary cleanup failed ({cleanup_failed}) — "
                               "acknowledge before the next run").strip()
            ai_mod.write_marker(self._paths, marker)
        ok = marker["state"] == "completed"
        done = sum(1 for r2 in marker["stacks"] if r2["status"] == "success")
        blocked_n = sum(1 for r2 in marker["stacks"] if r2["status"] == "blocked")
        failed_n = sum(1 for r2 in marker["stacks"] if r2["status"] == "fail")
        skipped_n = sum(1 for r2 in marker["stacks"] if r2["status"] == "skipped")
        summary = (f"auto-install run {marker['state']}: {done}/{len(marker['stacks'])} stack(s) "
                   f"successful, {blocked_n} blocked, {failed_n} failed, "
                   f"{skipped_n} skipped (GUI deps absent)."
                   + ("" if ok else " Successful stacks REMAIN installed and built."))
        if marker.get("error"):
            summary += f" ({marker['error']})"
        emit(f"==== {summary} ====")
        return ActionResult(ok, summary,
                            details=[f"  [{r2['status']}] {r2['id']}: {r2['detail']}"
                                     for r2 in marker["stacks"]],
                            next_commands=["lhpc status --versions"])

    def _auto_install_running_components(self, scope) -> list:
        snap = self.build_snapshot(fresh=True)             # safety running-check: never a cached read
        up = (RunState.RUNNING, RunState.DEGRADED)
        ids = {c.id for st, _ in scope for c in st.components}
        return sorted(cid for ss in snap.stacks for cid, cst in ss.components.items()
                      if cid in ids and cst.run_state in up)

    def _auto_install_running_refusal(self, running) -> ActionResult:
        owners = sorted({self._owner_stack_id(cid) for cid in running})
        return ActionResult(
            False, "Refusing to start the auto-install run: component(s) are running — this run "
            "never stops anything itself.",
            details=[f"  running: {', '.join(running)}"],
            next_commands=[f"lhpc stack stop {k} --yes" for o in owners for k in instances.stop_keys(self, o)])

    def _auto_install_scope_edges(self) -> tuple:
        """(ordered stack ids, {stack -> set(dependency stacks)}) from the manifest graph."""
        stacks = list(instances.stacks_in_use(self))  # every manifest stack — see _auto_install_scope; B1 note M7
        by_comp = {c.id: st.id for st in self.stacks() for c in st.components}
        edges = {st.id: set() for st in stacks}
        for st in stacks:
            for c in st.components:
                for dep in tuple(c.depends_on or ()) + tuple(c.build_requires or ()):
                    owner = by_comp.get(dep)
                    if owner and owner != st.id and owner in edges:
                        edges[st.id].add(owner)
        return [st.id for st in stacks], edges

    def _auto_install_tx_phase(self, marker, ctx, emit, bw) -> None:
        """Disclosed temporary daemon start -> ONE bounded TX test -> guaranteed stop
        attempt. EVERY failure path — missing callsign, start failure, TX-test failure,
        or a failed final stop — marks the DAEMON ROW fail with a precise actionable
        detail AND the tx outcome, and persists the state while marker persistence is
        available. No task list may show the daemon successful with a failed TX phase."""
        daemon_row = next((r for r in marker["stacks"] if r["id"] == "daemon"), None)

        def fail_tx(detail: str, ran: bool) -> None:
            marker["tx_phase"] = {"status": "fail", "detail": detail}
            if daemon_row is not None:
                daemon_row["tx"] = {"ran": ran, "ok": False, "detail": detail}
                daemon_row["status"] = "fail"
                daemon_row["detail"] = f"TX phase failed: {detail}"
            bw()                                 # persisted before return when available

        op = self.config().operator
        if not getattr(op, "callsign", ""):
            fail_tx("operator callsign not configured — set it in Settings; refusing to "
                    "transmit unidentified", ran=False)
            return
        emit("==== TX phase: starting the daemon TEMPORARILY (disclosed; real RF) ====")
        marker["tx_phase"] = {"status": "running", "detail": ""}
        bw()
        started = False
        stop_failed = ""
        try:
            rs = self.start("daemon", apply=True, auto_install_ctx=ctx, _operator=False)
            emit(rs.summary)
            if not rs.ok:
                fail_tx(f"temporary daemon start failed: {rs.summary}", ran=False)
                return
            started = True
            rt = self.test("daemon", tx=True, apply=True, auto_install_ctx=ctx,
                           should_cancel=_auto_install_abort.requested)
            for line in rt.details:
                emit(line)
            if (rt.data or {}).get("cancelled"):
                # Operator Abort mid-TX: record truthfully (a frame may already have gone out),
                # NEVER success; the driver's post-phase poll turns the run into `aborted`.
                ab = rt.data.get("attempted_bands", [])
                fail_tx(f"cancelled by operator (Abort) after {len(ab)} band attempt(s)",
                        ran=bool(ab))
                return
            if not rt.ok:
                fail_tx(f"TX test failed: {rt.summary}", ran=True)
                return
            marker["tx_phase"] = {"status": "success", "detail": rt.summary}
            if daemon_row is not None:
                daemon_row["tx"] = {"ran": True, "ok": True, "detail": "passed"}
        finally:
            if started:
                rstop = self.stop("daemon", apply=True, auto_install_ctx=ctx, _operator=False)
                emit(rstop.summary)
                if not rstop.ok:
                    prior = marker["tx_phase"].get("detail", "")
                    fail_tx((prior + " — " if prior and
                             marker["tx_phase"]["status"] == "fail" else "") +
                            "final daemon stop FAILED — the daemon may still be "
                            "RUNNING; stop it: " + " && ".join(f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, "daemon")), ran=True)
                    stop_failed = "stop"
            if not stop_failed:
                bw()

    # ---- auto-install reconciliation + global plan -------------------------

    def _reconcile_group(self, path: str, comp) -> tuple:
        """Per-SOURCE-GROUP action decision (never `is_installed(stack)` guessing):
        absent leaf -> install; registered + identity-valid -> update; anything partial,
        unowned, unsafe, dirty, or otherwise unprovable -> ("blocked", typed reason).
        Driver-side (may run git identity checks under the held boundary)."""
        from . import source_fs, source_registry
        try:
            dest = self._paths.resolve_source(path)
            kind = source_fs.leaf_kind(self._paths, dest)
        except PathContainmentError as exc:
            return "blocked", f"unsafe source path ({exc})"
        rec_state, _rec, rec_why = source_registry.record_state(self._paths, path)
        if rec_state == "unsafe":
            return "blocked", f"unsafe ownership record — {rec_why}"
        if kind == "absent":
            if rec_state == "valid":
                return "blocked", ("ownership record exists but the source is absent — "
                                   "run uninstall to clear the orphaned record")
            return "install", ""
        if kind in ("file", "special"):
            return "blocked", f"unexpected {kind} leaf at the managed source path"
        if rec_state != "valid":
            return "blocked", ("present but UNOWNED (no ownership record) — LHPC never "
                               "overwrites an unmanaged tree; move it away or Clean")
        vrec, why = source_registry.verify_identity(
            self._paths, self._system, self.config(), comp, dest,
            components=tuple(sorted(self._source_consumers().get(path, {comp.id}))))
        if vrec is None:
            return "blocked", f"identity not provable — {why}"
        if kind == "dir":
            inst = self._installer()
            dirty = inst.dirty_report(dest, path)
            if dirty.blocks_update():
                return "blocked", ("upstream source modified locally — revert, stash or Clean "
                                   "before an auto-install update touches this checkout")
        return "update", ""

    def auto_install_mode(self) -> str:
        """FILE-ONLY page-mode aggregate for GET routes: 'install' (nothing present),
        'update' (all present), or 'mixed'. Uses leaf existence only — the authoritative
        per-group reconciliation runs in the driver under the held boundary."""
        from . import source_fs
        actions = set()
        for st in self.stacks():
            for c in st.components:
                if c.source is None or c.optional:
                    continue
                try:
                    kind = source_fs.leaf_kind(self._paths,
                                               self._paths.resolve_source(c.source.path))
                except PathContainmentError:
                    kind = "special"
                actions.add("install" if kind == "absent" else "update")
        if actions == {"install"} or not actions:
            return "install"
        if actions == {"update"}:
            return "update"
        return "mixed"

    def auto_install_welcome(self) -> dict | None:
        """First-start banner decision, FILE-ONLY and tri-state: {"fresh": True} only when
        NO managed installed state exists AND everything is safely readable; an unsafe
        registry record, unresolved source transaction, or unowned present source returns
        {"fresh": False, "recovery": reason} — recovery guidance, never a misleading
        fresh-install welcome. None -> installed state exists (no banner)."""
        from . import source_fs, source_registry
        txn_dir = self._paths.under("state", "source-txn")
        try:
            names = [n for n, _ in runtime_fs.scandir_nofollow(self._paths, txn_dir)]
            if any(n.endswith(".json") for n in names):
                return {"fresh": False, "recovery":
                        "an unresolved source transaction exists — see lhpc status"}
        except FileNotFoundError:
            pass
        except (OSError, PathContainmentError):
            return {"fresh": False, "recovery": "runtime state is not safely readable"}
        for st in self.stacks():
            for c in st.components:
                if c.source is None:
                    continue
                try:
                    kind = source_fs.leaf_kind(self._paths,
                                               self._paths.resolve_source(c.source.path))
                except PathContainmentError:
                    return {"fresh": False, "recovery":
                            f"unsafe source path for {c.id} — inspect the runtime root"}
                state, _rec, why = source_registry.record_state(self._paths, c.source.path)
                if state == "unsafe":
                    return {"fresh": False, "recovery":
                            f"unsafe ownership record for {c.source.path} — {why}"}
                if kind != "absent":
                    if state == "valid":
                        return None                       # managed install exists
                    if self.binary_covers(c.id):
                        # BINARY channel: the artifact publishes INTO the component's source path
                        # (the daemon binary lives under src/loraham-daemon/), and no source was
                        # ever adopted — so there is no ownership record by design. That is a
                        # managed install, not an unmanaged tree; calling it one told the operator
                        # to "move it away or Clean", which would have destroyed a working binary
                        # install.
                        return None
                    return {"fresh": False, "recovery":
                            f"unmanaged tree at {c.source.path} — move it away or Clean"}
                if kind == "absent" and state == "valid":
                    return {"fresh": False, "recovery":
                            f"orphaned ownership record for {c.source.path} — run "
                            "uninstall to clear it"}
        return {"fresh": True}

    def _auto_install_scope(self) -> list:
        """(stack, StackWork) for EVERY stack in the manifest, in DEPENDENCY order (manifest
        graph: depends_on + build_requires stack edges; stable manifest order among independents).

        THE MANIFEST IS AUTHORITATIVE: a stack is never dropped for lacking a managed source. A
        package-managed stack (meshtastic: apt binary + lhpc-shipped config + a managed CLI venv)
        gets a normal row and is provisioned, validated and made startable like any other —
        otherwise it would silently disappear from a run that claims to cover every stack. Each row carries the three DISJOINT
        work lists (see StackWork) so source-specific machinery can never see a source-less
        component. OPTIONAL components are INCLUDED — they are only excluded from auto-START,
        which stays autostart-gated."""
        stacks = list(instances.stacks_in_use(self))     # B1 note M7
        by_comp = {c.id: st.id for st in stacks for c in st.components}
        edges = {st.id: set() for st in stacks}
        for st in stacks:
            for c in st.components:
                for dep in tuple(c.depends_on or ()) + tuple(c.build_requires or ()):
                    owner = by_comp.get(dep)
                    if owner and owner != st.id and owner in edges:
                        edges[st.id].add(owner)
        ordered, seen = [], set()
        def visit(sid, chain=()):
            if sid in seen or sid in chain:
                return
            for dep in sorted(edges.get(sid, ())):
                visit(dep, (*chain, sid))
            seen.add(sid)
            ordered.append(sid)
        for st in stacks:
            visit(st.id)
        by_id = {st.id: st for st in stacks}
        return [(by_id[sid], StackWork.of(by_id[sid], skip=self.gui_unavailable_components(by_id[sid])))
                for sid in ordered]

    # ---- auto-install-operation boundary ----------------------------------

    def _current_auto_install_ctx(self):
        return getattr(self._lock_state, "auto_install_ctx", None)

    def _auto_install_ctx_error(self, auto_install_ctx, source_paths) -> str:
        """Fail-closed validation of an EXPLICIT outer auto-install-operation context: it must BE
        this thread's active boundary and COVER the operation's source paths. Returns ""
        when valid (or when no context is supplied — the op runs standalone)."""
        if auto_install_ctx is None:
            return ""
        if auto_install_ctx is not self._current_auto_install_ctx():
            return ("auto-install operation context is not the active boundary of this thread — "
                    "refusing (locks not provably held)")
        if not auto_install_ctx.covers(source_paths):
            missing = sorted(set(source_paths) - set(auto_install_ctx.source_paths))
            return ("auto-install operation context does not cover source path(s) "
                    f"{', '.join(missing)} — refusing (locks not provably held)")
        return ""

    @contextmanager
    def _auto_install_boundary(self, run_id: str, stacks, source_paths):
        """The ONE outer boundary of an auto-install run, held for its whole lifetime:
        config-stable (EXCLUSIVE; a concurrent config save waits) → source-txn
        index/recovery → ALL affected source-path locks (same coordination locks
        Start/Restart contend on) → durable LEASE bound to this process's full identity →
        the explicit `AutoInstallOperationContext` active for this thread. Composed ops nest via
        the re-entrant guards and validate the context; the lease is cleared and the
        context deactivated before the locks release. Lease-write failure aborts typed —
        the boundary never operates without durable evidence."""
        from . import auto_install as ai_mod
        from . import procident
        # EXCLUSIVE config-stability for the WHOLE run: an atomic HMAC enable (or any config write) INSIDE
        # the boundary reuses this held lock instead of self-contending on a second descriptor. flock SH→EX
        # conversion is not atomic on Linux, so we take EXCLUSIVE from the start rather than upgrading.
        with (self._config_stable(exclusive=True),
              self._source_operation_guard(sorted(source_paths), op="auto-install")):
            ident = procident.proc_identity(os.getpid()) or {}
            if not procident.identity_complete(ident):
                raise SourceTxnBlocked(
                    "auto-install lease refused: own process identity incomplete")
            if not ai_mod.write_lease(self._paths, run_id, os.getpid(), ident,
                                        stacks, source_paths):
                raise SourceTxnBlocked("auto-install lease could not be persisted — refusing "
                                       "to operate without durable evidence")
            ctx = ai_mod.AutoInstallOperationContext(run_id, source_paths)
            self._lock_state.auto_install_ctx = ctx
            try:
                self._lock_state.auto_install_cleanup_failed = ""
                yield ctx
            finally:
                self._lock_state.auto_install_ctx = None
                fails = []
                if not ai_mod.clear_lease(self._paths):
                    fails.append("lease")
                if not ai_mod.clear_reservation(self._paths):
                    fails.append("auto-install-start reservation")
                if fails:
                    # retained evidence blocks the next run until acknowledged; the
                    # driver reads this flag and reports a truthful INCOMPLETE result.
                    self._lock_state.auto_install_cleanup_failed = " + ".join(fails)
