"""Controller-owned operation locks for claimed resources.

Mutating operations (build/update/uninstall, start/stop/restart, and per-resource
start/stop) must not overlap on the same claimed resource. This module provides a
runtime-owned exclusive lock per canonical resource key under `state/locks/`, using
`flock` — which the kernel releases automatically when the holding process dies, so a
crashed holder never leaves a permanently stuck lock (stale-lock recovery is intrinsic).

An owner record (operation, target, pid, time) is written alongside the lock purely for
diagnostics, so a conflict can name the holder. This is NOT a persistent supervisor: a
lock lives only for the duration of one operation.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import threading
import time
from contextlib import contextmanager, suppress

from . import procident, runtime_fs
from .paths import Paths

_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")


class LockOpenError(OSError):
    """A lock file could not be opened or created (e.g. an unwritable lock folder or lock file), or its owner record
    not written (a full disk).
    A failure to open the lock does not establish that anyone holds it, so it is not reported as
    "busy". An OSError, so `except OSError` handlers catch it."""


class ResourceBusy(Exception):
    """A conflicting operation already holds the resource lock."""

    def __init__(self, key: str, holder: dict | None):
        self.key = key
        self.holder = holder or {}
        op = self.holder.get("operation", "?")
        tgt = self.holder.get("target", "?")
        pid = self.holder.get("pid", "?")
        super().__init__(f"resource '{key}' is busy: {op} on '{tgt}' (pid {pid})")

    def message(self, retry: str) -> str:
        """The text of a task refused on the task lock: the running operation and since when (local
        time), from the lock record; `retry` while a job is just being started (`web-job`) or without
        a record."""
        op, target, since = (self.holder.get(k) for k in ("operation", "target", "acquired"))
        if not op or op == "web-job" or not since:
            return retry
        at = time.strftime("%H:%M", time.localtime(since))
        if op in ("auto-install", "auto-install-spawn"):
            return f"auto-install running since {at} — starts are blocked until it finishes"
        of = f" of '{target}'" if target else ""
        return f"{op}{of} running since {at} — wait until it finishes"


def canonical_key(resource_key: str) -> str:
    """Normalise a resource key to one stable, filename-safe lock id (no separators,
    no `..` traversal)."""
    k = _KEY_RE.sub("-", str(resource_key).strip().lower())
    k = k.replace("..", "-").strip("-.")
    return k or "resource"


def source_lock_key(source_path: str) -> str:
    """THE canonical lock key for a managed source checkout, derived from its path (not
    a component id or stack target). Every operation on a shared checkout (e.g. loraham-kiss-tnc
    and loraham-kiss-serial both use `src/loraham-kiss-tnc`) MUST contend on this one key."""
    return f"source.{source_path}"


def lock_file_path(paths: Paths, resource_key: str):
    """The on-disk flock file for a resource key — THE same file `operation_lock` uses,
    so an external process (e.g. a detached build launcher) can hold the identical lock."""
    return paths.under("state", "locks", canonical_key(resource_key) + ".lock")


def owns(paths: Paths, resource_key: str, fd: int) -> bool:
    """True when `fd` is a descriptor of the lock file of `resource_key` whose own open file holds its exclusive
    flock (one a child inherited from the holder): the kernel lists that lock in /proc/self/fdinfo/<fd>. Takes no
    lock; anything unreadable is False."""
    try:
        st, lock = os.fstat(fd), os.lstat(lock_file_path(paths, resource_key))
        if (st.st_dev, st.st_ino) != (lock.st_dev, lock.st_ino):
            return False
        with open(f"/proc/self/fdinfo/{fd}") as info:
            return any(ln.startswith("lock:") and " FLOCK " in ln and " WRITE " in ln for ln in info)
    except (OSError, OverflowError):                # OverflowError: a number no descriptor can have
        return False


@contextmanager
def named_owner(paths: Paths, resource_key: str, operation: str):
    """The owner record of `resource_key` names this process for the body, for a lock it holds through a descriptor
    it inherited (`owns`): a contender is told who holds it, also once the holder that passed it on is gone. The
    record before it comes back at the end, as far as it can be written; otherwise the holder's release removes it, or
    the next holder's record replaces it. Takes and releases no lock."""
    key = canonical_key(resource_key)
    try:
        before = runtime_fs.read_text(paths, _owner_path(paths, key))
    except OSError:
        before = None
    runtime_fs.write_marker(paths, _owner_path(paths, key), _owner(key, operation, "", None))
    try:
        yield
    finally:
        try:
            if before is None:
                runtime_fs.unlink(paths, _owner_path(paths, key))
            else:
                runtime_fs.write_marker(paths, _owner_path(paths, key), before)
        except OSError:
            pass                            # a record that says who holds it; the body's outcome stands


def _owner(key: str, operation: str, target: str, stamp: float | None) -> str:
    """The owner record of a lock this process takes or holds."""
    return json.dumps({
        "resource": key, "operation": operation, "target": target,
        "pid": os.getpid(), "acquired": stamp if stamp is not None else time.time(),
        # the holder's own process identity, so a reader can tell it from a later process at the same pid
        "ident": procident.proc_identity(os.getpid()),
    })


def _owner_path(paths: Paths, key: str):
    return paths.under("state", "locks", key + ".owner")


def read_owner(paths: Paths, key: str) -> dict | None:
    try:
        return json.loads(runtime_fs.read_text(paths, _owner_path(paths, canonical_key(key))))
    except (OSError, ValueError):
        return None


# IN-PROCESS PUBLICATION LOCK, one per resource key. The flock and the `.owner` record cannot be made atomic
# against other processes: the kernel grants the flock, and only then can the owner be written. This service is
# shared across waitress threads, so two threads here contend for one claim.
# Serialize acquire+publish and unpublish+release per key so local contenders
# cannot observe either transition. Other processes can still expose that gap.
_PUBLISH_LOCKS: dict = {}
_PUBLISH_LOCKS_GUARD = threading.Lock()


def _publish_lock(key: str) -> threading.Lock:
    with _PUBLISH_LOCKS_GUARD:
        lk = _PUBLISH_LOCKS.get(key)
        if lk is None:
            lk = _PUBLISH_LOCKS[key] = threading.Lock()
        return lk


# A stop and a kill end processes and start none, so they must also work on a full disk: they hold their locks
# without an owner record when it cannot be written, and end without an error when it cannot be removed. Any other
# operation fails there as before; a restart that went on would stop the stack and then fail to start it.
_RUNS_WITHOUT_RECORD = frozenset({"stop", "kill"})


def _publish_owner(paths: Paths, key: str, operation: str, owner: str) -> None:
    """Write the owner record of a lock this process holds. When that fails, a record that an earlier holder left
    is removed if possible (it names a process that does not hold the lock), and the error is raised unless the
    operation is one of `_RUNS_WITHOUT_RECORD`."""
    try:
        runtime_fs.write_marker(paths, _owner_path(paths, key), owner)
    except OSError as exc:
        with suppress(OSError):
            runtime_fs.unlink(paths, _owner_path(paths, key))
        if operation not in _RUNS_WITHOUT_RECORD:
            raise LockOpenError(exc.errno, f"lock {key!r}: {exc.strerror or exc}") from exc


@contextmanager
def operation_lock(paths: Paths, resource_key: str, operation: str,
                   target: str = "", blocking: bool = False, stamp: float | None = None):
    """Hold an exclusive controller lock on `resource_key` for one operation; yields the open lock file.

    Raises `ResourceBusy` (naming the holder) if another operation holds it and
    `blocking` is False. The lock is released — and the owner record cleared — on exit,
    and the kernel releases the flock automatically if this process dies mid-operation.

    Acquisition and publication of the owner record are serialized per key within this
    process (see `_PUBLISH_LOCKS`), so no other thread here can see one without the other. The lock of a
    stop or a kill whose record could not be written is the exception (`_publish_owner`): it is held with no record.
    """
    key = canonical_key(resource_key)
    lockfile = paths.under("state", "locks", key + ".lock")
    try:
        fh = runtime_fs.open_lock(paths, lockfile)
    except OSError as exc:
        raise LockOpenError(exc.errno, f"lock {key!r}: {exc.strerror or exc}") from exc
    pub = _publish_lock(key)
    owner = _owner(key, operation, target, stamp)
    try:
        if blocking:
            # A BLOCKING flock may wait for a holder that needs `pub` to release — so it is
            # never attempted while holding `pub`. The publish itself still is.
            fcntl.flock(fh, fcntl.LOCK_EX)
            with pub:
                _publish_owner(paths, key, operation, owner)
        else:
            with pub:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise ResourceBusy(key, read_owner(paths, key)) from exc
                _publish_owner(paths, key, operation, owner)
        try:
            yield fh
        finally:
            # Symmetric: the owner record disappears and the flock drops as one step, so a
            # contender never sees a held lock with no owner on the way out either.
            with pub:
                try:
                    runtime_fs.unlink(paths, _owner_path(paths, key))
                except OSError:                 # a stop or a kill is done by now: its result stands
                    if operation not in _RUNS_WITHOUT_RECORD:
                        raise
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()
