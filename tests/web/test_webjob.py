"""The detached web-job child lifecycle: tracking gate → mark_gate_passed → mark_running → terminal,
all attempt-id-guarded (parallels the HMAC driver gate)."""

import os

import pytest

from lhpc.core import build_launcher_runtime, jobresult, procident, webjob_gate
from lhpc.core import jobs
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

_LOG = "build-meshcom-qemu.log"
_A = "a" * 32
_B = "b" * 32


def _svc(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    svc.bootstrap(apply=True)
    return svc


def _job_marker(svc, attempt=_A):
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(svc._paths, _LOG, os.getpid(), "meshcom-qemu", "build",
                                 ident=ident, attempt_id=attempt)


def _spec(tmp_path, argv, attempt=_A):
    return {"steps": [{"argv": argv, "env_items": []}], "cwd": str(tmp_path),
            "runtime_root": str(tmp_path), "lock_names": [], "index_lock_name": "",
            "result_name": _LOG, "attempt_id": attempt, "op": "build",
            "target": "meshcom-qemu", "stack": "meshcom"}


def test_gate_matches_tracked_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    svc = _svc(tmp_path)
    _job_marker(svc, _A)
    assert webjob_gate.verify_tracked(svc._paths, _LOG, "build", "meshcom-qemu", _A, os.getpid())
    assert not webjob_gate.verify_tracked(svc._paths, _LOG, "build", "meshcom-qemu", _B, os.getpid())  # wrong attempt
    assert not webjob_gate.verify_tracked(svc._paths, _LOG, "test", "meshcom-qemu", _A, os.getpid())   # wrong op


def test_web_launcher_success_records_done(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    svc = _svc(tmp_path)
    _job_marker(svc)
    assert jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    build_launcher_runtime.run(_spec(tmp_path, ["true"]))
    assert jobresult._read_raw(svc._paths, _LOG)["state"] == "done"


def test_web_launcher_step_failure_records_failed_with_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    svc = _svc(tmp_path)
    _job_marker(svc)
    jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    try:
        build_launcher_runtime.run(_spec(tmp_path, ["false"]))
    except SystemExit as e:
        assert e.code == 1
    d = jobresult._read_raw(svc._paths, _LOG)
    assert d["state"] == "failed" and d["detail"]


def test_web_launcher_gate_refusal_leaves_startup_unverified(tmp_path, monkeypatch):
    # No job marker → gate never passes → child exits WITHOUT mutation; the reservation keeps
    # startup_unverified (→ the projection derives unsafe).
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.2")
    svc = _svc(tmp_path)
    jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    raised = False
    try:
        build_launcher_runtime.run(_spec(tmp_path, ["true"]))
    except SystemExit:
        raised = True
    assert raised
    d = jobresult._read_raw(svc._paths, _LOG)
    assert d["state"] == "starting" and d["startup_unverified"] is True


def test_web_launcher_superseded_attempt_runs_no_step(tmp_path, monkeypatch):
    # The reservation holds a NEWER attempt (B); this child (A) passes its own gate but mark_running(A)
    # fails → it must run no step and leave B's reservation intact.
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    svc = _svc(tmp_path)
    _job_marker(svc, _A)                                   # job marker tracks attempt A
    jobresult.reserve(svc._paths, _LOG, _B, "build", "meshcom-qemu", "meshcom", [])   # result marker is attempt B
    # sentinel file a build step would create — must NOT appear
    sentinel = tmp_path / "ran.txt"
    try:
        build_launcher_runtime.run(_spec(tmp_path, ["touch", str(sentinel)], attempt=_A))
    except SystemExit:
        pass
    assert not sentinel.exists()                           # gate passed (A) but mark_running(A) failed → no step
    assert jobresult._read_raw(svc._paths, _LOG)["attempt_id"] == _B   # B's reservation untouched


# ---- race/correctness fixes: liveness, unverified-timeout, handshake, spawn/install ------------


def test_is_live_attempt_requires_log_attempt_and_identity(tmp_path):
    svc = _svc(tmp_path)
    _job_marker(svc, _A)
    assert webjob_gate.is_live_attempt(svc._paths, _LOG, _A)
    assert not webjob_gate.is_live_attempt(svc._paths, _LOG, _B)          # wrong attempt
    assert not webjob_gate.is_live_attempt(svc._paths, "test-other.log", _A)   # no marker


def _timeout_env(monkeypatch):
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    monkeypatch.setenv("LHPC_BUILD_STEP_TIMEOUT_S", "0.3")


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
@pytest.mark.wallclock("the runaway guard against a real child is the case")
def test_unverified_timeout_step_records_unsafe(tmp_path, monkeypatch):
    from lhpc.core import proctree
    _timeout_env(monkeypatch)
    monkeypatch.setattr(proctree, "terminate_session", lambda *a, **k: proctree.Termination.UNVERIFIED)
    svc = _svc(tmp_path)
    _job_marker(svc)
    jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    try:
        build_launcher_runtime.run(_spec(tmp_path, ["sleep", "5"]))
    except SystemExit:
        pass
    assert jobresult._read_raw(svc._paths, _LOG)["state"] == "unsafe"     # cessation UNPROVEN → unsafe


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
@pytest.mark.wallclock("the runaway guard against a real child is the case")
def test_proven_terminated_timeout_step_records_failed(tmp_path, monkeypatch):
    from lhpc.core import proctree
    _timeout_env(monkeypatch)
    monkeypatch.setattr(proctree, "terminate_session", lambda *a, **k: proctree.Termination.TERMINATED)
    svc = _svc(tmp_path)
    _job_marker(svc)
    jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    try:
        build_launcher_runtime.run(_spec(tmp_path, ["sleep", "5"]))
    except SystemExit:
        pass
    d = jobresult._read_raw(svc._paths, _LOG)
    assert d["state"] == "failed"                                         # proven stop → ordinary failed
    # ... named as a timeout, with the limit that fired and its effective value (the env's 0.3 s)
    assert d["detail"].startswith("timed out (runaway guard 0.3 s): sleep 5"), d["detail"]  # rule-10: a sentence for people (rule B2); no typed field carries it


@pytest.mark.wallclock("the stall rule against a real quiet child is the case")
@pytest.mark.slow
def test_web_build_stalled_detail(tmp_path, monkeypatch):
    # F42: a Build step whose session shows no activity is ended as STALLED, and the attempt record
    # says so with the effective stall window (1 s here, not the default 10 min).
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    monkeypatch.setenv("LHPC_BUILD_STALL_S", "1")
    svc = _svc(tmp_path)
    _job_marker(svc)
    jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    with pytest.raises(SystemExit) as e:
        build_launcher_runtime.run({**_spec(tmp_path, ["sleep", "30"]), "sample_s": 0.2})
    assert e.value.code == 124
    d = jobresult._read_raw(svc._paths, _LOG)
    assert d["state"] == "failed"
    assert d["detail"].startswith("timed out (stalled, no activity for 1 s): sleep 30"), d["detail"]  # rule-10: a sentence for people (rule B2); no typed field carries it


def test_handshake_uses_attempt_and_admitted_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_WEB_ADMIT_TIMEOUT_S", "0.2")
    svc = _svc(tmp_path)
    assert jobresult.reserve(svc._paths, _LOG, _A, "build", "meshcom-qemu", "meshcom", [])
    # a marker for ANOTHER attempt = superseded → blocked immediately (not pending)
    assert svc._web_admit_handshake(_LOG, _B) == ("blocked", "job attempt was superseded")
    # still starting for OUR attempt → pending after the (short) window
    assert svc._web_admit_handshake(_LOG, _A)[0] == "pending"
    # admitted → admitted
    jobresult.mark_gate_passed(svc._paths, _LOG, _A); jobresult.mark_running(svc._paths, _LOG, _A)
    assert svc._web_admit_handshake(_LOG, _A) == ("admitted", "")
    # ran then failed (admitted=True) → still admitted; a never-admitted terminal → blocked
    jobresult.terminalize(svc._paths, _LOG, _A, "failed", detail="step failed")
    assert svc._web_admit_handshake(_LOG, _A) == ("admitted", "")
    lg2 = "build-x.log"
    jobresult.reserve(svc._paths, lg2, _A, "build", "meshcom-qemu", "meshcom", [])
    jobresult.terminalize(svc._paths, lg2, _A, "failed", detail="blocked: lock busy")  # never admitted
    assert svc._web_admit_handshake(lg2, _A)[0] == "blocked"


def _fake_spawn(monkeypatch, pid):
    from lhpc.core.lifecycle import Lifecycle
    monkeypatch.setattr(Lifecycle, "spawn_job",
                        lambda self, name, argv, cwd, env=None: (f"{name}.log", pid))


def test_spawn_web_job_proven_terminated_primary_blocks_no_secondaries(tmp_path, monkeypatch):
    import os
    svc = _svc(tmp_path)
    _fake_spawn(monkeypatch, os.getpid())
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, life, ln, pid, cid, op, attempt_id="", **k:
                        (jobs.TrackOutcome.TERMINATED,
                         f"{op} '{cid}' spawned but its job marker could not be persisted; "
                         "the process was terminated (not left orphaned)."))
    log, admission, reason = svc.spawn_web_job("build", "meshcom")
    assert log is None and admission == "blocked" and "terminated" in reason
    # only the primary's (failed) marker exists — no secondary component job spawned
    assert len(jobresult.read_results(svc._paths)) <= 1


@pytest.mark.parametrize("op, target, primary, expected", [
    ("build", "meshcom", "meshcom-qemu", 0.0),            # the raw manifest value (0 = none): the
                                                          # launcher applies progress.build_limits
    ("test", "meshcore", "meshcore-node", 900.0),         # the manifest test_timeout
])
def test_spawn_web_job_launcher_carries_the_manifest_timeout(tmp_path, monkeypatch, op, target,
                                                             primary, expected):
    import os

    from lhpc.core import commands
    svc = _svc(tmp_path)
    _fake_spawn(monkeypatch, os.getpid())
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, life, ln, pid, cid, op, attempt_id="", **k:
                        (jobs.TrackOutcome.TERMINATED,
                         f"{op} '{cid}' spawned but its job marker could not be persisted; "
                         "the process was terminated (not left orphaned)."))
    seen = {}
    real = commands.render_build_launcher
    def _rec(*a, **kw):
        seen[kw.get("target")] = kw.get("step_timeout")
        return real(*a, **kw)
    monkeypatch.setattr(commands, "render_build_launcher", _rec)
    svc.spawn_web_job(op, target)
    assert seen[primary] == expected


# The unsafe decision follows the typed tracking outcome, whatever its message says.
_UNVERIFIED_MESSAGES = pytest.mark.parametrize("message", [
    "... could NOT be confirmed stopped — ORPHAN RISK; check ps.",
    "reworded: the stop was not proven",
], ids=["as-shipped", "reworded"])


@_UNVERIFIED_MESSAGES
def test_spawn_web_job_orphan_primary_blocks(tmp_path, monkeypatch, message):
    import os
    svc = _svc(tmp_path)
    _fake_spawn(monkeypatch, os.getpid())
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, life, ln, pid, cid, op, attempt_id="", **k:
                        (jobs.TrackOutcome.TERMINATION_UNVERIFIED, message))
    log, admission, reason = svc.spawn_web_job("build", "meshcom")
    assert log is None and admission == "blocked" and "Recover" in reason
    assert [rec["state"] for _log, rec in jobresult.read_results(svc._paths)] == ["unsafe"]


def test_spawn_web_job_launcher_write_failure_is_typed_and_settles_the_attempt(tmp_path, monkeypatch):
    # The launcher is written after the attempt is reserved: a failed write is a typed refusal, and
    # the reservation turns terminal so the next Build is not "already in progress" forever.
    from lhpc.core import runtime_fs

    def full_disk(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(runtime_fs, "write_launcher", full_disk)
    svc = _svc(tmp_path)
    for _ in range(2):
        log, admission, reason = svc.spawn_web_job("build", "meshcom")
        assert log is None and admission == "blocked" and "already in progress" not in reason
    recs = jobresult.read_results(svc._paths)
    assert recs and all(r["state"] == "failed" for _log, r in recs)


def test_spawn_web_job_blocked_by_same_source_derived_unsafe(tmp_path, monkeypatch):
    from lhpc.core import reslock
    svc = _svc(tmp_path)
    items, _ = svc._resolve("meshcom")
    comp = next(c for _, c in items if c.source and (c.build_steps or c.test_argv))
    keys = sorted({reslock.source_lock_key(comp.source.path)})
    # a starting + startup_unverified marker whose child is GONE (no job marker) → projects unsafe
    d = {"op": "build", "target": comp.id, "stack": "meshcom", "log": "build-prev.log",
         "attempt_id": _A, "state": "starting", "startup_unverified": True, "admitted": False,
         "source_keys": keys, "started_at": "2026-01-01T00:00:00Z", "finished_at": "", "detail": ""}
    assert jobresult._write(svc._paths, "build-prev.log", d)
    log, admission, reason = svc.spawn_web_job("build", "meshcom")
    assert log is None and admission == "blocked" and "unsafe" in reason and "Recover" in reason


def test_install_on_admit_false_installs_nothing(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    called = []
    monkeypatch.setattr(ControllerService, "_adopt_dev_fallback",
                        lambda self, *a, **k: called.append(1))
    r = svc.install("meshcom", apply=True, source="pinned", on_admit=lambda: False)
    assert not r.ok and "superseded" in r.summary.lower() and called == []
    assert r.details[0].startswith("  nothing to run here — ")  # rule-10: a sentence for people (rule B2); no typed field carries it


def test_a_contended_install_names_the_retry(tmp_path, monkeypatch):
    from lhpc.core import reslock
    svc = _svc(tmp_path)

    # Stubbed: a second process holding the admission lock at this moment cannot be arranged
    # in-process; `_admit` raising ResourceBusy is exactly what that contention looks like.
    def contended(self, stack, op, target=""):
        raise reslock.ResourceBusy("controller-task-admission", {"operation": "build"})
    monkeypatch.setattr(ControllerService, "_admit", contended)
    r = svc.install("meshcom", apply=True, source="dev")
    assert not r.ok and r.data["contended"]
    assert r.next_commands == ["lhpc install meshcom --source dev --yes"]


def test_service_zero_change_install_calls_on_admit_once(tmp_path, monkeypatch):
    # Contract the adapter relies on: a zero-change apply still enters the guard and fires on_admit ONCE.
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "_plan_source_groups", lambda self, items, source: ([], []))
    calls = []
    r = svc.install("daemon", apply=True, source="pinned", on_admit=lambda: (calls.append(1), True)[1])
    assert calls == [1] and r.ok


def test_web_install_noop_admits_not_blocked(tmp_path, monkeypatch):
    # A no-op web install (0 changes) must still admit (mark_running) and finish done — never a false "blocked".
    from lhpc.adapters.cli import main as cli_main
    from lhpc.core.service_base import ActionResult
    svc = _svc(tmp_path)
    aid, web = "c" * 32, "install-daemon.log"
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(svc._paths, web, os.getpid(), "daemon", "install", ident=ident, attempt_id=aid)
    assert jobresult.reserve(svc._paths, web, aid, "install", "daemon", "daemon", [])
    admit = []

    def fake_install(self, stack_id=None, apply=False, source="pinned", auto_install_ctx=None, on_admit=None,
                     **_k):
        if apply and on_admit:
            admit.append(on_admit())                       # a NO-OP install that STILL admits
        return ActionResult(True, "Nothing to do.", data={"changes": 0})
    monkeypatch.setattr(ControllerService, "install", fake_install)
    monkeypatch.setattr(cli_main, "_print_install_dep_gate", lambda svc, stack, check=False, source="": False)
    monkeypatch.setattr(cli_main, "ControllerService", lambda: svc)
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.5")
    rc = cli_main.main(["install", "daemon", "--yes", "--source", "pinned",
                        "--web-result", web, "--attempt-id", aid])
    assert rc == 0 and admit == [True]
    d = jobresult._read_raw(svc._paths, web)
    assert d["state"] == "done" and d["admitted"] is True


# ---- the detached web Start/Restart (`_stack-start` runner + `spawn_start_job`) ---------

_SLOG = "web-start-kiss.log"


def _runner_env(monkeypatch, tmp_path):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    monkeypatch.setenv("LHPC_WEB_ADMIT_TIMEOUT_S", "0.5")


def _tracked_start_attempt(svc, log=_SLOG, op="start", target="kiss", attempt=_A):
    """What `spawn_start_job` leaves behind for its child: the reserved attempt + the job marker
    naming THIS process."""
    assert jobresult.reserve(svc._paths, log, attempt, op, target, "kiss", [])
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(svc._paths, log, os.getpid(), target, op, ident=ident, attempt_id=attempt)


def _stub_start(monkeypatch, calls, ok=True, results=(), summary="started (stub)"):
    from lhpc.core.services import ActionResult

    def start(self, target, apply=False, stop_owners=False, band="", auto_install_ctx=None, *,
              _before_start_locked=None, **k):
        calls.append(("start", target, band, stop_owners))
        if _before_start_locked is not None:
            r = _before_start_locked()
            if r is not None:
                return r
        return ActionResult(ok, summary, results=tuple(results))
    monkeypatch.setattr(ControllerService, "start", start)


def test_stack_start_runner_refuses_an_untracked_attempt(tmp_path, monkeypatch):
    from lhpc.adapters.cli.main import main
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    calls = []
    _stub_start(monkeypatch, calls)
    assert jobresult.reserve(svc._paths, _SLOG, _A, "start", "kiss", "kiss", [])   # no job marker
    assert main(["_stack-start", "kiss", "--web-result", _SLOG, "--attempt-id", _A]) == 3
    assert calls == []                                                 # nothing ran
    assert jobresult.read_one(svc._paths, _SLOG)["state"] == "starting"  # never admitted
    # a result name not bound to this target is refused before the gate
    assert main(["_stack-start", "kiss", "--web-result", "web-start-chat.log",
                 "--attempt-id", _A]) == 3
    assert main(["_stack-start", "kiss", "--web-result", "start-kiss.log",
                 "--attempt-id", _A]) == 3                             # the process-log namespace


def test_web_install_child_refuses_an_untracked_attempt(tmp_path, monkeypatch):
    """Install's web child passes the same gate as `_stack-start`'s (one helper): an attempt its parent
    never tracked (no job marker) is refused, nothing installed, the attempt never admitted."""
    from lhpc.adapters.cli.main import main
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(ControllerService, "install",
                        lambda self, stack_id=None, apply=False, source="pinned", on_admit=None, **kw:
                        calls.append(stack_id))
    assert jobresult.reserve(svc._paths, "install-daemon.log", _A, "install", "daemon", "daemon", [])
    assert main(["install", "daemon", "--yes", "--source", "binary", "--web-result", "install-daemon.log",
                 "--attempt-id", _A]) == 3
    assert calls == []
    assert jobresult.read_one(svc._paths, "install-daemon.log")["state"] == "starting"


@pytest.mark.needs_session                 # the job marker carries this process's identity
def test_web_build_child_refuses_an_attempt_without_a_result(tmp_path, monkeypatch):
    """The build child's startup-flag gate: a tracked job whose attempt was never reserved cannot clear
    its startup flag, so nothing is built."""
    from lhpc.adapters.cli.main import main
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(ControllerService, "build", lambda self, target, apply=False, **kw: calls.append(target))
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(svc._paths, "build-meshtastic-web.log", os.getpid(), "meshtastic-web", "build",
                                 ident=ident, attempt_id=_A)
    assert main(["build", "meshtastic-web", "--yes", "--web-result", "build-meshtastic-web.log",
                 "--attempt-id", _A]) == 3
    assert calls == []


def test_stack_start_runner_admits_under_the_hook_and_records_done(tmp_path, monkeypatch):
    from lhpc.adapters.cli.main import main
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    _tracked_start_attempt(svc)
    calls = []
    _stub_start(monkeypatch, calls, summary="Run applied for 'kiss'.")
    monkeypatch.setattr(ControllerService, "start_notes", lambda self, r: ["boots in ~1 min"])
    assert main(["_stack-start", "kiss", "--web-result", _SLOG, "--attempt-id", _A,
                 "--stop-owners"]) == 0
    assert calls == [("start", "kiss", "", True)]                     # K8: no band; the instance is the radio's
    rec = jobresult.read_one(svc._paths, _SLOG)
    assert rec["state"] == "done" and rec["admitted"] is True and rec["op"] == "start"
    assert rec["detail"] == "Run applied for 'kiss'. boots in ~1 min"   # summary + start notes
    item = next(t for t in svc.running_tasks() if t["kind"] == "job")
    assert item["op"] == "start" and item["stack"] == "kiss" and item["state"] == "done"
    assert item["hint"] == rec["detail"] and item["href"] == f"/logs/kiss?job={_SLOG}"


def test_stack_start_runner_manual_required_only_is_done(tmp_path, monkeypatch):
    from lhpc.adapters.cli.main import main
    from lhpc.core.outcomes import CompResult, Outcome
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    _tracked_start_attempt(svc)
    res = (CompResult("loraham-kiss-tnc", "start", Outcome.MANUAL_REQUIRED, "kiss", "run it yourself"),)
    _stub_start(monkeypatch, [], ok=False, results=res, summary="manual start required")
    assert main(["_stack-start", "kiss", "--web-result", _SLOG, "--attempt-id", _A]) == 0
    assert jobresult.read_one(svc._paths, _SLOG)["state"] == "done"


def test_stack_start_runner_typed_refusal_is_failed_and_never_admitted(tmp_path, monkeypatch):
    from lhpc.adapters.cli.main import main
    from lhpc.core.services import ActionResult
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    _tracked_start_attempt(svc)
    monkeypatch.setattr(ControllerService, "start",
                        lambda self, target, apply=False, **k: ActionResult(
                            False, "Cannot start 'kiss': radio hardware not set"))   # before the hook
    assert main(["_stack-start", "kiss", "--web-result", _SLOG, "--attempt-id", _A]) == 1
    rec = jobresult.read_one(svc._paths, _SLOG)
    assert rec["state"] == "failed" and rec["admitted"] is False
    assert "radio hardware not set" in rec["detail"]


def test_stack_start_runner_superseded_attempt_cancels_with_no_side_effect(tmp_path, monkeypatch):
    # The parent replaced the attempt (a newer Start) between the gate and the hook: mark_running
    # fails for OUR attempt -> the hook cancels the start; the newer attempt's marker is untouched.
    from lhpc.adapters.cli.main import main
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    _tracked_start_attempt(svc)
    launched = []
    from lhpc.core.services import ActionResult

    def start(self, target, apply=False, *, _before_start_locked=None, **k):
        # the newer attempt lands right before the hook fires
        assert jobresult.terminalize(svc._paths, _SLOG, _A, "failed", detail="old")
        assert jobresult.reserve(svc._paths, _SLOG, _B, "start", "kiss", "kiss", [])
        r = _before_start_locked()
        if r is not None:
            return r
        launched.append(target)
        return ActionResult(True, "started")
    monkeypatch.setattr(ControllerService, "start", start)
    assert main(["_stack-start", "kiss", "--web-result", _SLOG, "--attempt-id", _A]) == 1
    assert launched == []
    rec = jobresult.read_one(svc._paths, _SLOG)
    assert rec["attempt_id"] == _B and rec["state"] == "starting"      # the newer attempt survives


def test_stack_start_runner_restart_path_uses_the_restart_hook(tmp_path, monkeypatch):
    from lhpc.adapters.cli.main import main
    from lhpc.core.services import ActionResult
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    log = "web-restart-kiss.log"
    _tracked_start_attempt(svc, log=log, op="restart")
    seen = {}

    def restart(self, target, apply=False, stop_owners=False, band="", cascade=False, *,
                _before_restart_locked=None, **k):
        seen["hook"] = _before_restart_locked is not None
        seen["cascade"] = cascade
        r = _before_restart_locked()
        assert r is None
        return ActionResult(True, "Restarted 'kiss'.")
    monkeypatch.setattr(ControllerService, "restart", restart)
    monkeypatch.setattr(ControllerService, "start",
                        lambda self, *a, **k: (_ for _ in ()).throw(AssertionError("start called")))
    assert main(["_stack-start", "kiss", "--web-result", log, "--attempt-id", _A,
                 "--restart", "--cascade"]) == 0
    assert seen["hook"] is True and seen["cascade"] is True                # consent transported
    rec = jobresult.read_one(svc._paths, log)
    assert rec["state"] == "done" and rec["admitted"] is True and rec["op"] == "restart"


def _second_service_can_take_admission(svc):
    """True iff the interprocess task-admission flock is FREE (a fresh service on the same root
    acquires it at once)."""
    other = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=svc._paths.runtime_root))
    try:
        with other._admission_guard("probe"):
            return True
    except Exception:
        return False


def test_a_web_start_refused_at_admission_is_typed_and_names_the_remedy(tmp_path):
    from lhpc.core import updater_units
    svc = _svc(tmp_path)
    svc._paths.under(updater_units.UNINSTALL_GUARD).write_text("")
    log, admission, reason = svc.spawn_start_job("start", "meshcom")
    assert (log, admission) == (None, "admission_blocked")
    assert reason.startswith("A controller uninstall is in progress")  # rule-10: a sentence for people (rule B2); the typed admission is asserted beside it
    assert reason.endswith("Next: lhpc self-update --recover-request")


def test_spawn_start_job_captures_then_releases_admission_before_publishing(tmp_path, monkeypatch):
    # The ordering the child depends on: the tracking marker is published only AFTER the parent
    # released task admission, so the child's own admission never sees the parent as a holder.
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    _fake_spawn(monkeypatch, os.getpid())
    seen = {}

    def publish(self, life, ln, pid, cid, op, attempt_id="", ident=None):
        seen["free"] = _second_service_can_take_admission(svc)
        seen["ident"] = ident
        seen["op"], seen["cid"], seen["ln"] = op, cid, ln
        return jobs.TrackOutcome.TRACKED, ""
    monkeypatch.setattr(ControllerService, "_track_or_terminate", publish)
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", lambda self, log, aid: ("admitted", ""))
    log, admission, reason = svc.spawn_start_job("start", "kiss", band="433", stop_owners=True)
    slog = "web-start-kiss-r1.log"                                     # K8: ?band=433 is its instance kiss@r1
    assert (log, admission) == (slog, "admitted"), reason
    assert seen["free"] is True                                        # released BEFORE publish
    assert seen["ident"] and procident.identity_complete(seen["ident"])  # captured before release
    assert (seen["op"], seen["cid"], seen["ln"]) == ("start", "kiss", slog)
    rec = jobresult.read_one(svc._paths, slog)
    assert rec["op"] == "start" and rec["stack"] == "kiss" and rec["state"] == "starting"
    assert _second_service_can_take_admission(svc)                     # nothing left held


def test_spawn_web_job_captures_then_releases_admission_before_publishing(tmp_path, monkeypatch):
    # The SAME ordering for the existing install/build/test jobs (one seam).
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    _fake_spawn(monkeypatch, os.getpid())
    seen = []

    def publish(self, life, ln, pid, cid, op, attempt_id="", ident=None):
        seen.append((op, cid, _second_service_can_take_admission(svc), bool(ident)))
        return jobs.TrackOutcome.TRACKED, ""
    monkeypatch.setattr(ControllerService, "_track_or_terminate", publish)
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", lambda self, log, aid: ("admitted", ""))
    log, admission, _ = svc.spawn_web_job("build", "meshcom")
    assert log and admission == "admitted"
    assert seen and all(free and ident for _op, _cid, free, ident in seen), seen


def test_spawn_web_job_secondary_raise_releases_its_admission(tmp_path, monkeypatch):
    # A secondary component job that raises while spawning must release its own task admission: a
    # leaked hold made this thread's next task "re-entrant", admitted past the uninstall guard.
    from lhpc.core import updater_units
    from lhpc.core.lifecycle import Lifecycle
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    calls = []

    def spawn(self, name, argv, cwd, env=None):
        calls.append(name)
        if len(calls) > 1:
            raise RuntimeError("secondary spawn failed")
        return f"{name}.log", os.getpid()
    monkeypatch.setattr(Lifecycle, "spawn_job", spawn)
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, *a, **k: (jobs.TrackOutcome.TRACKED, ""))
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", lambda self, log, aid: ("admitted", ""))
    with pytest.raises(RuntimeError):
        svc.spawn_web_job("build", "meshcom")
    assert len(calls) == 2
    assert jobresult.read_one(svc._paths, calls[1] + ".log")["state"] == "failed"   # settled
    (tmp_path / updater_units.UNINSTALL_GUARD).write_text('{"pid": 1, "nonce": "x"}')
    assert svc.hmac_apply_start("meshcom", "enable").data.get("admission_blocked")


def _admitted_round(svc, monkeypatch, tmp_path):
    """spawn_web_job with every spawn admitted and tracked; the spawns are recorded, nothing runs."""
    from lhpc.core.lifecycle import Lifecycle
    _runner_env(monkeypatch, tmp_path)
    spawns = []

    def spawn(self, name, argv, cwd, env=None):
        spawns.append((name, list(argv)))
        return f"{name}.log", os.getpid()
    monkeypatch.setattr(Lifecycle, "spawn_job", spawn)
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, *a, **k: (jobs.TrackOutcome.TRACKED, ""))
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", lambda self, log, aid: ("admitted", ""))
    return spawns


def _web_client_argv(svc):
    import sys
    aid = jobresult.read_one(svc._paths, "build-meshtastic-web.log")["attempt_id"]
    return [sys.executable, "-m", "lhpc", "build", "meshtastic-web", "--yes",
            "--web-result", "build-meshtastic-web.log", "--attempt-id", aid]


def test_the_meshtastic_stack_build_runs_the_web_clients_cli_build_last(tmp_path, monkeypatch):
    """RED before: the stack's Build gave the web client a launcher of its steps, like its siblings."""
    import sys
    svc = _svc(tmp_path)
    spawns = _admitted_round(svc, monkeypatch, tmp_path)
    log, admission, _ = svc.spawn_web_job("build", "meshtastic")
    assert log and admission == "admitted"
    assert [n for n, _ in spawns] == ["build-meshtastic", "build-meshtastic-bridge", "build-meshtastic-web"]
    jobs_dir = svc._paths.under("state", "jobs")
    for _n, argv in spawns[:2]:                     # the launchers: a generated .py under state/jobs
        assert argv[0] == sys.executable and len(argv) == 2
        assert argv[1].endswith(".py") and os.path.dirname(argv[1]) == str(jobs_dir)
    assert spawns[2][1] == _web_client_argv(svc)


def test_the_web_clients_job_is_spawned_last_whatever_the_round_order(tmp_path, monkeypatch):
    """Its CLI child holds task admission for its run, and each later spawn here takes it: it goes last."""
    from lhpc.core import web_build
    svc = _svc(tmp_path)
    spawns = _admitted_round(svc, monkeypatch, tmp_path)
    real = web_build.round_for

    def round_for(svc_, requested, stack):
        comps, note, refusal = real(svc_, requested, stack)
        by = {c.id: c for c in comps}
        return [by["meshtastic"], by["meshtastic-web"], by["meshtastic-bridge"]], note, refusal
    monkeypatch.setattr(web_build, "round_for", round_for)
    svc.spawn_web_job("build", "meshtastic")
    assert [n for n, _ in spawns] == ["build-meshtastic", "build-meshtastic-bridge", "build-meshtastic-web"]


def test_spawn_start_job_raise_before_spawn_settles_the_attempt(tmp_path, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    svc = _svc(tmp_path)
    boom = RuntimeError("spawn raised")

    def spawn(self, name, argv, cwd, env=None):
        raise boom
    monkeypatch.setattr(Lifecycle, "spawn_job", spawn)
    with pytest.raises(RuntimeError) as excinfo:
        svc.spawn_start_job("start", "kiss")
    assert excinfo.value is boom
    assert jobresult.read_one(svc._paths, _SLOG)["state"] == "failed"

def test_spawn_start_job_second_start_is_a_typed_already_in_progress(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    assert jobresult.reserve(svc._paths, _SLOG, _A, "start", "kiss", "kiss", [])   # a live attempt
    spawned = []
    _fake_spawn(monkeypatch, os.getpid())
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, *a, **k: spawned.append(1) or (jobs.TrackOutcome.TRACKED, ""))
    log, admission, reason = svc.spawn_start_job("start", "kiss")
    assert log is None and admission == "blocked" and "already in progress" in reason
    assert spawned == []
    assert svc.spawn_start_job("stop", "kiss")[1] == "blocked"        # not a detached op


@_UNVERIFIED_MESSAGES
def test_spawn_start_job_orphan_and_terminated_are_typed(tmp_path, monkeypatch, message):
    svc = _svc(tmp_path)
    _fake_spawn(monkeypatch, os.getpid())
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, *a, **k: (jobs.TrackOutcome.TERMINATION_UNVERIFIED, message))
    log, admission, reason = svc.spawn_start_job("start", "kiss")
    assert log is None and admission == "blocked" and "Recover" in reason
    assert jobresult.read_one(svc._paths, _SLOG)["state"] == "unsafe"
    svc2 = _svc(tmp_path / "b")
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, *a, **k: (jobs.TrackOutcome.TERMINATED,
                                               "spawned but ... was terminated (not left orphaned)."))
    log, admission, reason = svc2.spawn_start_job("restart", "kiss")
    assert log is None and admission == "blocked" and "terminated" in reason
    assert jobresult.read_one(svc2._paths, "web-restart-kiss.log")["state"] == "failed"


def test_spawn_start_job_transports_the_restart_cascade_consent(tmp_path, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    svc = _svc(tmp_path)
    _runner_env(monkeypatch, tmp_path)
    argvs = []
    monkeypatch.setattr(Lifecycle, "spawn_job",
                        lambda self, name, argv, cwd, env=None: argvs.append(argv) or (f"{name}.log", os.getpid()))
    monkeypatch.setattr(ControllerService, "_track_or_terminate",
                        lambda self, *a, **k: (jobs.TrackOutcome.TRACKED, ""))
    monkeypatch.setattr(ControllerService, "_web_admit_handshake", lambda self, log, aid: ("admitted", ""))
    assert svc.spawn_start_job("restart", "kiss", cascade=True)[1] == "admitted"
    assert "--cascade" in argvs[-1] and "--restart" in argvs[-1]
    assert svc.spawn_start_job("start", "kiss", cascade=True)[1] == "admitted"
    assert "--cascade" not in argvs[-1]                       # a start has no cascade
    # Reticulum's Connect: the job's start joins the node (`_stack-start --join`); a plain start and a restart do not
    # (each on its own radio: one open attempt per log)
    assert svc.spawn_start_job("start", "kiss", rid="r1", join=True)[1] == "admitted"
    assert "--join" in argvs[-1]
    assert svc.spawn_start_job("start", "kiss", rid="r2")[1] == "admitted" and "--join" not in argvs[-1]
    assert svc.spawn_start_job("restart", "kiss", rid="r1", join=True)[1] == "admitted" and "--join" not in argvs[-1]


def test_spawn_start_job_refuses_an_unknown_target_before_spawning(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    spawned = []
    _fake_spawn(monkeypatch, os.getpid())
    monkeypatch.setattr(ControllerService, "_track_or_terminate", lambda self, *a, **k: spawned.append(1) or (jobs.TrackOutcome.TRACKED, ""))
    log, admission, reason = svc.spawn_start_job("start", "bogus")
    assert log is None and admission == "blocked" and "unknown stack or component" in reason
    assert spawned == [] and jobresult.read_one(svc._paths, "web-start-bogus.log") is None


@pytest.mark.parametrize("band,why", [
    ("433", "'kiss' runs on r1, r2 (433 MHz): name the radio, kiss@<rid>"),    # two radios: none picked
    ("868", "no radio on 868 MHz runs 'kiss'")])                               # none: refused, never an empty --radio
def test_g1_k8a_1_a_band_start_names_exactly_one_radio(tmp_path, band, why):
    import radios_fixture
    svc = _svc(tmp_path)
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))     # r1 and r2, both on 433
    assert svc.spawn_start_job("start", "kiss", band=band) == (None, "blocked", why)
    assert jobresult.read_one(svc._paths, "web-start-kiss.log") is None        # nothing reserved
