"""§12 — controller resource coordination locks: contention blocks, the holder is
named, canonical keys are stable, a dead holder's lock is automatically free, and the
controller's same-process claims serialize instead of refusing each other."""

import errno
import json
import multiprocessing as mp
import subprocess
import sys
import time
from contextlib import nullcontext

import pytest
import radios_fixture

from lhpc.core import reslock, runtime_fs
from lhpc.core.commands import Instance
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def test_canonical_key_is_stable_and_safe():
    assert reslock.canonical_key("LoRaHAM.Radio/433") == reslock.canonical_key("loraham.radio-433")
    assert "/" not in reslock.canonical_key("a/b") and ".." not in reslock.canonical_key("..")


def test_second_acquire_is_blocked_and_names_holder(tmp_path):
    p = Paths(runtime_root=tmp_path)
    with reslock.operation_lock(p, "radio.433", "build", "daemon"):
        with pytest.raises(reslock.ResourceBusy) as ei:
            with reslock.operation_lock(p, "radio.433", "start", "kiss"):
                pass
        # the conflict diagnostic names resource, holder operation, and target
        assert ei.value.key == "radio.433"
        assert ei.value.holder.get("operation") == "build"
        assert ei.value.holder.get("target") == "daemon"


def test_lock_released_after_operation(tmp_path):
    p = Paths(runtime_root=tmp_path)
    with reslock.operation_lock(p, "radio.433", "build", "daemon"):
        pass
    # now free again
    with reslock.operation_lock(p, "radio.433", "start", "kiss"):
        assert reslock.read_owner(p, "radio.433")["operation"] == "start"
    assert reslock.read_owner(p, "radio.433") is None      # owner record cleared


def _fill_the_disk(monkeypatch):
    """From here on every write under the runtime root fails as on a full disk."""
    def full(paths, path, data, mode=0o600):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(runtime_fs, "atomic_write_bytes", full)


def _a_dead_holders_record(p, key):
    """An owner record on disk with the lock free, as a holder that was killed leaves it."""
    with reslock.operation_lock(p, key, "build", "daemon"):
        left = json.dumps(reslock.read_owner(p, key))
    runtime_fs.write_marker(p, reslock._owner_path(p, key), left)
    assert reslock.read_owner(p, key)["operation"] == "build"


@pytest.mark.parametrize("blocking", [False, True])
@pytest.mark.parametrize("operation", ["stop", "kill"])
def test_a_stop_or_kill_holds_its_lock_when_the_owner_record_cannot_be_written(tmp_path, monkeypatch, operation,
                                                                               blocking):
    # The flock is the lock: on a full disk it is taken and exclusive, with no record. The dead holder's record is
    # gone, so the conflict names no process that does not hold the lock.
    p = Paths(runtime_root=tmp_path)
    _a_dead_holders_record(p, "radio.433")
    _fill_the_disk(monkeypatch)
    with reslock.operation_lock(p, "radio.433", operation, "kiss", blocking=blocking):
        with pytest.raises(reslock.ResourceBusy) as ei:
            with reslock.operation_lock(p, "radio.433", "start", "kiss"):
                pass
        assert ei.value.holder == {}
    with reslock.operation_lock(p, "radio.433", operation, "kiss"):       # released again
        pass


@pytest.mark.parametrize("blocking", [False, True])
def test_another_operation_fails_when_its_owner_record_cannot_be_written(tmp_path, monkeypatch, blocking):
    p = Paths(runtime_root=tmp_path)
    _fill_the_disk(monkeypatch)
    with pytest.raises(OSError) as ei:
        with reslock.operation_lock(p, "radio.433", "restart", "kiss", blocking=blocking):
            pass
    assert ei.value.errno == errno.ENOSPC
    with reslock.operation_lock(p, "radio.433", "stop", "kiss"):          # and holds no lock
        pass


@pytest.mark.parametrize("operation,ends_in_error", [("stop", False), ("kill", False), ("restart", True)])
def test_an_owner_record_that_cannot_be_removed_ends_only_other_operations_in_an_error(tmp_path, monkeypatch, operation,
                                                                                       ends_in_error):
    # What the operation did stands: a stop or a kill reports it. The lock is free either way.
    p, done = Paths(runtime_root=tmp_path), []

    def full(paths, path, **kw):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(runtime_fs, "unlink", full)
    with pytest.raises(OSError) if ends_in_error else nullcontext():
        with reslock.operation_lock(p, "radio.433", operation, "kiss"):
            done.append(operation)
    assert done == [operation]
    monkeypatch.undo()
    with reslock.operation_lock(p, "radio.433", "start", "kiss"):
        assert reslock.read_owner(p, "radio.433")["operation"] == "start"


@pytest.fixture
def running_kiss(tmp_path):
    """(service, process): kiss@r1 runs as a real process with its launch record."""
    radios_fixture.write(tmp_path)
    svc = _svc(tmp_path)
    kiss = svc.stack("kiss")
    proc = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
    try:
        assert svc._lifecycle().record_launch(kiss, kiss.component("loraham-kiss-tnc"), proc.pid, band="433",
                                              extra={"rid": "r1"})
        yield svc, proc
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_a_stop_on_a_full_disk_stops_the_stack(running_kiss, monkeypatch):
    svc, proc = running_kiss
    _fill_the_disk(monkeypatch)
    res = svc.stop("kiss", apply=True, inst=Instance("r1", band="433"))
    assert res.ok, (res.summary, res.details)
    assert proc.wait(timeout=10) is not None


def test_a_restart_on_a_full_disk_is_refused_and_stops_nothing(running_kiss, monkeypatch):
    # A restart could stop the stack there and then not start it: it is refused before its stop.
    svc, proc = running_kiss
    _fill_the_disk(monkeypatch)
    res = svc.restart("kiss", apply=True, inst=Instance("r1", band="433"))
    assert not res.ok, res.summary
    assert proc.poll() is None
    assert svc._lifecycle().owned_records("loraham-kiss-tnc", role=None)        # its launch record stands


def test_a_stop_on_a_read_only_disk_is_refused_in_one_line(running_kiss, monkeypatch):
    # No lock file can be opened for writing there: the stop says so and sends no signal.
    svc, proc = running_kiss

    def read_only(paths, path):
        raise OSError(errno.EROFS, "Read-only file system")
    monkeypatch.setattr(runtime_fs, "open_lock", read_only)
    res = svc.stop("kiss", apply=True, inst=Instance("r1", band="433"))
    assert not res.ok and "Cannot stop" in res.summary and "Read-only file system" in res.summary, res.summary
    assert proc.poll() is None


def _hold(root, key, secs):
    from lhpc.core import reslock as rl
    from lhpc.core.paths import Paths as P
    with rl.operation_lock(P(runtime_root=root), key, "build", "daemon"):
        time.sleep(secs)  # wallclock: a real holder process keeps the lock while the test runs


@pytest.mark.wallclock("a real holder process in its own interpreter; its claim is polled, bounded at 30 s")
def test_dead_holder_lock_is_free(tmp_path):
    # A separate process holds the lock, then DIES -> the flock is auto-released by the
    # kernel, so a new acquisition succeeds (stale-lock recovery is intrinsic).
    p = Paths(runtime_root=tmp_path)
    # spawn (not fork): forking a multi-threaded pytest process raises a Py3.13 DeprecationWarning
    # (fork-in-threaded -> possible child deadlock). spawn re-execs a clean interpreter — no warning.
    proc = mp.get_context("spawn").Process(target=_hold, args=(tmp_path, "radio.868", 30))
    proc.start()
    try:
        # `spawn` re-execs a fresh interpreter, which on a loaded box (a full matrix run on a Pi)
        # can take well over the old 2 s budget. Falling through a too-short poll made the
        # assertion below test an UNHELD lock and fail spuriously — so wait longer and prove the
        # holder actually published before asserting anything about contention.
        for _ in range(1500):
            if reslock.read_owner(p, "radio.868"):
                break
            time.sleep(0.02)
        assert reslock.read_owner(p, "radio.868"), "holder process never claimed the lock"
        with pytest.raises(reslock.ResourceBusy):           # still held
            with reslock.operation_lock(p, "radio.868", "start", "x"):
                pass
        proc.terminate(); proc.join()
        # holder gone -> lock free
        with reslock.operation_lock(p, "radio.868", "start", "x"):
            pass
    finally:
        if proc.is_alive():
            proc.kill(); proc.join()


def test_lock_file_rejects_symlink_leaf(tmp_path):
    import os
    from lhpc.core.paths import PathContainmentError
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "state" / "locks").mkdir(parents=True)
    outside = tmp_path / "evil.lock"; outside.write_text("")
    os.symlink(outside, tmp_path / "state" / "locks" / "radio.433.lock")
    with pytest.raises((OSError, PathContainmentError)):
        with reslock.operation_lock(p, "radio.433", "build", "daemon"):
            pass


# --- §12 lifecycle dispatch lock (re-entrancy-safe) --------------------------

def test_concurrent_lifecycle_op_is_blocked(tmp_path):
    svc = _svc(tmp_path)
    svc._SELF_LOCK_WAIT_S = 0.2          # fast contention (default 5.0s just delays the refusal)
    # hold the daemon's lifecycle lock -> an external start must be refused (not race)
    with reslock.operation_lock(svc._paths, "lifecycle.daemon", "stop", "daemon"):
        res = svc.run_action("start", "daemon", apply=True)
    assert not res.ok and "Cannot start" in res.summary


# --- §12 same-process claims: serialize, the publication window, the bounded grace -------

def _hold_lock_unpublished(root: str, key: str) -> None:
    """Hold ONLY the flock, never publishing an owner record — the unidentifiable-holder state.
    Module-level so `spawn` can pickle it; `spawn` (not fork) avoids the Py3.13
    fork-in-threaded-process warning the suite gates on."""
    import fcntl
    import time as _t
    from lhpc.core import reslock, runtime_fs
    from lhpc.core.paths import Paths as _P
    paths = _P(runtime_root=__import__("pathlib").Path(root))
    lockfile = paths.under("state", "locks", reslock.canonical_key(key) + ".lock")
    fh = runtime_fs.open_lock(paths, lockfile)
    fcntl.flock(fh, fcntl.LOCK_EX)
    _t.sleep(60)  # wallclock: a real holder process keeps the flock while the test runs


def _lock_is_held(svc, key: str) -> bool:
    """True when the flock is taken, independently of whether ownership was published."""
    import fcntl
    from lhpc.core import reslock, runtime_fs
    path = svc._paths.under("state", "locks", reslock.canonical_key(key) + ".lock")
    try:
        fh = runtime_fs.open_lock(svc._paths, path)
    except OSError:
        return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        fh.close()


def test_same_process_claim_waits_then_succeeds(tmp_path, monkeypatch):
    """Two overlapping controller ops in DIFFERENT threads of the SAME process that share a claim
    must SERIALIZE (wait), not fail with "your own stack is busy". A different-process holder
    still fails fast (covered by reslock's external-contention tests).

    This owns the OTHER branch of `_acquire_key` from the test below: here ownership IS published,
    so the contender identifies the holder as our own pid and enters the bounded retry loop. The
    holder therefore waits for that contention to be OBSERVED before releasing — with a fixed
    sleep instead, a contender that arrived after the holder had already let go would find the
    lock free, never wait at all, and still satisfy the assertion.
    """
    import contextlib
    import threading
    from lhpc.core import reslock

    svc = _svc(tmp_path)
    svc._SELF_LOCK_WAIT_S = 3.0
    key = "claim.loraham.daemon-socket.433"
    held, released, contended = threading.Event(), threading.Event(), threading.Event()

    real_lock = reslock.operation_lock

    @contextlib.contextmanager
    def watch_busy(paths, k, op, target, *a, **kw):
        # Every refusal of THIS key is one turn of the contender's retry loop.
        try:
            with real_lock(paths, k, op, target, *a, **kw) as v:
                yield v
        except reslock.ResourceBusy:
            if reslock.canonical_key(k) == key:
                contended.set()
            raise

    monkeypatch.setattr(reslock, "operation_lock", watch_busy)

    def hold():
        with real_lock(svc._paths, key, "stop", "meshcom"):
            # `operation_lock` publishes the owner record before it yields, so the state is
            # already true here — assert it rather than polling for it. (An UNPUBLISHED owner is
            # a different branch, exercised by the test below.)
            assert reslock.read_owner(svc._paths, key), "operation_lock yielded without an owner"
            held.set()
            contended.wait(10.0)      # ...and hold until the contender has actually been refused
            released.set()

    t = threading.Thread(target=hold)
    t.start()
    try:
        assert held.wait(5.0), "holder never published its ownership record"
        with contextlib.ExitStack() as st:
            svc._acquire_key(st, key, "start", "kiss")    # waits for the same-process holder
            assert contended.is_set(), "the claim was never contended — nothing was serialized"
            assert released.is_set()                      # proved it waited past the release
    finally:
        contended.set()                                   # never leave the holder parked
        t.join(10.0)


def test_same_process_claim_retries_while_ownership_is_unpublished(tmp_path, monkeypatch):
    """REGRESSION: `operation_lock` takes the flock and only THEN writes its `.owner` record. A
    second same-process thread arriving inside that window got a ResourceBusy whose holder was
    unidentifiable, was treated as an EXTERNAL conflict, and failed immediately instead of
    serializing — intermittently, and most often under load (i.e. exactly when two controller
    threads overlap). Here publication is deliberately delayed to make that window deterministic."""
    import threading, contextlib
    from lhpc.core import reslock, runtime_fs
    svc = _svc(tmp_path)
    svc._SELF_LOCK_WAIT_S = 3.0
    key = "claim.loraham.daemon-socket.433"
    flocked = threading.Event()
    publish_now = threading.Event()
    released = threading.Event()

    real_write_marker = runtime_fs.write_marker

    def slow_publish(paths, path, text, *a, **k):
        # Only the OWNER record of this key is delayed; every other marker write is untouched.
        if path.name.endswith(".owner"):
            flocked.set()
            publish_now.wait(5.0)
        return real_write_marker(paths, path, text, *a, **k)

    monkeypatch.setattr(runtime_fs, "write_marker", slow_publish)

    def hold():
        with reslock.operation_lock(svc._paths, key, "stop", "meshcom"):
            released.set()          # ordered BEFORE the flock is dropped, so no wait is needed

    # The production seam this test is ABOUT: reslock serializes taking the flock with publishing
    # the owner record on a per-key mutex (reslock._PUBLISH_LOCKS), so no other thread here can
    # ever see one without the other. Wrap that mutex so the test can observe the contender
    # BLOCKING on it — the exact moment the serialization is doing its job. Waiting for that
    # instead of sleeping is what makes this deterministic, and asserting it is what keeps the
    # test able to fail: if the serialization were removed the contender would not block here at
    # all, it would flock-fail against an unpublished owner and be refused as an external holder,
    # which is the defect.
    contending = threading.Event()

    class _WatchedLock:
        def __init__(self, inner):
            self._inner = inner

        def acquire(self, *a, **kw):
            if self._inner.locked():          # held by the publisher -> we are about to WAIT
                contending.set()
            return self._inner.acquire(*a, **kw)

        def release(self):
            return self._inner.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_exc):
            self.release()

    # via monkeypatch: the registry is process-global and must not leak to other tests.
    monkeypatch.setitem(reslock._PUBLISH_LOCKS, key, _WatchedLock(threading.Lock()))

    t = threading.Thread(target=hold); t.start()
    try:
        assert flocked.wait(5.0), "holder never reached the publication window"
        # The flock IS held and the owner record does NOT exist yet — the ambiguous state.
        assert reslock.read_owner(svc._paths, key) is None
        contender = {}
        def acquire():
            try:
                with contextlib.ExitStack() as st:
                    svc._acquire_key(st, key, "start", "kiss")
                    contender["ok"] = released.is_set()      # serialized behind the holder
            except reslock.ResourceBusy as exc:
                contender["busy"] = str(exc)
        c = threading.Thread(target=acquire, name="contender"); c.start()
        assert contending.wait(10.0), (
            "the contender never blocked on the publish mutex — acquire and publish are no "
            "longer serialized, so an overlapping op of OURS can see a flock with no owner "
            "record and be refused as an external holder")
        assert reslock.read_owner(svc._paths, key) is None    # still the ambiguous window
        publish_now.set()                                     # ownership becomes visible
        c.join(10.0)
    finally:
        publish_now.set()
        t.join(10.0)
    assert "busy" not in contender, f"retried window still reported busy: {contender}"
    assert contender.get("ok") is True, contender


@pytest.mark.wallclock("a real holder process in its own interpreter; its flock is polled, bounded at 10 s (the "
                       "admission wait itself is on the fake clock)")
def test_an_unknown_owner_fails_at_once_without_a_grace(tmp_path, monkeypatch, fake_clock):
    """An UNIDENTIFIABLE holder must not become a five-second stall: it is an external conflict and
    surfaces the typed ResourceBusy at once (service_admission._acquire_key: the old timing-based grace is
    gone). Proven with a lock held by a real external process whose owner record never appears. The
    admission's own wait is on the fake clock: each of its polls advances it and never blocks, so
    `waited` is exactly what it waited: nothing."""
    import contextlib, time, types
    import multiprocessing as mp
    import pytest as _pytest
    from lhpc.core import reslock, service_admission
    svc = _svc(tmp_path)
    svc._SELF_LOCK_WAIT_S = 5.0
    key = "claim.loraham.daemon-socket.433"
    proc = mp.get_context("spawn").Process(target=_hold_lock_unpublished,
                                           args=(str(tmp_path), key))
    proc.start()
    try:
        for _ in range(500):                                 # wait for the flock, NOT the owner
            if _lock_is_held(svc, key):
                break
            time.sleep(0.02)
        assert _lock_is_held(svc, key), "external holder never took the lock"
        assert reslock.read_owner(svc._paths, key) is None   # deliberately never published
        monkeypatch.setattr(service_admission, "time", types.SimpleNamespace(
            monotonic=fake_clock.monotonic, sleep=fake_clock.sleep, time=fake_clock.time))
        started = fake_clock.monotonic()
        with _pytest.raises(reslock.ResourceBusy):
            with contextlib.ExitStack() as st:
                svc._acquire_key(st, key, "start", "kiss")
        waited = fake_clock.monotonic() - started
        # bounded by the grace, nowhere near the same-process budget
        assert waited == 0.0, f"waited {waited:.2f}s for an external holder — it must fail fast"
    finally:
        proc.terminate(); proc.join(10)
        if proc.is_alive():
            proc.kill(); proc.join()


@pytest.mark.needs_nonroot
@pytest.mark.parametrize("umask", [0o277, 0o777])
def test_a_fresh_root_under_a_strict_umask_takes_its_locks(tmp_path, umask):
    """Finding 31: the lock folder and files were created under the caller's umask; under 0277
    they came out 0500/0400 and the next lock could not be created (PermissionError); under 0777
    the new folder was 0000 and could not even be opened. The lock layer now makes each folder it
    creates under the (existing) runtime root 0700 and each lock file 0600, whatever the umask."""
    import os
    import stat
    paths = Paths(runtime_root=tmp_path)
    old = os.umask(umask)
    try:
        with reslock.operation_lock(paths, "first", "op"):
            pass
        with reslock.operation_lock(paths, "second", "op"):     # a second file in that folder
            pass
        with reslock.operation_lock(paths, "first", "op"):      # and the first one again
            pass
    finally:
        os.umask(old)
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    locks = tmp_path / "state" / "locks"
    assert mode(tmp_path / "state") == 0o700 and mode(locks) == 0o700
    files = sorted(p.name for p in locks.glob("*.lock"))
    assert len(files) == 2 and all(mode(locks / f) == 0o600 for f in files)
