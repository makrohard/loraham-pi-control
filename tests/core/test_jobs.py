"""Job markers and launcher/log housekeeping: what `active_jobs()` will trust as a live job,
and what `prune_logs()` is allowed to delete.

The marker scan reads attacker-shaped filesystem state (a FIFO, a directory, a symlink, an
oversized file), so every case here is about staying non-blocking, bounded and fail-closed.
"""
from __future__ import annotations

import os

import pytest

from lhpc.core import jobs
from lhpc.core.jobs import JobState
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    return ControllerService(system=FakeSystem(cmdlines_data={}).system,
                             paths=Paths(runtime_root=tmp_path))


def test_job_execution_runs_the_command_itself_and_never_a_stdbuf_wrapper(tmp_path):
    """LIVE FINDING: stdbuf's LD_PRELOAD propagated into the programs UNDER TEST — `run_job` also
    runs HOST TESTS, and the daemon suite's single-read pipe capture then raced line-buffered
    output and failed under load. So the child must be the command itself, and unbuffering must
    come from PYTHONUNBUFFERED, which only python honours and which does not propagate a preload.

    Asserted from what the runner is actually HANDED, not from the module's source text: a
    comment naming stdbuf is harmless, and a wrapper built at runtime would still be caught.
    """
    seen = {}

    class _Runner:
        def run_streaming(self, argv, timeout, log_fh, cwd=None, env=None, **kw):
            seen["argv"], seen["env"] = list(argv), dict(env or {})
            log_fh.write("out\n")
            return CommandResult(0, "", "")

        def run(self, argv, timeout=None, **kw):            # pragma: no cover - not taken here
            raise AssertionError("run_job must use the streaming path when it is available")

    logs = tmp_path / "logs"; logs.mkdir()
    res = jobs.run_job(_Runner(), name="t", argv=["true", "--flag"], cwd=None,
                       logs_dir=logs, paths=Paths(runtime_root=tmp_path))
    assert res.state is JobState.SUCCEEDED, res
    assert seen["argv"] == ["true", "--flag"], "the child must be the command, unwrapped"
    assert not any("stdbuf" in a for a in seen["argv"])
    assert seen["env"].get("PYTHONUNBUFFERED") == "1"
    assert "LD_PRELOAD" not in seen["env"]


def test_write_job_marker_records_only_a_complete_identity_and_blanks_a_bad_attempt(tmp_path):
    import os
    from lhpc.core import jobs, procident
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path); (tmp_path / "state" / "jobs").mkdir(parents=True)
    ident = procident.proc_identity(os.getpid())
    assert jobs.write_job_marker(paths, "build-x", os.getpid(), "daemon", "build", ident=ident,
                                 attempt_id="not-hex!") is True
    body = (tmp_path / "state" / "jobs" / "build-x.job").read_text()
    assert 'attempt_id = ""' in body and f"pid = {os.getpid()}" in body and 'log = "build-x"' in body
    assert jobs.write_job_marker(paths, "build-y", os.getpid(), "daemon", "build",
                                 ident={**ident, "starttime": -1}) is False        # incomplete identity
    assert not (tmp_path / "state" / "jobs" / "build-y.job").exists()


def test_prune_ephemeral_launchers_fails_closed_on_a_symlinked_subdir(tmp_path):
    import os
    from lhpc.core import jobs
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path); (tmp_path / "state").mkdir()
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "s.py").write_text("SENTINEL")
    os.symlink(outside, tmp_path / "state" / "jobs")
    assert jobs.prune_ephemeral_launchers(paths, 0) == 0
    assert (outside / "s.py").read_text() == "SENTINEL"


def test_ephemeral_launcher_scripts_are_pruned_to_the_retention_budget(tmp_path):
    # Transient launcher scripts under state/jobs and state/post must be pruned
    # (they were created every build/start and never removed).
    svc = _svc(tmp_path)
    for sub in ("jobs", "post"):
        d = tmp_path / "state" / sub; d.mkdir(parents=True)
        for i in range(svc.LOG_RETENTION + 5):
            f = d / f"u{i}.py"; f.write_text("x")
            os.utime(f, (1000 + i, 1000 + i))
    (tmp_path / "logs").mkdir(exist_ok=True)
    svc.prune_logs()
    for sub in ("jobs", "post"):
        remaining = sorted(p.name for p in (tmp_path / "state" / sub).glob("*.py"))
        assert remaining == sorted(f"u{i}.py" for i in range(5, svc.LOG_RETENTION + 5))   # the newest kept


# --- active_jobs() marker scan must be non-blocking, bounded, fail-closed ------------------

def _valid_job_marker(pid, log="build-x.log", target="x", op="build"):
    # Well-formed marker TOML. For a LIVE pid use its real identity; for a DEAD pid
    # fabricate well-formed placeholder fields so the marker PARSES and reaches the
    # identity check (which fails for a dead pid -> the stale-cleanup branch).
    from lhpc.core import procident
    ident = procident.proc_identity(pid) or {
        "starttime": 1, "pgid": pid, "sid": pid,
        "exec": "dead", "argv_fp": "0" * 16, "argv_len": 1}
    lines = [f"pid = {pid}", f'log = "{log}"', f'target = "{target}"', f'op = "{op}"']
    for k in ("starttime", "pgid", "sid", "exec", "argv_fp", "argv_len"):
        v = ident.get(k)
        lines.append(f"{k} = {v!r}" if isinstance(v, str) else f"{k} = {v}")
    return "\n".join(lines) + "\n"


def test_active_jobs_fifo_does_not_block(tmp_path):
    # a FIFO named *.job must not block active_jobs()/prune_logs(); a build path
    # returns its normal typed result.
    import signal
    from lhpc.core.services import ActionResult
    svc = _svc(tmp_path)
    (tmp_path / "logs").mkdir()
    jobs = tmp_path / "state" / "jobs"; jobs.mkdir(parents=True)
    try:
        os.mkfifo(jobs / "blocked.job")
    except (OSError, AttributeError):
        return                                                  # platform without mkfifo
    def _timeout(*_a):
        raise AssertionError("active_jobs blocked on a FIFO marker")
    old = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(10)
    try:
        assert svc.active_jobs() == []                          # FIFO not treated as active
        assert isinstance(svc.prune_logs(), int)                # prune not blocked
        (tmp_path / "src" / "loraham-voice").mkdir(parents=True)
        assert isinstance(svc.build("voice", apply=True), ActionResult)   # typed, no hang
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert (jobs / "blocked.job").exists()                      # FIFO retained, untouched


def test_active_jobs_ignores_nonregular_and_oversized(tmp_path):
    # directory, symlink, and oversized regular .job markers are ignored safely and
    # never treated as active.
    svc = _svc(tmp_path)
    jobs = tmp_path / "state" / "jobs"; jobs.mkdir(parents=True)
    (jobs / "dir.job").mkdir()                                  # directory
    os.symlink(tmp_path / "nowhere", jobs / "link.job")        # symlink (dangling)
    big = jobs / "big.job"
    big.write_text(f"pid = {os.getpid()}\n" + "# pad\n" * 40000)  # >64 KiB, valid prefix
    assert big.stat().st_size > svc._JOB_MARKER_MAX
    assert svc.active_jobs() == []                              # none trusted as active
    assert (jobs / "dir.job").is_dir() and big.exists()        # retained, not deleted


def test_active_jobs_stale_cleanup_swapped_to_dir_safe(tmp_path, monkeypatch):
    # a stale marker that races into a directory/symlink right before cleanup must
    # not raise, must not be deleted, and must not break active_jobs()/prune_logs().
    from lhpc.core import runtime_fs
    svc = _svc(tmp_path)
    (tmp_path / "logs").mkdir()
    jobs = tmp_path / "state" / "jobs"; jobs.mkdir(parents=True)
    # a stale marker: valid TOML, a DEAD/foreign identity so it reaches the cleanup branch
    assert not os.path.exists("/proc/4194302")                 # a possible pid, not running
    (jobs / "stale.job").write_text(_valid_job_marker(4_194_302, log="build-y.log"))
    def _raise_isdir(paths, p):
        raise IsADirectoryError(21, "Is a directory")          # simulate swapped-to-dir race
    monkeypatch.setattr(runtime_fs, "unlink", _raise_isdir)
    assert svc.active_jobs() == []                             # stale not active, no raise
    assert (jobs / "stale.job").exists()                       # retained (delete refused)
    assert isinstance(svc.prune_logs(), int)                   # prune not broken


def test_active_jobs_unchanged_stale_marker_removed(tmp_path):
    # an unchanged stale regular marker (dead identity) is safely removed.
    svc = _svc(tmp_path)
    jobs = tmp_path / "state" / "jobs"; jobs.mkdir(parents=True)
    assert not os.path.exists("/proc/4194303")                 # a possible pid, not running (L24 F3:
    (jobs / "stale.job").write_text(_valid_job_marker(4_194_303))   # one above PID_MAX_LIMIT is malformed)
    assert svc.active_jobs() == []                             # dead identity -> not active
    assert not (jobs / "stale.job").exists()                   # and cleaned up


@pytest.mark.needs_session
def test_active_jobs_live_marker_protects_its_log(tmp_path, fake_clock):
    # a valid live identity-backed marker still protects its log from retention.
    svc = _svc(tmp_path)
    logs = tmp_path / "logs"; logs.mkdir()
    jobs = tmp_path / "state" / "jobs"; jobs.mkdir(parents=True)
    live_log = "build-loraham-daemon.log"
    (jobs / "live.job").write_text(_valid_job_marker(os.getpid(), log=live_log))
    (logs / live_log).write_text("live build\n")
    now = fake_clock.time()                                    # mtimes only order the logs
    for i in range(svc.LOG_RETENTION + 10):                    # exceed retention budget
        f = logs / f"old-{i}.log"; f.write_text("x" * 20)
        os.utime(f, (now - 1000 - i, now - 1000 - i))
    os.utime(logs / live_log, (now - 5000, now - 5000))        # old enough to be a candidate
    aj = svc.active_jobs()
    assert any(j.get("log") == live_log for j in aj)           # recognized as live
    svc.prune_logs()
    assert (logs / live_log).exists()                          # protected from retention


def _result_files(tmp_path, names):
    import os
    d = tmp_path / "state" / "post"
    d.mkdir(parents=True, exist_ok=True)
    for i, n in enumerate(names):                       # oldest first
        (d / n).write_text("{}")
        os.utime(d / n, (1_000_000 + i, 1_000_000 + i))
    return d


def test_post_result_sidecars_are_pruned_but_live_ones_kept(tmp_path):
    """state/post/*.result.json grew without bound: only the .py launchers were pruned (finding:
    92 helpers + result sidecars, 1.3 MB on zero2w-ref). A finished launch's sidecar is never read
    again; a LIVE launch's is, so it survives even when it is among the oldest."""
    paths = Paths(runtime_root=tmp_path)
    d = _result_files(tmp_path, ["required-live.result.json", "old1.result.json",
                                 "old2.result.json", "new1.result.json", "new2.result.json"])
    (d / "x.py").write_text("")                          # not a result: left to the launcher rule
    removed = jobs.prune_post_results(paths, 2, frozenset({"required-live.result.json"}))
    left = sorted(p.name for p in d.iterdir())
    assert removed == 2, left
    assert left == ["new1.result.json", "new2.result.json", "required-live.result.json", "x.py"]


def test_prune_logs_keeps_the_sidecars_live_launches_read(tmp_path, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    live_main = Lifecycle.required_result_leaf({"main_launch_id": "L1"})
    d = _result_files(tmp_path, [live_main, "p1.result.json"]
                      + [f"dead{i}.result.json" for i in range(svc.LOG_RETENTION + 3)])
    recs = [{"component": "graywolf", "role": "", "launch_id": "L1"},
            {"component": "graywolf", "role": "post", "result_path": str(d / "p1.result.json")}]
    monkeypatch.setattr(Lifecycle, "owned_inventory", lambda self: (recs, [], "ok"))
    svc.prune_logs()
    left = {p.name for p in d.iterdir()}
    assert live_main in left and "p1.result.json" in left          # oldest, but live
    assert len(left) == svc.LOG_RETENTION + 2                       # the newest N + the two live


def test_prune_logs_keeps_every_sidecar_when_the_inventory_is_uncertain(tmp_path, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    d = _result_files(tmp_path, [f"r{i}.result.json" for i in range(svc.LOG_RETENTION + 5)])
    monkeypatch.setattr(Lifecycle, "owned_inventory",
                        lambda self: ([], [{"leaf": "bad.json", "reason": "malformed"}], "ok"))
    svc.prune_logs()
    assert len(list(d.iterdir())) == svc.LOG_RETENTION + 5          # a skipped record may be live


@pytest.mark.parametrize("reason, text", [
    ("stalled", "[TIMED OUT — stalled: no CPU, output or I/O for 1 min — job was KILLED"),
    ("budget", "[TIMED OUT — runaway guard of 2 s reached — job was KILLED"),
])
def test_stop_reason_markers(tmp_path, reason, text):
    # F42: a build step's log names which limit ended it, with the EFFECTIVE values (here a 60 s
    # stall window and a 2 s ceiling, not the defaults).
    class _Runner:
        def run_streaming(self, argv, timeout, log_fh, cwd=None, env=None, **kw):
            assert kw["stall_s"] == 60.0
            return CommandResult(124, "", "", timed_out=True, stop_reason=reason)

    res = jobs.run_job(_Runner(), name="build-x", argv=["x"], cwd=None, logs_dir=tmp_path / "logs",
                       paths=Paths(runtime_root=tmp_path), timeout=2.0, stall_s=60.0)
    assert res.state is JobState.TIMEOUT
    assert any(text in line for line in res.tail), res.tail
    assert text in (tmp_path / "logs" / "build-x.log").read_text()
