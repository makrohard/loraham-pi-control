"""task admission is a HELD interprocess lock (`controller-task-admission`), acquired as
lock-order #1 around a task's check→reserve/spawn. It refuses new task-starts while a controller
self-update or uninstall is pending, is reentrant per thread (nested start in an admitted restart),
and does NOT gate stop (needed to quiesce during uninstall). A second ControllerService on the same
root contends on the same flock."""


import contextlib
import errno
import os
import threading
import time
import pytest
from pathlib import Path
from lhpc.core import reslock, runtime_fs, updater_units
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path)))
    svc.bootstrap(apply=True)
    return svc


def _guard(tmp_path):
    (Path(tmp_path) / updater_units.UNINSTALL_GUARD).write_text('{"pid": 1, "nonce": "x"}')


def test_gate_clear_when_no_update_or_uninstall(tmp_path):
    svc = _svc(tmp_path)
    assert svc.uninstall_guard_blocks() is False
    assert svc._task_admission_blocked() is None


def test_absent_runtime_root_is_zero_mutation_pass(tmp_path):
    # No bootstrap: runtime root absent -> admission is skipped (no lockfile, no state dir created).
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path) / "nope"))
    import contextlib
    with contextlib.ExitStack() as stack:
        svc._admit(stack, "build", "daemon")           # no raise, no mutation
    assert not (Path(tmp_path) / "nope").exists()


def test_apply_task_starts_refused_during_uninstall(tmp_path):
    svc = _svc(tmp_path)
    # The stack must be INSTALLED: `build()` refuses an absent source before it reaches
    # admission (both are zero-mutation refusals, but this test is about the ADMISSION one).
    for c in svc.stack("daemon").components:
        if c.source:
            (tmp_path / c.source.path).mkdir(parents=True, exist_ok=True)
    _guard(tmp_path)
    assert svc.build("daemon", apply=True).data.get("admission_blocked")
    assert svc.install("daemon", apply=True).data.get("admission_blocked")
    assert svc.start("daemon", apply=True).data.get("admission_blocked")
    assert svc.auto_install(apply=True, emit=lambda *_: None).data.get("admission_blocked")
    _, admission, _ = svc.spawn_web_job("build", "daemon")
    assert admission == "blocked"
    assert svc.hmac_apply_start("meshcom", "enable").data.get("admission_blocked")


def test_dry_run_is_preserved_during_uninstall(tmp_path):
    svc = _svc(tmp_path)
    _guard(tmp_path)
    assert not svc.build("daemon", apply=False).data.get("admission_blocked")
    assert not svc.install("daemon", apply=False).data.get("admission_blocked")


def test_stop_is_allowed_during_uninstall(tmp_path):
    # uninstall writes .lhpc-uninstalling FIRST, so an APPLIED stop must still run to quiesce.
    svc = _svc(tmp_path)
    _guard(tmp_path)
    res = svc.stop("daemon", apply=True)
    assert not res.data.get("admission_blocked")       # NOT an admission refusal


def test_restart_refuses_before_any_stop_when_pending(tmp_path):
    # restart acquires admission at its OUTER boundary — so when update/uninstall is pending it
    # refuses BEFORE issuing any stop (a real applied restart, no monkeypatching the boundary).
    svc = _svc(tmp_path)
    stops = []
    orig_stop = ControllerService.stop
    ControllerService.stop = lambda self, *a, **k: stops.append(a) or orig_stop(self, *a, **k)
    try:
        _guard(tmp_path)
        r = svc.restart("daemon", apply=True)
        assert r.data.get("admission_blocked")         # refused
        assert stops == []                             # ... before any stop was attempted
    finally:
        ControllerService.stop = orig_stop


def test_second_service_contends_on_the_admission_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(ControllerService, "_SELF_LOCK_WAIT_S", 0.2)   # keep the contention test fast
    a = _svc(tmp_path)
    b = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path)))
    held, release = threading.Event(), threading.Event()

    def hold_admission():
        with a._admission_guard("build", "daemon"):    # instance A holds the flock
            held.set()
            release.wait(30)      # the way out for a contender that waits without end, not the release

    t = threading.Thread(target=hold_admission, daemon=True)
    t.start()
    try:
        assert held.wait(3)
        # Instance B (same runtime root) must CONTEND — its start cannot acquire admission.
        res = b.start("daemon", apply=True)
        assert not res.ok and "'controller-task-admission'" in res.summary, res.summary
    finally:
        release.set()
        t.join(3)


def test_guard_absent_does_not_block(tmp_path):
    assert _svc(tmp_path).uninstall_guard_blocks() is False


def test_guard_present_of_any_kind_blocks(tmp_path):
    import os
    for maker in (
        lambda p: p.write_text("x"),                       # regular
        lambda p: p.mkdir(),                               # directory
        lambda p: os.mkfifo(p),                            # FIFO
    ):
        sub = Path(tmp_path) / f"r{id(maker)}"
        sub.mkdir()
        svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=sub))
        assert svc.bootstrap(apply=True).ok
        maker(sub / updater_units.UNINSTALL_GUARD)
        assert svc.uninstall_guard_blocks() is True


def test_guard_symlink_blocks(tmp_path):
    import os
    svc = _svc(tmp_path)
    (Path(tmp_path) / "elsewhere").write_text("x")
    os.symlink(Path(tmp_path) / "elsewhere", Path(tmp_path) / updater_units.UNINSTALL_GUARD)
    assert svc.uninstall_guard_blocks() is True             # a symlinked guard is present -> blocks


def test_guard_state_escape_is_unsafe_not_absent(tmp_path):
    # An escaping/uninspectable path is 'unsafe' (blocks), NEVER conflated with 'absent' — the exact
    # fail-open the old _marker_present had.
    from lhpc.core import runtime_fs
    paths = Paths(runtime_root=Path(tmp_path))
    assert runtime_fs.guard_state(paths, Path("/etc/hostname")) == "unsafe"
    assert runtime_fs.guard_state(paths, paths.under(updater_units.UNINSTALL_GUARD)) == "absent"


def test_admission_acquired_before_config_stable(tmp_path, monkeypatch):
    import contextlib
    svc = _svc(tmp_path)
    order = []
    real_admit = ControllerService._admit
    def spy_admit(self, stack, op, target=""):
        if op in ("start", "restart"):
            order.append("admit")
        return real_admit(self, stack, op, target)
    real_cfg = ControllerService._config_stable
    @contextlib.contextmanager
    def spy_cfg(self, exclusive=False):
        order.append("config")
        with real_cfg(self, exclusive):
            yield
    monkeypatch.setattr(ControllerService, "_admit", spy_admit)
    monkeypatch.setattr(ControllerService, "_config_stable", spy_cfg)
    r = svc.start("daemon", apply=True)
    assert not r.ok and not r.data.get("admission_blocked")  # refused past admission: not installed
    assert order[:2] == ["admit", "config"], order       # admission is lock-order #1, BEFORE config


def test_start_refused_by_guard_does_not_clear_daemon_feed(tmp_path, monkeypatch):
    # an applied start refused by a pending uninstall must NOT clear daemon-feed state (the
    # clear happens INSIDE admission, after it is granted).
    svc = _svc(tmp_path)
    _guard(tmp_path)
    cleared = []
    monkeypatch.setattr(ControllerService, "clear_daemon_feed", lambda self, b: cleared.append(b))
    r = svc.start("daemon", apply=True)
    assert r.data.get("admission_blocked")
    assert cleared == []                                 # feed untouched


def test_second_thread_start_and_config_do_not_invert(tmp_path):
    # Deterministic: one thread holds admission; a second thread's applied start must contend on
    # admission (its lock-order #1) and refuse typed — it can NEVER acquire config first and then wait
    # on admission (the old inversion), so no deadlock/hang.
    import threading
    svc = _svc(tmp_path)
    other = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path)))
    other._SELF_LOCK_WAIT_S = 0.2
    held, release = threading.Event(), threading.Event()

    def hold():
        with svc._admission_guard("holder"):
            held.set(); release.wait(30)      # the way out for a contender that waits without end, not the release
    t = threading.Thread(target=hold, daemon=True); t.start()
    try:
        assert held.wait(3)
        r = other.start("daemon", apply=True)            # completes (no deadlock), typed refusal
        assert not r.ok and "'controller-task-admission'" in r.summary, r.summary
    finally:
        release.set(); t.join(3)


@pytest.fixture
def held_admission(tmp_path, monkeypatch):
    """Yields (svc_b) while a second service (svc_a) HOLDS admission on the same root."""
    monkeypatch.setattr(ControllerService, "_SELF_LOCK_WAIT_S", 0.2)   # fast contention
    a = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path)))
    a.bootstrap(apply=True)
    b = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path)))
    held, release = threading.Event(), threading.Event()

    def hold():
        with a._admission_guard("holder"):
            held.set()
            release.wait(30)      # the way out for a contender that waits without end, not the release
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    try:
        assert held.wait(5)
        yield b
    finally:
        release.set()
        t.join(5)


@pytest.fixture
def held_as(tmp_path, monkeypatch):
    """`held_as(op, target)` takes the real task lock as `op` from a second service and returns
    (the contending service, the record's start time as HH:MM in the test's own zone, five hours behind UTC)."""
    monkeypatch.setattr(ControllerService, "_SELF_LOCK_WAIT_S", 0.0)
    a, b = _svc(tmp_path), _svc(tmp_path)
    with monkeypatch.context() as zone, contextlib.ExitStack() as stack:
        zone.setenv("TZ", "EST5")
        time.tzset()

        def take(op, target=""):
            stack.enter_context(reslock.operation_lock(a._paths, a.ADMISSION_KEY, op, target, stamp=1_766_100_000.0))
            return b, "18:20"                                        # 23:20 UTC
        yield take
    time.tzset()


# The ways to ask for a task while another one holds the task lock
# (the console's update button: tests/install/test_selfupdate_service.py).
BLOCKED = {
    "web-start": lambda s: s.spawn_start_job("start", "daemon"),
    "web-build": lambda s: s.spawn_web_job("build", "daemon"),
    "install": lambda s: s.install("daemon", apply=True),
    "auto-install": lambda s: s.auto_install(apply=True, emit=lambda *_: None),
    "self-update": lambda s: s.self_update_apply(),
    "self-update-operator": lambda s: s.self_update_apply_operator(),
    "self-update-helper": lambda s: s.self_update_run_service(),
    "uninstall-prep": lambda s: s.controller_uninstall_prep(),
}


def _refusal(answer):
    """The text of a typed refusal: no job and "blocked" from a web job, a failed result that says it contended from
    every other call."""
    if isinstance(answer, tuple):
        job, outcome, said = answer
        assert (job, outcome) == (None, "blocked"), answer
        return said
    assert not answer.ok and (answer.data.get("contended") or answer.data.get("prep_blocked") == "busy"), answer
    return answer.summary


@pytest.mark.parametrize("ask", BLOCKED.values(), ids=BLOCKED)
def test_a_task_blocked_by_auto_install_names_it_and_since_when(held_as, ask):
    svc, since = held_as("auto-install")
    said = _refusal(ask(svc))
    assert f"auto-install running since {since}" in said and "retry" not in said, said


@pytest.mark.parametrize("ask", BLOCKED.values(), ids=BLOCKED)
def test_a_task_blocked_by_a_job_being_started_keeps_its_retry_text(held_as, ask):
    """Control: each place's own text, which names no task."""
    svc, _since = held_as("web-job", "daemon")
    said = _refusal(ask(svc))
    assert "task is starting right now" in said and "running since" not in said, said


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS], ids=["full", "read-only"])
@pytest.mark.parametrize("ask", BLOCKED.values(), ids=BLOCKED)
def test_a_task_whose_lock_the_disk_refuses_says_why(tmp_path, monkeypatch, ask, code):
    """No holder is named: nobody holds the lock."""
    svc = _svc(tmp_path)

    def fails(*_a, **_k):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr(runtime_fs, "write_marker" if code == errno.ENOSPC else "open_lock", fails)
    answer = ask(svc)
    if isinstance(answer, tuple):
        assert answer[0] is None and answer[1] in ("blocked", "admission_blocked"), answer
        said = answer[2]
    else:
        assert not answer.ok and "lock-failed" in answer.data.values(), answer
        said = answer.summary
    assert os.strerror(code) in said and "right now" not in said, said


def test_another_lock_that_the_disk_refuses_is_not_called_the_task_lock(tmp_path):
    """Its callers have their own answer for it."""
    svc = _svc(tmp_path)
    (tmp_path / "state" / "locks" / "stack.daemon.lock").mkdir(parents=True)
    with pytest.raises(reslock.LockOpenError, match="stack.daemon"), contextlib.ExitStack() as stack:
        svc._acquire_key(stack, "stack.daemon", "start", "daemon")


def test_a_task_blocked_by_a_lock_without_a_record_keeps_its_retry_text(held_as):
    """The holder takes the lock a moment before it writes its record."""
    svc, _since = held_as("auto-install")
    svc._paths.under("state", "locks", svc.ADMISSION_KEY + ".owner").unlink()
    assert "task is starting right now" in _refusal(BLOCKED["web-start"](svc))


@pytest.mark.parametrize(("op", "target", "named"), [
    ("build", "src/daemon", "build of 'src/daemon' running since"),
    ("update", "", "update running since"),
    ("auto-install-spawn", "", "auto-install running since")])
def test_a_blocked_start_names_the_task_and_its_target(held_as, op, target, named):
    svc, since = held_as(op, target)
    assert f"{named} {since}" in _refusal(BLOCKED["web-start"](svc))


def test_install_contends_typed(held_admission):
    r = held_admission.install("daemon", apply=True)
    assert not r.ok and (r.data.get("contended") or r.data.get("admission_blocked"))


def test_an_install_of_every_stack_that_meets_a_task_names_its_own_retry(held_admission):
    r = held_admission.install(None, apply=True)                     # `lhpc install --yes`
    assert not r.ok and r.data.get("contended"), (r.summary, r.data)
    # red-before (8c71cb75): ['lhpc install None --source pinned --yes'], an unknown stack "None"
    assert r.next_commands == ["lhpc install --source pinned --yes"]


def test_auto_install_driver_contends_typed(held_admission):
    r = held_admission.auto_install(apply=True, emit=lambda *_: None)
    assert not r.ok and (r.data.get("contended") or r.data.get("admission_blocked"))
    # zero reservation left behind
    assert not (held_admission._paths.under("state", "auto-install-start.json")).exists()


def test_auto_install_spawn_contends_typed(held_admission):
    log, error = held_admission.spawn_auto_install_job({"daemon": {"install": True}})
    assert log is None and error                # (log_name, error) tuple -> typed refusal, no spawn
    # zero reservation created under contention
    assert not (held_admission._paths.under("state", "auto-install-start.json")).exists()


def test_web_job_spawn_contends_typed(held_admission):
    log, admission, reason = held_admission.spawn_web_job("build", "daemon")
    assert log is None and admission == "blocked"


def test_poststart_contends_typed(held_admission, set_call):
    set_call(held_admission)                                     # past the identity gate
    r = held_admission.poststart("meshcom", apply=True)          # a typed refusal, never a raise
    assert not r.ok and "'controller-task-admission'" in r.summary, r.summary


def test_hmac_cli_contends_typed(held_admission):
    msgs = []
    rc = held_admission.hmac_apply_cli("meshcom", "enable", emit=msgs.append)
    assert rc == 1 and len(msgs) == 1 and "HMAC" in msgs[0] and "busy" in msgs[0], msgs


def test_self_update_apply_contends_typed(held_admission):
    r = held_admission.self_update_apply()
    assert not r.ok and (r.data.get("contended") or r.data.get("admission_blocked"))
    # no request/in-flight marker written
    assert not (held_admission._paths.under("state", "selfupdate.inflight")).exists()


def test_restart_hook_fires_before_the_stop_and_a_refusal_stops_nothing(tmp_path, monkeypatch, set_call):
    """The detached web restart's admission hook runs at the restart transaction's
    pre-mutation boundary — under admission + config + lifecycle locks, after preflight — and
    BEFORE `stop()`. A refusing (superseded) hook leaves the running stack untouched: no stop, no
    start. The hook is never handed to the nested start."""
    from lhpc.core.services import ActionResult, ControllerService as _CS
    svc = _svc(tmp_path)
    set_call(svc)
    events = []
    monkeypatch.setattr(_CS, "stop", lambda self, t, **kw: events.append(("stop", t)) or
                        ActionResult(False, "stop stub — abort here"))
    monkeypatch.setattr(_CS, "_start_impl", lambda self, t, **kw: events.append(("start", t)) or
                        ActionResult(True, "start stub"))

    def refusing():
        events.append(("hook", svc._held_counts().get(svc.ADMISSION_KEY, 0) > 0))
        return ActionResult(False, "superseded")
    r = svc.restart("kiss", apply=True, _before_restart_locked=refusing)
    assert r.summary == "superseded"
    assert events == [("hook", True)]                       # under admission; nothing stopped/started

    def admitting():
        events.append(("hook", True))
        return None
    events.clear()
    r2 = svc.restart("kiss", apply=True, _before_restart_locked=admitting)
    assert events[:2] == [("hook", True), ("stop", "kiss")]  # hook BEFORE the stop
    assert not r2.ok and "stop was not verified" in r2.summary
    assert ("start", "kiss") not in events                 # aborted after the (stubbed) failed stop
