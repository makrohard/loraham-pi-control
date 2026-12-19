"""MeshCom HMAC password (a ControllerService mixin): enable, disable and renew, and the apply run that rebuilds the
firmware and restarts the bridge and the node.

The secret is the first line of `<runtime>/config/secrets/xr_pw`. The bridge reads it through its `password_file`
run parameter (`--password-file`, blank = open auth); the firmware build bakes it in."""
from __future__ import annotations

import json
import re
import secrets as _secrets
import sys
import uuid

from . import instances, jobs, utcstamp
from .abortflag import AbortFlag
from .paths import PathContainmentError
from .service_base import ActionResult, AdmissionRefused, admission_refusal
from .service_base import SourceTxnBlocked as _SourceTxnBlocked
from .snapshot_memo import invalidates_snapshot

# Secret file, and the value of the bridge parameter that points at it (an empty value = open auth).
_XR_PW = ("config", "secrets", "xr_pw")
_XR_PW_VALUE = "{runtime}/config/secrets/xr_pw"
_HMAC_PARAM = "password_file"

# Phrase to type before a disable: without a password anyone in range can inject.
_HMAC_DISABLE_CONFIRM = "remove-auth"

# --- apply run ---
_MARKER = ("state", "hmac_apply.json")
_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_STEP_ORDER = ("secret", "firmware", "bridge", "node")
_STEP_LABELS = {
    "secret": "Update the password secret",
    "firmware": "Rebuild the MeshCom firmware (the long step)",
    "bridge": "Restart the bridge",
    "node": "Restart the node (load the new firmware)",
}


# How long the detached driver waits for its job marker: the parent writes it after the spawn.
_HMAC_DRIVER_TRACK_TIMEOUT_S = 5.0


def _hmac_log_base(run_id: str) -> str:
    """Base name of the apply run's log and job; ValueError for a malformed run id."""
    if not _RUN_ID_RE.match(run_id or ""):
        raise ValueError("invalid HMAC apply run id")
    return f"hmac-apply-{run_id}"


# A step's log: the run log's name plus one segment (`build-<component>...`, `secret`, `bridge`, `node`).
_HMAC_COMPONENT_LOG_RE = re.compile(r"^hmac-apply-[0-9a-f]{32}-[0-9A-Za-z._-]{1,64}\.log$")


def _is_hmac_component_log(run_id: str, name: str) -> bool:
    """Whether `name` is a step log of run `run_id`."""
    if not _RUN_ID_RE.match(run_id or "") or not _HMAC_COMPONENT_LOG_RE.match(name or ""):
        return False
    return name.startswith(f"hmac-apply-{run_id}-")


class _StreamRedactor:
    """Masks secrets in a byte stream that arrives in chunks: the tail that could still become a pattern is held back
    until the next chunk, so a secret split over two chunks is masked too. Of two patterns that match, the longer is
    taken."""

    __slots__ = ("_carry", "_maxlen", "_pats")
    _MASK = b"****"

    def __init__(self, patterns):
        pats = sorted({p for p in patterns if p}, key=len, reverse=True)
        self._pats = tuple(pats)
        self._maxlen = max((len(p) for p in self._pats), default=0)
        self._carry = b""

    def _scan(self, buf: bytes, at_eof: bool) -> tuple[bytes, bytes]:
        """Scan `buf`: (bytes to write, bytes to hold back). Before the end of the stream, a rest that is the start of a
        longer pattern is held back, also when a shorter pattern already matches there."""
        out = bytearray()
        i, n = 0, len(buf)
        while i < n:
            if not at_eof and any(n - i < len(p) and p.startswith(buf[i:]) for p in self._pats):
                break                                # the rest could still become a pattern
            matched = next((p for p in self._pats if buf[i:i + len(p)] == p), None)
            if matched is not None:
                out += self._MASK
                i += len(matched)
            else:
                out += buf[i:i + 1]
                i += 1
        return bytes(out), buf[i:]

    def feed(self, chunk: bytes) -> bytes:
        if not self._pats:
            return chunk
        emit, self._carry = self._scan(self._carry + chunk, at_eof=False)
        return emit

    def flush(self) -> bytes:
        emit, self._carry = self._scan(self._carry, at_eof=True)
        return emit


# Operator abort: the SIGTERM and SIGINT handlers of an apply run set this flag; the runner polls it between steps and
# hands it to the build as `should_cancel`.
_hmac_abort = AbortFlag()


def _hmac_now_utc() -> str:
    """UTC time stamp for the marker's `finished_at`."""
    return utcstamp.stamp()


class HmacOpsMixin:
    """State of the HMAC password, its changes and the apply run."""

    # The adapters compare the typed phrase with this.
    HMAC_DISABLE_CONFIRM = _HMAC_DISABLE_CONFIRM

    @staticmethod
    def _is_hmac_managed_param(comp, param) -> bool:
        """Whether this is the `password_file` run parameter. The generic config forms leave it out and a generic save
        refuses it: a blank value there would switch the password off without the typed phrase."""
        return (getattr(param, "name", None) == _HMAC_PARAM
                and any(getattr(p, "name", None) == _HMAC_PARAM
                        for p in getattr(comp, "run_params", ())))

    #: Refusal of a generic change of that parameter.
    _HMAC_MANAGED_PARAM_MSG = (f"'{_HMAC_PARAM}' is managed by the HMAC password flow — change it with "
                               "Enable/Disable/Renew (lhpc hmac …), not generic config or a start override.")

    def hmac_managed_param_hint(self, stack_id: str, name: str) -> str:
        """The pointer to the HMAC commands when `name` (`<param>` or `<component>.<param>`) is the `password_file`
        parameter of `stack_id`, else ""."""
        c = self._hmac_component(stack_id)
        if c is not None and name.split(".")[-1] == _HMAC_PARAM \
                and any(p.name == _HMAC_PARAM for p in c.run_params):
            return self._HMAC_MANAGED_PARAM_MSG
        return ""

    @staticmethod
    def _hmac_disable_needs_confirm(action: str, confirm: bool) -> str:
        """The refusal of a `disable` without the typed phrase, else ""."""
        if action == "disable" and not confirm:
            return ("Disabling HMAC REMOVES client authentication (anyone in range can inject) — re-run "
                    f"with the confirmation phrase '{_HMAC_DISABLE_CONFIRM}'.")
        return ""

    def _hmac_component(self, stack_id: str):
        """The component of `stack_id` with the `password_file` run parameter, or None."""
        s = self.stack(stack_id)
        if s is None:
            return None
        return next((c for c in s.components
                     if any(p.name == _HMAC_PARAM for p in c.run_params)), None)

    def hmac_applies(self, stack_id: str) -> bool:
        return self._hmac_component(stack_id) is not None

    def hmac_status(self, stack_id: str):
        """None when HMAC does not apply here; else whether the password is on: `password_file` is non-blank for every
        saved instance, and there is at least one."""
        if (c := self._hmac_component(stack_id)) is None:
            return None
        vals = [(self._resolved_param_value(stack_id, "run", c.id, _HMAC_PARAM, inst=i) or "").strip()
                for i in instances.saved_insts(self, stack_id)]
        return bool(vals) and all(vals)

    def hmac_default_stack(self):
        """The first stack HMAC applies to, or None; the CLI's default target."""
        return next((s.id for s in self.stacks() if self.hmac_applies(s.id)), None)

    def _xr_pw_path(self):
        return self._paths.runtime_root.joinpath(*_XR_PW)

    def hmac_binary_block(self, stack_id: str) -> str:
        """Why the password cannot be managed on a stack installed from a binary artifact, else "": its firmware is
        built without one. `hmac_applies` stays True for such a stack, so the page can show this reason."""
        if not getattr(self, "on_binary_channel", None) or not self.on_binary_channel(stack_id):
            return ""
        return (f"{stack_id} is installed from a prebuilt binary whose firmware has NO mesh "
                "password (open auth) — install it from source to manage the password")

    @invalidates_snapshot
    def hmac_set_secret(self, stack_id: str, action: str) -> ActionResult:
        """Change the config values, then the secret file. A failed change of the secret file tries to put both back;
        the summary names an instance whose value could not be restored. Does not rebuild or restart."""
        from . import runtime_fs
        c = self._hmac_component(stack_id)
        if c is None:
            return ActionResult(False, f"HMAC password does not apply to '{stack_id}'")
        if action != "disable" and (_blk := self.hmac_binary_block(stack_id)):
            # A password on the bridge would break the link to a firmware built without one; a disable is allowed.
            return ActionResult(False, _blk, data={"binary_channel": True})
        if action not in ("enable", "disable", "renew"):
            return ActionResult(False, f"unknown HMAC action: {action!r}")
        path = self._xr_pw_path()
        try:                                                 # for the rollback
            old_secret = runtime_fs.read_bytes(self._paths, path)
        except (FileNotFoundError, OSError):
            old_secret = None
        insts = instances.saved_insts(self, stack_id)        # they share the one secret file
        old_resolved = [self._resolved_param_value(stack_id, "run", c.id, _HMAC_PARAM, inst=i) for i in insts]
        want = "" if action == "disable" else _XR_PW_VALUE   # config first: it is validated
        r = instances.save_each(self, stack_id, [(i, {_HMAC_PARAM: want}, {_HMAC_PARAM: o}) for i, o in zip(insts, old_resolved, strict=True)],
                                _allow_managed_params=frozenset({_HMAC_PARAM}))
        if not r.ok:
            return ActionResult(False, f"could not {action} HMAC password: {r.summary}", details=r.details)
        # An atomic write: a failed one leaves the file as it was.
        try:
            if action == "disable":
                if path.exists():
                    runtime_fs.unlink(self._paths, path)
            elif action == "renew":
                runtime_fs.atomic_write(self._paths, path, _secrets.token_hex(16) + "\n", 0o600)
            else:                                            # enable keeps an existing secret
                if not path.exists():
                    runtime_fs.atomic_write(self._paths, path, _secrets.token_hex(16) + "\n", 0o600)
        except Exception as exc:
            left = instances.restore_each(self, stack_id, [(i, {_HMAC_PARAM: o}) for i, o in zip(insts, old_resolved, strict=True)],
                                          _allow_managed_params=frozenset({_HMAC_PARAM}))
            try:
                if old_secret is None:
                    if path.exists():
                        runtime_fs.unlink(self._paths, path)
                else:
                    runtime_fs.atomic_write_bytes(self._paths, path, old_secret, 0o600)
            except Exception:
                pass
            return ActionResult(False, f"could not {action} HMAC password (secret file): {exc} — rolled back" + (f", not restored: {', '.join(left)}" if left else ""))
        verb = {"enable": "enabled", "disable": "disabled", "renew": "renewed"}[action]
        return ActionResult(True, f"HMAC password {verb}" + ("" if insts else f" (no {stack_id} instance uses it yet)"))

    # ---- apply run: rebuild the firmware, restart the bridge and the node ----
    #
    # The build bakes the secret in and takes minutes, so the web starts a detached driver
    # (`lhpc _hmac-apply <stack> <action> <run_id>`) with the marker state/hmac_apply.json and the log
    # logs/hmac-apply-<run_id>.log. The CLI runs the same steps in the foreground.

    def _hmac_marker_path(self):
        return self._paths.under(*_MARKER)

    def _hmac_write_marker(self, d: dict) -> bool:
        """Write the run marker; False when it could not be written."""
        from . import runtime_fs
        try:
            runtime_fs.write_marker(self._paths, self._hmac_marker_path(), json.dumps(d, indent=1))
            return True
        except (OSError, PathContainmentError):
            return False

    def hmac_apply_status(self) -> dict | None:
        """Run state, read-only: None (absent), {"unsafe": True, reason} for an unreadable marker, or the marker. A
        running marker whose driver is not running reads `interrupted`, or `unsafe` when something could still run."""
        from . import runtime_fs
        try:
            raw = runtime_fs.read_text_regular(self._paths, self._hmac_marker_path())
        except FileNotFoundError:
            return None
        except (OSError, PathContainmentError, ValueError) as exc:
            return {"unsafe": True, "reason": f"HMAC apply marker unreadable ({exc})"}
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            return {"unsafe": True, "reason": "HMAC apply marker malformed (not JSON)"}
        if not (isinstance(d, dict) and _RUN_ID_RE.match(d.get("run_id", ""))
                and isinstance(d.get("steps"), list) and d.get("phase") in
                ("running", "done", "failed", "interrupted", "unsafe")):
            return {"unsafe": True, "reason": "HMAC apply marker malformed (schema)"}
        if d["phase"] == "running" and not d.get("finished"):
            try:
                job = _hmac_log_base(d["run_id"]) + ".log"
            except ValueError:
                return {"unsafe": True, "reason": "HMAC apply marker malformed (run id)"}
            if not self.log_running(d.get("sid", ""), job=job):
                if d.get("startup_unverified"):
                    # The driver has not written a marker of its own: it could run untracked, so this blocks a retry.
                    d = dict(d, phase="unsafe", derived_unsafe=True,
                             unsafe_scope="escaped-or-output-unverified",
                             detail=("the apply driver spawn could not be verified — it MIGHT still be "
                                     "running (building/restarting). Inspect processes (ps), then Recover."))
                # The build or restart of a running step is a process of its own and can outlive the driver. This also
                # covers an `unsafe` marker that could not be written.
                elif any(isinstance(s, dict) and s.get("state") == "running" for s in d.get("steps", [])):
                    d = dict(d, phase="unsafe", derived_unsafe=True,
                             unsafe_scope="escaped-or-output-unverified",
                             detail=("the apply driver vanished while a step was still running — the build/"
                                     "restart MIGHT still be executing. Inspect processes (ps), then Recover."))
                else:
                    d = dict(d, phase="interrupted", derived_interrupted=True)
        return d

    def hmac_apply_running(self) -> bool:
        st = self.hmac_apply_status()
        return bool(st and not st.get("unsafe") and st.get("phase") == "running")

    def _hmac_redact(self, text: str) -> str:
        """Mask the current secret in `text`: a build can echo it."""
        from . import runtime_fs
        try:
            secret = runtime_fs.read_bytes(self._paths, self._xr_pw_path()).decode(
                "utf-8", "replace").strip()
        except (FileNotFoundError, OSError):
            secret = ""
        if secret and secret in text:
            text = text.replace(secret, "****")
        return text

    def hmac_apply_log_chunk(self, run_id: str, offset: int) -> dict:
        """One capped read of the run log from byte `offset`, the secret masked. The new offset counts raw bytes, not
        the masked text. Nothing is raised: a bad id or offset is an `error` in the returned data."""
        try:
            if not _RUN_ID_RE.match(run_id or ""):
                return {"error": "invalid run id", "offset": 0, "data": ""}
            if not isinstance(offset, int) or offset < 0 or offset > (1 << 40):
                return {"error": "invalid offset", "offset": 0, "data": ""}
            raw, text, size = self._read_named_log_chunk(
                f"hmac-apply-{run_id}.log", offset, 64 * 1024)
            if raw <= 0:                         # absent, unreadable or at its end
                return {"offset": offset, "data": "", "size": max(0, size)}
            return {"offset": offset + raw, "data": self._hmac_redact(text), "size": size}
        except Exception:
            return {"error": "run log temporarily unavailable", "offset": 0, "data": ""}

    def _hmac_initial_steps(self) -> list:
        return [{"key": k, "label": _STEP_LABELS[k], "state": "pending"} for k in _STEP_ORDER]

    def _hmac_component_log_list(self, st: dict) -> list:
        """(title, file name) of the marker's `component_logs` entries that are step logs of this run."""
        out = []
        for e in (st.get("component_logs") or []):
            if isinstance(e, dict):
                title, log = e.get("title"), e.get("log")
                if (isinstance(title, str) and isinstance(log, str)
                        and _is_hmac_component_log(st.get("run_id", ""), log)):
                    out.append((title, log))
        return out

    def hmac_component_log_chunk(self, run_id: str, index: int, offset: int) -> dict:
        """A capped read of the run's step logs from the cursor (index, byte offset), in the order they were registered;
        the first part of a log comes with its title. Nothing is raised."""
        try:
            st = self.hmac_apply_status()
            if (not st or st.get("unsafe") or st.get("run_id") != run_id
                    or not isinstance(index, int) or index < 0 or index > 4096
                    or not isinstance(offset, int) or offset < 0 or offset > (1 << 40)):
                return {"index": 0, "offset": 0, "data": ""}
            logs = self._hmac_component_log_list(st)
            parts, budget, hops = [], 512 * 1024, 0
            while index < len(logs) and budget > 0 and hops < 8:
                hops += 1
                title, fname = logs[index]
                nbytes, text, size = self._read_named_log_chunk(fname, offset, budget)
                if nbytes == -2:                     # absent: wait here
                    break
                if nbytes == -1:                     # unsafe or unreadable: say so
                    if offset == 0:
                        parts.append(self._auto_install_log_frame(title, f"logs/{fname} — [unavailable]"))
                    if index < len(logs) - 1:
                        index, offset = index + 1, 0
                        continue
                    break
                if nbytes:
                    if offset == 0:
                        parts.append(self._auto_install_log_frame(title, f"logs/{fname}"))
                    # masked when it was written; masked again here
                    parts.append(self._hmac_redact(text))
                    offset += nbytes
                    budget -= nbytes
                    continue
                if offset >= size and index < len(logs) - 1 \
                        and self._read_named_log_chunk(logs[index + 1][1], 0, 1)[0] != -2:
                    index, offset = index + 1, 0
                    continue
                break
            return {"index": index, "offset": offset, "data": "".join(parts)}
        except Exception:
            return {"index": 0, "offset": 0, "data": "",
                    "error": "component-log stream temporarily unavailable"}

    def hmac_component_log_seed(self, run_id: str) -> str:
        """The step logs of a run as one text for the first page view, up to a size limit."""
        parts, total, idx, off, reads = [], 0, 0, 0, 0
        while reads < 4000 and total < 1_000_000:
            reads += 1
            ch = self.hmac_component_log_chunk(run_id, idx, off)
            if ch.get("error"):
                break
            data = ch.get("data", "")
            if ch["index"] == idx and ch["offset"] == off and not data:
                break
            parts.append(data)
            total += len(data)
            idx, off = ch["index"], ch["offset"]
        return "".join(parts)

    @invalidates_snapshot
    def hmac_apply_start(self, stack_id: str, action: str, confirm: bool = False) -> ActionResult:
        """Start the detached apply driver; its run id is in the returned data. `confirm`: the phrase a `disable` needs was
        typed."""
        from . import reslock
        if (_blk := self.hmac_binary_block(stack_id)):
            return ActionResult(False, _blk,
                                next_commands=[f"lhpc install {stack_id} --source pinned --yes"],
                                data={"binary_channel": True})
        if not self.hmac_applies(stack_id):
            return ActionResult(False, f"HMAC password does not apply to '{stack_id}'")
        if action not in ("enable", "disable", "renew"):
            return ActionResult(False, f"unknown HMAC action: {action!r}")
        refusal = self._hmac_disable_needs_confirm(action, confirm)
        if refusal:
            return ActionResult(False, refusal)
        if not self._paths.runtime_root_exists:
            return ActionResult(False, "Runtime root is not bootstrapped yet.",
                                next_commands=["lhpc bootstrap"])
        try:
            with self._admission_guard("hmac-apply", stack_id), \
                 reslock.operation_lock(self._paths, "hmac-apply", stack_id, ""):   # admission first
                if self.hmac_apply_running():
                    return ActionResult(False, "An HMAC apply is already running — wait for it "
                                        "to finish.")
                # After an unsafe end the build could still be running: blocked until it is proven stopped or recovered.
                st = self.hmac_apply_status()
                # An unreadable marker is evidence: Recover archives it, a new run must not overwrite it.
                if st and st.get("unsafe"):
                    return ActionResult(False, "The HMAC apply state is unreadable or malformed — refusing "
                                        "to start (evidence preserved). Use Recover to archive it, then retry.",
                                        next_commands=[f"lhpc hmac recover {stack_id}"])
                if st and st.get("phase") == "unsafe" and not self._hmac_try_auto_clear(st):
                    return ActionResult(False, "The previous HMAC apply ended UNSAFELY — the build "
                                        "could not be proven stopped. Inspect processes (ps) and use "
                                        "Recover before starting a new run.",
                                        next_commands=[f"lhpc hmac recover {stack_id}"])
                run_id = uuid.uuid4().hex
                # `startup_unverified` goes when the driver, past its tracking gate, writes its own marker. Until then a
                # run whose driver is not running reads `unsafe` (`hmac_apply_status`).
                marker = {"run_id": run_id, "sid": stack_id, "action": action,
                          "phase": "running", "finished": False,
                          "steps": self._hmac_initial_steps(), "startup_unverified": True}
                if not self._hmac_write_marker(marker):
                    return ActionResult(False, "Could not record the HMAC apply run — aborted "
                                        "(no state written).")
                argv = [sys.executable, "-u", "-m", "lhpc", "_hmac-apply",
                        stack_id, action, run_id]
                life = self._lifecycle()
                ln, pid = life.spawn_job(_hmac_log_base(run_id), argv,
                                         str(self._paths.runtime_root))
                if ln is None:
                    self._hmac_mark_failed(marker, None, "could not spawn the apply driver")
                    return ActionResult(False, "Could not spawn the HMAC apply driver (see logs).")
                # The driver's identity, for the marker if its stop cannot be proven.
                from . import procident
                ident = procident.proc_identity(pid)
                tracked, err = self._track_or_terminate(life, ln, pid, stack_id, "hmac-apply")
                if tracked is not jobs.TrackOutcome.TRACKED:
                    # Not proven stopped: the driver could still be building, so this blocks; a proven stop is a plain
                    # failure.
                    if tracked is jobs.TrackOutcome.TERMINATION_UNVERIFIED:
                        self._hmac_mark_unsafe_orphan(
                            marker, ident,
                            "the apply could not be tracked and may still be running (building/restarting). "
                            "Check processes (ps), stop any stray build, then Recover.")
                        return ActionResult(False, err,
                                            next_commands=[f"lhpc hmac recover {stack_id}"])
                    self._hmac_mark_failed(marker, None, err)
                    return ActionResult(False, err)
                return ActionResult(True, f"HMAC {action} started.", data={"run_id": run_id})
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except reslock.ResourceBusy:
            return ActionResult(False, "HMAC apply blocked — another task is busy.")

    def _hmac_verify_tracked(self, stack_id: str, run_id: str, emit) -> int:
        """The detached driver's gate before its first change: wait for the job marker the parent writes and check that
        it names this process. 0 = go on, 1 = refuse; after a refusal the run's marker is left as it is."""
        import os
        import time

        from . import procident
        try:
            job = _hmac_log_base(run_id) + ".log"
        except ValueError:
            emit("HMAC driver: invalid run id — refusing (no mutation).")
            return 1
        mypid = os.getpid()
        deadline = time.monotonic() + _HMAC_DRIVER_TRACK_TIMEOUT_S
        while True:
            raw = self._read_job_marker(job)
            if raw is not None:
                try:
                    ok = (raw.get("op") == "hmac-apply" and raw.get("target") == stack_id
                          and int(raw.get("pid")) == mypid
                          and procident.identity_matches(raw, mypid))
                except (TypeError, ValueError):
                    ok = False
                if ok:
                    return 0                              # tracked
                emit("HMAC driver: the job marker does not match this process — refusing (no mutation).")
                return 1
            if time.monotonic() >= deadline:
                emit("HMAC driver: parent tracking not confirmed within the startup window — "
                     "refusing (no mutation).")
                return 1
            time.sleep(0.1)

    @invalidates_snapshot
    def hmac_apply_cli(self, stack_id: str, action: str, emit, confirm: bool = False) -> int:
        """Apply in the foreground, for the CLI; returns the exit code. It takes the same lock as a detached start and
        has a job marker too, so the run reads as live. In the main thread, SIGINT and SIGTERM abort it. A `disable`
        needs `confirm` here as well."""
        import os
        import signal
        import threading

        from . import procident, reslock, runtime_fs, validators
        if (_blk := self.hmac_binary_block(stack_id)):
            emit(_blk + ".")
            return 1
        if not self.hmac_applies(stack_id):
            emit(f"HMAC password does not apply to '{stack_id}'.")
            return 1
        if action not in ("enable", "disable", "renew"):
            emit(f"unknown HMAC action: {action!r}")
            return 1
        refusal = self._hmac_disable_needs_confirm(action, confirm)
        if refusal:
            emit(refusal)
            return 1
        if not self._paths.runtime_root_exists:
            emit("Runtime root is not bootstrapped yet. Run 'lhpc bootstrap' first.")
            return 1
        try:
            # Admission first: a controller update or uninstall in progress refuses this.
            with self._admission_guard("hmac-apply-cli", stack_id), \
                 reslock.operation_lock(self._paths, "hmac-apply", stack_id, ""):
                if self.hmac_apply_running():
                    emit("An HMAC apply is already running — wait for it to finish.")
                    return 1
                st = self.hmac_apply_status()
                # An unreadable marker is evidence: it is not overwritten.
                if st and st.get("unsafe"):
                    emit("The HMAC apply state is unreadable or malformed — refusing to start. Run "
                         "'lhpc hmac recover' to archive it, then retry.")
                    return 1
                if st and st.get("phase") == "unsafe" and not self._hmac_try_auto_clear(st):
                    emit("The previous HMAC apply ended UNSAFELY — inspect processes (ps) then run "
                         "'lhpc hmac recover' before starting a new run.")
                    return 1
                run_id = uuid.uuid4().hex
                job = _hmac_log_base(run_id) + ".log"
                ident = procident.proc_identity(os.getpid())
                if not jobs.write_job_marker(self._paths, job, os.getpid(), stack_id, "hmac-apply", ident=ident):
                    emit("Could not record this run (job marker not written) — aborting.")
                    return 1
                handlers = None
                if threading.current_thread() is threading.main_thread():
                    handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
                    _hmac_abort.reset()          # before the handlers are set: a signal
                    signal.signal(signal.SIGTERM, _hmac_abort.request)   # after that must not be lost
                    signal.signal(signal.SIGINT, _hmac_abort.request)
                try:
                    return self._hmac_run_steps(stack_id, action, run_id, emit)
                finally:
                    if handlers is not None:
                        signal.signal(signal.SIGTERM, handlers[0])
                        signal.signal(signal.SIGINT, handlers[1])
                    # after the run: this marker shows it as live
                    try:
                        slug = validators.path_component(job, field="job log")
                        runtime_fs.unlink(self._paths, self._paths.under("state", "jobs", slug + ".job"))
                    except (OSError, PathContainmentError, validators.ValidationError):
                        pass
        except AdmissionRefused as _adm:
            emit(_adm.reason)
            return 1
        except reslock.ResourceBusy:
            emit("HMAC apply blocked — another task is busy.")
            return 1

    # ---- abort and recover ----

    def _hmac_downgrade_unsafe(self, marker: dict, note: str) -> bool:
        """Rewrite an `unsafe` marker as `failed`, which no longer blocks a new run. False when it could not be written:
        the block stays."""
        m = dict(marker)
        m.update(phase="failed", finished=True)
        m.pop("unsafe_scope", None)
        m.pop("session_ident", None)
        m.pop("driver_ident", None)
        m.pop("startup_unverified", None)
        m["detail"] = (note + " " + str(m.get("detail", "")))[:400]
        return self._hmac_write_marker(m)

    def _hmac_archive_corrupt(self) -> str:
        """Move a malformed or unreadable marker out of the way:
          "archived"  copied to state/hmac_apply.corrupt.json, then removed;
          "removed"   nothing could be read from it, or it was already gone; no copy exists;
          ""          the copy or the removal failed.
        What could be read is copied before the marker is removed."""
        from . import runtime_fs
        marker = self._hmac_marker_path()
        try:
            raw = runtime_fs.read_bytes(self._paths, marker)     # a symlink is refused here
        except FileNotFoundError:
            return "removed"                                     # already gone
        except (OSError, PathContainmentError):
            raw = b""                                            # nothing to copy
        if raw:
            # The copy first: without it the marker stays.
            try:
                runtime_fs.atomic_write_bytes(
                    self._paths, self._paths.under("state", "hmac_apply.corrupt.json"), raw, 0o600)
            except (OSError, PathContainmentError):
                return ""                                        # not copied: keep the marker
            try:
                runtime_fs.unlink(self._paths, marker)
            except FileNotFoundError:
                return "archived"
            except (OSError, PathContainmentError):
                return ""                                        # copied, not removed
            return "archived"
        try:
            runtime_fs.unlink(self._paths, marker)
        except FileNotFoundError:
            return "removed"
        except (OSError, PathContainmentError):
            return ""
        return "removed"

    def _hmac_try_auto_clear(self, st: dict) -> bool:
        """Whether an unsafe run no longer blocks: with the scope `session-unverified` it is cleared here once its build
        session is proven gone; the other scope needs Recover."""
        import os

        from . import proctree
        if st.get("phase") != "unsafe":
            return True
        if st.get("unsafe_scope") != "session-unverified":
            return False                                   # needs Recover
        token = proctree.reconstruct_token(st.get("session_ident"))
        if token is not None and proctree.session_ceased(token, os.getpid()):
            # a failed rewrite keeps the block
            return self._hmac_downgrade_unsafe(st, "auto-cleared: the build session was proven stopped.")
        return False

    @invalidates_snapshot
    def hmac_apply_abort(self, stack_id: str, run_id: str) -> ActionResult:
        """Ask the driver of this live run to stop: SIGTERM to its pid, after its job marker and identity match. The
        driver stops the build, which is a session of its own, and writes the final marker itself."""
        import os
        import signal

        from . import procident
        if not self.hmac_applies(stack_id):
            return ActionResult(False, f"HMAC password does not apply to '{stack_id}'")
        st = self.hmac_apply_status()
        if not (st and not st.get("unsafe") and st.get("phase") == "running"
                and st.get("run_id") == run_id and st.get("sid") == stack_id):
            return ActionResult(False, "No live HMAC apply run matches — nothing to abort.")
        raw = self._read_job_marker(_hmac_log_base(run_id) + ".log")
        if not raw:
            return ActionResult(False, "The apply driver's job marker is missing or unreadable.")
        if raw.get("op") != "hmac-apply" or raw.get("target") != stack_id:
            return ActionResult(False, "The job marker does not match this HMAC run — refusing to signal.")
        try:
            pid = int(raw["pid"])
        except (KeyError, ValueError, TypeError):
            return ActionResult(False, "The job marker pid is invalid — refusing to signal.")
        if not procident.identity_matches(raw, pid):
            return ActionResult(False, "The apply driver identity could not be verified (recycled pid?) "
                                "— refusing to signal.")
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            return ActionResult(False, f"Could not signal the apply driver (pid {pid}): {exc}")
        return ActionResult(True, "Abort requested — the driver is stopping the run.")

    @invalidates_snapshot
    def hmac_apply_recover(self, stack_id: str, run_id: str) -> ActionResult:
        """Clear an unsafe run. `run_id` must be the marker's. `session-unverified` clears when the build session is
        proven gone, the other scope on this call itself, the operator's acknowledgement. A malformed or unreadable
        marker is moved away, whatever the `run_id`."""
        from . import reslock
        if not self.hmac_applies(stack_id):
            return ActionResult(False, f"HMAC password does not apply to '{stack_id}'")
        try:
            with reslock.operation_lock(self._paths, "hmac-apply", stack_id, ""):
                st = self.hmac_apply_status()
                # The sentinel of an unreadable marker: it has no run id to compare.
                if st and st.get("unsafe"):
                    outcome = self._hmac_archive_corrupt()
                    if outcome == "archived":
                        return ActionResult(True, "Archived the unreadable/malformed HMAC state (saved as "
                                            "state/hmac_apply.corrupt.json) — you can start a fresh run now.")
                    if outcome == "removed":
                        return ActionResult(True, "The HMAC state was unreadable and had nothing to archive; "
                                            "it was REMOVED as your acknowledgement — you can start a fresh "
                                            "run now.")
                    return ActionResult(False, "The malformed HMAC state could not be resolved (evidence "
                                        "preserved) — inspect state/hmac_apply.json by hand.")
                if not (st and st.get("run_id") == run_id and st.get("sid") == stack_id):
                    return ActionResult(False, "No matching HMAC run to recover (stale or already resolved).")
                if st.get("phase") != "unsafe":
                    return ActionResult(False, "The run is not in an unsafe state — nothing to recover.")
                if st.get("unsafe_scope") == "session-unverified":
                    if self._hmac_try_auto_clear(st):
                        return ActionResult(True, "Recovered: the build session was proven stopped.")
                    return ActionResult(False, "The build session is STILL alive (or the terminal marker "
                                        "could not be written) — inspect/terminate it (ps), then retry Recover.")
                # This call is the operator's acknowledgement.
                if not self._hmac_downgrade_unsafe(st, "acknowledged by operator after process inspection."):
                    return ActionResult(False, "Could not clear the unsafe state — the terminal marker was "
                                        "not written. Retry Recover.")
                return ActionResult(True, "Acknowledged — the unsafe block was cleared. Ensure no build "
                                    "process remains before applying again.")
        except reslock.ResourceBusy:
            return ActionResult(False, "HMAC recovery is busy — try again shortly.")

    def _hmac_mark_failed(self, marker: dict, step_key, detail: str) -> bool:
        """End a run as `failed`, which does not block a retry. False when the marker could not be written."""
        steps = []
        for s in marker.get("steps", []):
            step = dict(s)
            if (step_key is not None and step["key"] == step_key) or step.get("state") == "running":
                step["state"] = "failed"
            steps.append(step)
        m = dict(marker, steps=steps, phase="failed", finished=True, detail=detail[:400])
        m.pop("startup_unverified", None)
        return self._hmac_write_marker(m)

    def _hmac_mark_unsafe_orphan(self, marker: dict, ident, detail: str) -> bool:
        """End a start as `unsafe`: the driver could not be tracked and is not proven stopped. The driver's identity is
        stored as `driver_ident`, not `session_ident`: the build is a session of its own, so the driver's end does not
        prove the build's."""
        from . import procident
        steps = [dict(s, state="failed") if s.get("state") == "running" else dict(s)
                 for s in marker.get("steps", [])]
        m = dict(marker, steps=steps, phase="unsafe", finished=True, finished_at=_hmac_now_utc(),
                 unsafe_scope="escaped-or-output-unverified", detail=detail[:400])
        m.pop("startup_unverified", None)
        if procident.identity_complete(ident):
            m["driver_ident"] = ident
        return self._hmac_write_marker(m)

    def _hmac_run_steps(self, stack_id: str, action: str, run_id: str, emit) -> int:
        """The steps of an apply run, for the detached driver and the CLI: secret, firmware, bridge, node; the first
        failure ends the run. Returns the exit code."""
        from . import runtime_fs
        c = self._hmac_component(stack_id)
        s = self.stack(stack_id)
        node = s.main_component if s else None
        if c is None or node is None:
            emit(f"HMAC apply refused: it does not apply to '{stack_id}'.")
            return 1
        if (_blk := self.hmac_binary_block(stack_id)):
            emit(f"HMAC apply refused: {_blk}.")
            return 1

        # The secrets to mask in this run: the one before it, which a disable removes from the file, and the new one.
        secrets_seen = set()

        def _note_secret():
            try:
                sec = runtime_fs.read_bytes(self._paths, self._xr_pw_path()).decode(
                    "utf-8", "replace").strip()
                if sec:
                    secrets_seen.add(sec)
            except (FileNotFoundError, OSError):
                pass

        def _scrub(text):
            text = str(text)
            for sec in secrets_seen:
                text = text.replace(sec, "****")
            return text

        _note_secret()                       # the secret before this run
        _raw_emit = emit
        def emit(line):                       # mask each line
            _raw_emit(_scrub(line))

        marker = {"run_id": run_id, "sid": stack_id, "action": action, "phase": "running",
                  "finished": False, "steps": self._hmac_initial_steps(), "component_logs": []}

        def _set(step_key, state):
            """Set a step's state and write the marker. False when it could not be written: the caller stops there."""
            for st in marker["steps"]:
                if st["key"] == step_key:
                    st["state"] = state
            return self._hmac_write_marker(marker)

        def _persist_failed(where):
            """End the run because its marker could not be written; the `failed` marker is tried once more."""
            emit(f"==== FAILED: run state could not be persisted ({where}) — stopped before the next step ====")
            for st in marker["steps"]:
                if st.get("state") == "running":
                    st["state"] = "failed"
            marker.update(phase="failed", finished=True, finished_at=_hmac_now_utc(),
                          detail=f"run state could not be persisted ({where}).")
            self._hmac_write_marker(marker)
            return 1

        def _register_step_log(title, leaf, text):
            """Show a step's output in the step-log window: write it, masked, to a step log of its own and register
            that. A log that cannot be written does not fail the run."""
            if not _is_hmac_component_log(run_id, leaf):
                return
            try:
                fh = runtime_fs.open_log_truncate(self._paths, self._paths.under("logs", leaf))
                try:
                    fh.write(_scrub(text).rstrip("\n") + "\n")
                finally:
                    fh.close()
            except (OSError, PathContainmentError):
                return
            marker["component_logs"].append({"title": title, "log": leaf})
            self._hmac_write_marker(marker)

        def _terminal(step_key, phase, detail, **extra):
            """Write the final marker. False when it could not be written: the marker on disk still says `running`."""
            for st in marker["steps"]:
                if st["key"] == step_key and st["state"] not in ("done", "skipped"):
                    st["state"] = "failed"
            marker.update(phase=phase, finished=True, finished_at=_hmac_now_utc(),
                          detail=_scrub(detail)[:400], **extra)
            return self._hmac_write_marker(marker)

        def _fail(step_key, detail):
            if not _terminal(step_key, "failed", detail):
                emit("  (warning: the terminal failure state could not be persisted)")
            emit(f"==== FAILED: {detail} ====")
            return 1

        def _aborted(step_key):
            if not _terminal(step_key, "failed",
                             "aborted by operator — the run did not finish; re-run to complete "
                             "(the meshcom link may be down until then)."):
                emit("  (warning: the terminal aborted state could not be persisted)")
            emit("==== ABORTED: the run was cancelled by the operator ====")
            return 1

        def _unsafe(step_key, detail, scope, session_ident):
            # The build is not proven stopped. If this marker cannot be written, the running one on disk reads `unsafe`
            # once the driver is gone (`hmac_apply_status`).
            if not _terminal(step_key, "unsafe", detail + " — the build MIGHT still be running; inspect "
                             "processes (ps) then use Recover before retrying.",
                             unsafe_scope=(scope or "session-unverified"), session_ident=session_ident):
                emit("  (warning: the UNSAFE state could not be persisted — the block is preserved via the "
                     "unfinished run marker; Recover is still required)")
            emit(f"==== UNSAFE: {detail} — inspect processes before retrying ====")
            return 1

        if not self._hmac_write_marker(marker):             # before the first change
            return _persist_failed("initial")
        emit(f"==== HMAC {action} on {stack_id} ====")

        # 1. secret
        if _hmac_abort.requested():
            return _aborted("secret")
        if not _set("secret", "running"):
            return _persist_failed("secret=running")        # before the secret changes
        emit("Updating the password secret…")
        r = self.hmac_set_secret(stack_id, action)
        if not r.ok:
            return _fail("secret", r.summary)
        _note_secret()                       # a new secret, if there is one
        _register_step_log("Update the password secret",
                           f"hmac-apply-{run_id}-secret.log", r.summary)
        if not _set("secret", "done"):
            return _persist_failed("secret=done")           # before the build
        emit(f"  {r.summary}")

        # 2. firmware
        if _hmac_abort.requested():
            return _aborted("firmware")
        if not _set("firmware", "running"):
            return _persist_failed("firmware=running")      # before the build
        emit(f"Rebuilding the firmware ({node.id}) — this takes several minutes…")
        # Masks the build's output before it reaches the log.
        redactor = _StreamRedactor(tuple(sec.encode("utf-8", "replace") for sec in secrets_seen))

        def _register(title, log):
            # Registered before the log exists; a marker that cannot be written stops the build here.
            if not _is_hmac_component_log(run_id, log):
                return
            marker["component_logs"].append({"title": title, "log": log})
            if not self._hmac_write_marker(marker):
                raise _SourceTxnBlocked("HMAC apply: component-log registration could not be persisted")

        b = self.build(node.id, apply=True, on_component_log=_register,
                       log_base_override=f"hmac-apply-{run_id}",
                       redactor=redactor, should_cancel=_hmac_abort.requested)
        for line in b.details:
            emit(line)
        meta = b.data or {}
        if meta.get("unsafe"):
            return _unsafe("firmware", "the firmware build could not be proven stopped",
                           meta.get("unsafe_scope", ""), meta.get("session_ident"))
        if meta.get("cancelled"):             # stopped, and proven so
            return _aborted("firmware")
        if not b.ok:
            return _fail("firmware", b.summary)
        if not _set("firmware", "done"):
            return _persist_failed("firmware=done")         # before the restarts
        emit(f"  {b.summary}")

        # 3 + 4. bridge, then node, if the stack runs; else the next start takes the new firmware and secret. Read once,
        # before the first restart.
        was_running = self.stack_running(stack_id)
        # the running instances; [None] when none is found
        insts = [instances.resolve(self, k)[1] for k in instances.running_keys(self, stack_id)] or [None]
        for key, target, what in (("bridge", c.id, "bridge"), ("node", node.id, "node")):
            if not was_running:
                if not _set(key, "skipped"):
                    return _persist_failed(f"{key}=skipped")
                emit(f"  {what} not running — the new firmware/secret applies on next start.")
                continue
            if _hmac_abort.requested():
                return _aborted(key)
            if not _set(key, "running"):
                return _persist_failed(f"{key}=running")    # before the restart
            emit(f"Restarting the {what} ({target})…")
            rrs = [self.restart(target, apply=True, inst=i) for i in insts]
            rr = next((r for r in rrs if not r.ok), rrs[-1])
            # The details go to the step-log window, the summary to the run log.
            _register_step_log(f"Restart the {what} ({target})",
                               f"hmac-apply-{run_id}-{key}.log",
                               "\n".join(d for r in rrs for d in (r.details or [r.summary])))
            if not rr.ok:
                return _fail(key, rr.summary)
            if not _set(key, "done"):
                return _persist_failed(f"{key}=done")       # before the next restart
            emit(f"  {rr.summary}")

        marker.update(phase="done", finished=True, finished_at=_hmac_now_utc())
        if not self._hmac_write_marker(marker):             # no success without its marker
            emit("==== FAILED: the run finished but its completion could not be persisted — treat as "
                 "incomplete ====")
            return 1
        verb = {"enable": "enabled", "disable": "disabled", "renew": "renewed"}[action]
        emit(f"==== DONE: HMAC password {verb} ====")
        return 0
