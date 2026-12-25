"""§5/§10 — the detached build/test launcher's security behavior lives in the SHARED
`build_launcher_runtime` module (unit-tested here); the generated launcher is a thin wrapper.
Lock/journal access is descriptor-safe (Paths rebuild + full parent no-follow walk): a
symlinked/replaced parent ANYWHERE in the lock/journal path fails closed before source access."""

import fcntl
import os
import select
import subprocess
import sys
import time

import pytest

from lhpc.core import build_launcher_runtime as blr
from lhpc.core import commands, reslock
from lhpc.core.paths import Paths
from repo_paths import REPO


def _spec(tmp_path, *, steps=(), lock_names=(), index="", step_timeout=None):
    spec = {"steps": list(steps), "cwd": str(tmp_path), "runtime_root": str(tmp_path / "rt"),
            "lock_names": list(lock_names), "index_lock_name": index}
    if step_timeout is not None:
        spec["step_timeout"] = step_timeout
    return spec


def _locks_dir(tmp_path):
    d = Paths(runtime_root=tmp_path / "rt").under("state", "locks")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _txn_dir(tmp_path):
    d = Paths(runtime_root=tmp_path / "rt").under("state", "source-txn")
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_generated_launcher_is_thin():
    script = commands.render_build_launcher([{"argv": ["true"]}], "/rt", "/src")
    assert "build_launcher_runtime.run(" in script          # delegates to the shared module
    for banned in ("flock", "killpg", "pkg-config", "O_NOFOLLOW", "terminate_session",
                   "LOCK_EX", "Popen", "start_new_session"):
        assert banned not in script


def test_run_blocks_on_symlinked_lock_leaf(tmp_path):
    d = _locks_dir(tmp_path)
    outside = tmp_path / "target"; outside.write_text("x")
    os.symlink(outside, d / "src.lock")                     # symlinked lock LEAF
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, lock_names=["src.lock"]))
    assert e.value.code == 3


def test_run_blocks_on_symlinked_lock_parent(tmp_path):
    # §5: a symlinked PARENT (state/locks -> outside) fails closed, not just a symlinked leaf.
    rt = Paths(runtime_root=tmp_path / "rt")
    rt.under("state").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "evil"; outside.mkdir(); (outside / "src.lock").write_text("x")
    os.symlink(outside, rt.under("state", "locks"))         # symlinked lock PARENT
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, lock_names=["src.lock"]))
    assert e.value.code == 3


def test_run_blocks_on_symlinked_index_parent(tmp_path):
    rt = Paths(runtime_root=tmp_path / "rt")
    rt.under("state").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "evil"; outside.mkdir()
    os.symlink(outside, rt.under("state", "locks"))         # symlinked index-lock PARENT
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, index="index.lock"))
    assert e.value.code == 3


def test_run_blocks_on_symlinked_journal_parent(tmp_path):
    # index lock is real; the source-txn PARENT is a symlink -> journal scan fails closed.
    _locks_dir(tmp_path)
    rt = Paths(runtime_root=tmp_path / "rt")
    outside = tmp_path / "elsewhere"; outside.mkdir()
    os.symlink(outside, rt.under("state", "source-txn"))    # symlinked journal-dir PARENT
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, index="index.lock"))
    assert e.value.code == 3


def test_run_blocks_on_unresolved_journal(tmp_path):
    _locks_dir(tmp_path)
    (_txn_dir(tmp_path) / "pending.json").write_text("{}")
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, index="index.lock"))
    assert e.value.code == 3


def test_run_malformed_timeout_fails_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_BUILD_STEP_TIMEOUT_S", "not-a-number")
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path))
    assert e.value.code == 3                                # never unlimited


def _record_step_timeouts(monkeypatch):
    seen = []
    real = blr._run_step
    def _rec(argv, cwd, env, timeout, *a):
        seen.append(timeout)
        return real(argv, cwd, env, timeout, *a)
    monkeypatch.setattr(blr, "_run_step", _rec)
    return seen


@pytest.mark.wallclock("a real 5 s step is ended at its real 0.3 s spec timeout; the 4 s bound tells the timeout "
                       "from the step's own end")
def test_run_uses_the_spec_step_timeout(tmp_path, monkeypatch):
    # The web Build/Test launcher gets the component's manifest timeout through the spec, not a flat 1800.
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    seen = _record_step_timeouts(monkeypatch)
    t0 = time.monotonic()
    with pytest.raises(SystemExit):
        blr.run(_spec(tmp_path, steps=[{"argv": ["sleep", "5"]}], step_timeout=0.3))
    assert time.monotonic() - t0 < 4
    assert seen == [0.3]


def test_env_step_timeout_overrides_the_spec(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_BUILD_STEP_TIMEOUT_S", "0.2")
    seen = _record_step_timeouts(monkeypatch)
    blr.run(_spec(tmp_path, steps=[{"argv": ["true"]}], step_timeout=999))
    assert seen == [0.2]


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf"), float("-inf")])
def test_run_nonpositive_spec_timeout_fails_safe(tmp_path, monkeypatch, bad):
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    marker = tmp_path / "ran"
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, steps=[{"argv": ["touch", str(marker)]}], step_timeout=bad))
    assert e.value.code == 3 and not marker.exists()        # never unlimited, no step ran


@pytest.mark.parametrize("bad", ["inf", "-inf"])
def test_env_step_timeout_rejects_inf(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("LHPC_BUILD_STEP_TIMEOUT_S", bad)
    marker = tmp_path / "ran"
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, steps=[{"argv": ["touch", str(marker)]}]))
    assert e.value.code == 3 and not marker.exists()        # infinite is unlimited: refused


def test_env_step_timeout_rejects_nan(tmp_path, monkeypatch):
    monkeypatch.setenv("LHPC_BUILD_STEP_TIMEOUT_S", "nan")
    marker = tmp_path / "ran"
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, steps=[{"argv": ["touch", str(marker)]}]))
    assert e.value.code == 3 and not marker.exists()


def _launch_no_env_timeout(launcher):
    # The launcher imports lhpc: PYTHONPATH makes that the tree under test, not whatever copy the
    # interpreter's site-packages would resolve (a stale editable install of another checkout).
    env = {k: v for k, v in os.environ.items() if k != "LHPC_BUILD_STEP_TIMEOUT_S"}
    env["PYTHONPATH"] = str(REPO)
    return subprocess.run([sys.executable, str(launcher)], capture_output=True, text=True, env=env)


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_rendered_launcher_nonfinite_spec_timeout_fails_safe(tmp_path, bad):
    # Through the REAL renderer: TOML allows inf/nan, and a repr()-embedded non-finite float
    # would be a bare `inf`/`nan` name -> NameError before the runtime's fail-safe check.
    marker = tmp_path / "ran"
    launcher = tmp_path / "l.py"
    launcher.write_text(commands.render_build_launcher(
        [{"argv": ["touch", str(marker)]}], str(tmp_path), str(tmp_path), [], step_timeout=bad))
    r = _launch_no_env_timeout(launcher)
    assert r.returncode == 3 and "invalid step timeout" in r.stderr, r.stderr
    assert not marker.exists()                              # no step ran


@pytest.mark.parametrize("value", [1800, 1234.5])
def test_rendered_launcher_finite_spec_timeout_reaches_runtime(tmp_path, monkeypatch, value):
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    seen = _record_step_timeouts(monkeypatch)
    script = commands.render_build_launcher([{"argv": ["true"]}], str(tmp_path), str(tmp_path),
                                            [], step_timeout=value)
    exec(compile(script, "launcher", "exec"), {})
    assert seen == [float(value)] and isinstance(seen[0], float)


def test_run_executes_step_and_releases_locks(tmp_path):
    _locks_dir(tmp_path)
    marker = tmp_path / "ran"
    blr.run(_spec(tmp_path, steps=[{"argv": ["touch", str(marker)], "env": {}}],
                  lock_names=["src.lock"]))
    assert marker.exists()
    # lock released -> a fresh flock succeeds (no lingering hold)
    lf = _locks_dir(tmp_path) / "src.lock"
    import fcntl
    with open(lf, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)      # would raise if still held


def test_run_step_failure_propagates_exit_code(tmp_path):
    _locks_dir(tmp_path)
    with pytest.raises(SystemExit) as e:
        blr.run(_spec(tmp_path, steps=[{"argv": ["false"], "env": {}}], lock_names=["src.lock"]))
    assert e.value.code == 1


# --- build children are biased toward the OOM killer (protect the lhpc-web controller) ------

def test_oom_score_adj_default_and_override_and_clamp(monkeypatch):
    monkeypatch.delenv("LHPC_BUILD_OOM_SCORE_ADJ", raising=False)
    assert blr._build_child_oom_score_adj() == 500                      # positive default
    monkeypatch.setenv("LHPC_BUILD_OOM_SCORE_ADJ", "250")
    assert blr._build_child_oom_score_adj() == 250
    monkeypatch.setenv("LHPC_BUILD_OOM_SCORE_ADJ", "5000")
    assert blr._build_child_oom_score_adj() == 1000                     # clamped to kernel max
    monkeypatch.setenv("LHPC_BUILD_OOM_SCORE_ADJ", "nonsense")
    assert blr._build_child_oom_score_adj() is None                     # bad value -> leave unchanged


def test_run_step_spawns_child_with_oom_preexec(monkeypatch, tmp_path):
    # The build child is spawned with a preexec_fn that raises its oom_score_adj — proving the wiring
    # without depending on kernel permissions.
    captured = {}
    real_popen = blr.subprocess.Popen

    class _Fake:
        def __init__(self, *a, **k):
            captured.update(k)
            self._p = real_popen(["true"])
            self.pid = self._p.pid
        def wait(self, timeout=None):
            return self._p.wait(timeout=timeout)
    monkeypatch.setattr(blr.subprocess, "Popen", _Fake)
    monkeypatch.setattr(blr.proctree, "capture_session_token", lambda pid: None)
    blr._run_step(["true"], str(tmp_path), {}, 30.0)
    assert captured.get("preexec_fn") is blr._bias_child_oom
    assert captured.get("start_new_session") is True


def _oom_writable() -> bool:
    import subprocess
    return subprocess.run(["sh", "-c", "echo 500 > /proc/self/oom_score_adj"],
                          capture_output=True).returncode == 0


@pytest.mark.skipif(not _oom_writable(), reason="oom_score_adj not writable in this environment")
def test_oom_preexec_actually_raises_child_score(tmp_path):
    # A REAL child spawned via _run_step ends up with the raised oom_score_adj (proves the preexec runs
    # in the child before exec). The child records its own score to a file.
    out = tmp_path / "score"
    blr._run_step(["sh", "-c", f"cat /proc/self/oom_score_adj > {out}"], str(tmp_path), {}, 30.0)
    assert out.read_text().strip() == "500"

def test_render_carries_substituted_announce_and_run_prints_it_before_argv(tmp_path, capfd):
    # Parity for the detached web build: the render-time-substituted `announce` is
    # printed BEFORE the `+ argv` echo, so the step log leads with what is happening.
    script = commands.render_build_launcher(
        [{"argv": ["true"], "announce": "[resolve] watch {runtime}/core grow"}], "/rt", "/src")
    assert "'announce': '[resolve] watch /rt/core grow'" in script
    _locks_dir(tmp_path)
    blr.run(_spec(tmp_path, steps=[{"argv": ["true"], "env": {},
                                    "announce": "[resolve] quiet step"}]))
    out = capfd.readouterr().out
    assert out.index("[resolve] quiet step") < out.index("+ true")


def test_run_step_without_announce_unchanged(tmp_path, capfd):
    _locks_dir(tmp_path)
    blr.run(_spec(tmp_path, steps=[{"argv": ["true"], "env": {}}]))
    assert "[resolve]" not in capfd.readouterr().out


# ---- build-completion marker (receipt) -------------------------------------

def _marker_spec(tmp_path, *, steps, marker_text="lhpc build complete\nconsumed x abc\n"):
    rt = tmp_path / "rt"
    marker = rt / "src" / "x" / ".venv" / ".lhpc-build-complete"
    marker.parent.mkdir(parents=True, exist_ok=True)
    spec = _spec(tmp_path, steps=steps)
    spec["marker_path"] = str(marker)
    spec["marker_text"] = marker_text
    return spec, marker


def test_detached_build_replaces_a_stale_receipt(tmp_path):
    """The web Build bypassed lifecycle.build(), so the steps succeeded, the job read
    done — and the stale marker survived: the component still read NOT built and the
    advertised web workflow could never complete a rebuild after source drift."""
    receipt = "lhpc build complete\nconsumed rns aaa\nconsumed rns-lora-interface bbb\n"
    spec, marker = _marker_spec(tmp_path, steps=[{"argv": ["true"]}], marker_text=receipt)
    marker.write_text("lhpc build complete\nconsumed rns OLD\n")   # stale receipt
    blr.run(spec)
    assert marker.read_text() == receipt, "the marker must be the EXACT current receipt"


def test_a_detached_build_records_its_inputs_before_the_marker(tmp_path):
    """0.7.0: the web Build goes through this launcher, not lifecycle.build(); without the
    build-input sidecar every web-driven build of a component that consumes a packaged asset
    (meshcore-node, meshchat, ...) would read NOT built forever."""
    receipt = "lhpc build complete\nconsumed openhop-core aaa\n"
    spec, marker = _marker_spec(tmp_path, steps=[{"argv": ["true"]}], marker_text=receipt)
    side = marker.parent / "bin" / ".lhpc-build-inputs"
    side.parent.mkdir(parents=True, exist_ok=True)
    spec["inputs_path"] = str(side)
    spec["inputs_text"] = "asset meshcore_host " + "0" * 64 + "\n"
    blr.run(spec)
    assert marker.read_text() == receipt
    assert side.read_text() == spec["inputs_text"]


def test_a_detached_build_syncs_what_its_steps_wrote_before_it_says_built(tmp_path, monkeypatch):
    """A power cut after a build must not leave an empty program under a marker that says built: the sync comes
    after the last step and before the sidecar and the marker."""
    program = tmp_path / "program"
    spec, marker = _marker_spec(tmp_path, steps=[{"argv": ["touch", str(program)]}])
    side = marker.parent / "bin" / ".lhpc-build-inputs"
    side.parent.mkdir(parents=True, exist_ok=True)
    spec["inputs_path"], spec["inputs_text"] = str(side), "asset meshcore_host " + "0" * 64 + "\n"
    seen = []
    monkeypatch.setattr(blr.os, "sync", lambda: seen.append((program.exists(), side.exists(), marker.exists())))
    blr.run(spec)
    assert seen == [(True, False, False)] and side.exists() and marker.exists()


def test_an_unwritable_build_input_sidecar_leaves_no_marker(tmp_path):
    """Sidecar first, then the marker: when the sidecar cannot be written the build must read NOT
    built (no marker), never built-and-unrecorded."""
    spec, marker = _marker_spec(tmp_path, steps=[{"argv": ["true"]}])
    (marker.parent / "bin").write_text("a file where the sidecar's directory should be")
    spec["inputs_path"] = str(marker.parent / "bin" / ".lhpc-build-inputs")
    spec["inputs_text"] = "asset meshcore_host " + "0" * 64 + "\n"
    with pytest.raises(SystemExit) as e:
        blr.run(spec)
    assert e.value.code != 0
    assert not marker.exists(), "the marker was written although the build-input sidecar was not"


def test_a_failed_detached_build_leaves_no_marker(tmp_path):
    """Invalidate before step one, write only after every step passes: a failed build
    must leave the marker ABSENT, never the stale one and never a fresh one."""
    spec, marker = _marker_spec(tmp_path, steps=[{"argv": ["false"]}])
    marker.write_text("lhpc build complete\n")                     # pre-receipt marker
    with pytest.raises(SystemExit) as e:
        blr.run(spec)
    assert e.value.code != 0
    assert not marker.exists(), "a failed build must not leave any completion marker"


def test_an_unsafe_marker_aborts_before_any_step(tmp_path):
    """A symlinked marker must abort the job before the first step runs — removing
    through it could delete a file outside the build tree."""
    spec, marker = _marker_spec(tmp_path, steps=[{"argv": ["touch", str(tmp_path / "ran")]}])
    outside = tmp_path / "outside"; outside.write_text("keep me")
    marker.symlink_to(outside)
    with pytest.raises(SystemExit):
        blr.run(spec)
    assert not (tmp_path / "ran").exists(), "no step may run behind an unsafe marker"
    assert outside.read_text() == "keep me"


# ---- the generated launcher as a REAL sub-process: lock contention and step timeouts ----------------
# The runtime module above is unit-tested in process; these prove the rendered script, run as the
# detached job would run it, contends for the same flock files the controller uses.

def _launch(launcher, **env):
    return subprocess.run([sys.executable, str(launcher)], capture_output=True, text=True,
                          env={**os.environ, **env})


def test_build_launcher_acquires_and_blocks_on_source_lock(tmp_path):
    rt = tmp_path / "rt"
    locks = Paths(runtime_root=rt).under("state", "locks"); locks.mkdir(parents=True, exist_ok=True)
    lock = locks / "src.lock"; lock.touch()           # the runtime-structured source lock
    marker = tmp_path / "ran"
    # A step that creates a marker so we can prove it ran only when unlocked.
    steps = [{"argv": ["touch", str(marker)]}]
    script = commands.render_build_launcher(steps, str(rt), str(tmp_path), [str(lock)])
    launcher = tmp_path / "launch.py"; launcher.write_text(script)

    # 1) lock HELD by us -> launcher must fail fast (exit 3) and not run the step.
    fd = os.open(str(lock), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        r = _launch(launcher, LHPC_BUILD_LOCK_WAIT_S="0.4")
        assert r.returncode == 3 and "could not acquire source lock" in r.stderr
        assert not marker.exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)

    # 2) lock FREE -> launcher acquires it, runs the step, exits 0.
    r = _launch(launcher)
    assert r.returncode == 0 and marker.exists()


def test_build_launcher_lock_contends_with_operation_lock(tmp_path):
    # The launcher's lock file is the SAME one reslock.operation_lock uses.
    paths = Paths(runtime_root=tmp_path)
    paths.under("state", "locks").mkdir(parents=True, exist_ok=True)
    lp = str(reslock.lock_file_path(paths, reslock.source_lock_key("src/app")))
    script = commands.render_build_launcher([{"argv": ["true"]}], str(tmp_path),
                                            str(tmp_path), [lp])
    launcher = tmp_path / "l.py"; launcher.write_text(script)
    with reslock.operation_lock(paths, reslock.source_lock_key("src/app"), "update", "x"):
        r = _launch(launcher, LHPC_BUILD_LOCK_WAIT_S="0.4")
    assert r.returncode == 3 and "another source operation is in progress" in r.stderr


def _render_launcher(tmp_path, marker, with_journal):
    paths = Paths(runtime_root=tmp_path)
    paths.under("state", "locks").mkdir(parents=True, exist_ok=True)
    txn = paths.under("state", "source-txn"); txn.mkdir(parents=True, exist_ok=True)
    if with_journal:
        (txn / "garbage.json").write_text("{ unresolved")
    idx = str(reslock.lock_file_path(paths, "source-txn-index"))
    script = commands.render_build_launcher([{"argv": ["touch", str(marker)]}], str(tmp_path),
                                            str(tmp_path), [], index_lock=idx)
    launcher = tmp_path / "l.py"; launcher.write_text(script)
    return launcher


def test_detached_launcher_blocks_on_pending_journal(tmp_path):
    marker = tmp_path / "ran"
    launcher = _render_launcher(tmp_path, marker, with_journal=True)
    r = _launch(launcher, LHPC_BUILD_LOCK_WAIT_S="0.4")
    assert r.returncode == 3 and "blocked" in r.stderr and "state/source-txn/" in r.stderr
    assert not marker.exists()                    # never touched the source


def test_detached_launcher_blocks_while_index_held(tmp_path):
    marker = tmp_path / "ran"
    launcher = _render_launcher(tmp_path, marker, with_journal=False)
    paths = Paths(runtime_root=tmp_path)
    with reslock.operation_lock(paths, "source-txn-index", "adopt", "x"):
        r = _launch(launcher, LHPC_BUILD_LOCK_WAIT_S="0.4")
    assert r.returncode == 3 and "index busy" in r.stderr
    assert not marker.exists()


def test_detached_launcher_runs_when_no_journal_and_index_free(tmp_path):
    # The positive half of the two blocks above: the launcher production renders always carries
    # an index lock, so a launcher that blocked on the index path unconditionally would pass
    # every blocking test and never build anything.
    marker = tmp_path / "ran"
    launcher = _render_launcher(tmp_path, marker, with_journal=False)
    r = _launch(launcher, LHPC_BUILD_LOCK_WAIT_S="0.4")
    assert r.returncode == 0 and marker.exists()


def _dead_or_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            st = fh.read()
        return st[st.rindex(")") + 2] in ("Z", "X", "x")
    except (OSError, ValueError):
        return True


# wallclock: the launcher's clock stands still until the step has named its child, then it is the real one: the step timeout can
# never end a step that is still starting.
_CLOCK_FROM_CHILDPID = ("import os, runpy, sys, time\n_real, _t0 = time.monotonic, time.monotonic()\n"
                        "time.monotonic = lambda: _real() if os.path.exists(sys.argv[2]) else _t0\n"
                        "runpy.run_path(sys.argv[1], run_name='__main__')\n")


@pytest.mark.wallclock("the rendered launcher kills a real step at its real 0.6 s timeout, less than 10 s after the "
                       "step named its child; the 50 s bound is a hang guard, below the step's 60 s sleep")
def test_build_launcher_step_timeout_kills_child_group(tmp_path):
    prog = ("import os, subprocess, sys, time\n"
            "c = subprocess.Popen(['sleep', '60'])\n"
            "open(sys.argv[1] + '.new', 'w').write('%d %r' % (c.pid, time.monotonic()))\n"
            "os.replace(sys.argv[1] + '.new', sys.argv[1])\n"
            "time.sleep(60)\n")
    childpid = tmp_path / "childpid"
    steps = [{"argv": [sys.executable, "-c", prog, str(childpid)]}]
    launcher = tmp_path / "l.py"
    launcher.write_text(commands.render_build_launcher(steps, str(tmp_path), str(tmp_path), []))
    r = subprocess.run([sys.executable, "-c", _CLOCK_FROM_CHILDPID, str(launcher), str(childpid)],
                       capture_output=True, text=True, timeout=50,
                       env={**os.environ, "PYTHONPATH": str(REPO), "LHPC_BUILD_STEP_TIMEOUT_S": "0.6"})
    assert r.returncode == 124 and "step timed out" in r.stderr
    child, named = childpid.read_text().split()
    assert time.monotonic() - float(named) < 10            # one clock for every process of the host
    child = int(child)
    try:
        fd = os.pidfd_open(child)                          # readable once it has exited (a zombie too)
    except ProcessLookupError:
        fd = None                                          # already gone
    if fd is not None:
        try:
            select.select([fd], [], [], 6.0)               # bounded: returns at the exit itself
        finally:
            os.close(fd)
    assert _dead_or_zombie(child)                          # step's child killed with the group


# ---- F42: a web Build ends on a stall, not on the clock --------------------------------------------

# wallclock: a real step that computes for 3 s
_BUSY_3S = "import time\nt = time.time()\nwhile time.time() - t < 3: pass"


def _build_spec(tmp_path, argv, **kw):
    return {**_spec(tmp_path, steps=[{"argv": argv}]), "op": "build", **kw}


@pytest.mark.slow
@pytest.mark.wallclock("a real step computes for 3 s, past its real 1 s spec timeout")
def test_web_build_outlives_spec_step_timeout(tmp_path, monkeypatch):
    # The spec's 1 s (the manifest value) is below the 24 h guard, so it no longer ends a step that
    # keeps computing for 3 s; only a stall (1 s here) would.
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    monkeypatch.setenv("LHPC_BUILD_STALL_S", "1")
    blr.run(_build_spec(tmp_path, [sys.executable, "-c", _BUSY_3S], step_timeout="1", sample_s=0.2))


@pytest.mark.parametrize("bad", ["0", "nan", "inf", "x"])
def test_web_build_rejects_bad_stall(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("LHPC_BUILD_STALL_S", bad)
    marker = tmp_path / "ran"
    with pytest.raises(SystemExit) as e:
        blr.run(_build_spec(tmp_path, ["touch", str(marker)]))
    assert e.value.code == 3 and not marker.exists()        # never unlimited, no step ran


@pytest.mark.parametrize("bad", ["-5", "nan", "inf", "x"])
def test_web_build_rejects_bad_spec_step_timeout(tmp_path, monkeypatch, bad):
    # DELTA 1: the spec's (manifest) value goes through the same check as the env.
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    marker = tmp_path / "ran"
    with pytest.raises(SystemExit) as e:
        blr.run(_build_spec(tmp_path, ["touch", str(marker)], step_timeout=bad))
    assert e.value.code == 3 and not marker.exists()


def test_web_build_limits_follow_build_limits(tmp_path, monkeypatch):
    # The launcher's limits are progress.build_limits' answer — the CLI's rule, not a copy.
    seen = []
    real = blr._run_step
    def _rec(argv, cwd, env, timeout, stall_s=None, sample_s=None):
        seen.append((timeout, stall_s))
        return real(argv, cwd, env, timeout, stall_s, sample_s)
    monkeypatch.setattr(blr, "_run_step", _rec)
    monkeypatch.delenv("LHPC_BUILD_STEP_TIMEOUT_S", raising=False)
    monkeypatch.delenv("LHPC_BUILD_STALL_S", raising=False)
    blr.run(_build_spec(tmp_path, ["true"], step_timeout="1800.0"))
    blr.run(_build_spec(tmp_path, ["true"], step_timeout="0.0"))      # the manifest declares none
    monkeypatch.setenv("LHPC_BUILD_STEP_TIMEOUT_S", "2")
    monkeypatch.setenv("LHPC_BUILD_STALL_S", "60")
    blr.run(_build_spec(tmp_path, ["true"], step_timeout="1800.0"))
    assert seen == [(86400.0, 600.0), (86400.0, 600.0), (2.0, 60.0)]


def test_web_step_cannot_outlive_its_ceiling_by_a_wait_slice(tmp_path, monkeypatch, fake_clock):
    # Ceiling 1.55 s (on no slice boundary), sample 1 s: a step that would end on its own at 1.8 s ends AT the
    # ceiling — each wait is capped by the time REMAINING to the ceiling, not by a whole slice. The time is the fake
    # clock's (the step's Watch takes it), so no margin can be lost to load: a wait on the step advances it by
    # exactly its timeout (at least 1 µs, as a real wait takes); at 1.8 s the step "ends on its own" (it is killed,
    # as its own exit). Any other wait (ionice, the wait after the stop) is the real one and moves no fake time.
    from lhpc.core import proctree, progress
    argv = [sys.executable, "-c", "import signal; signal.pause()"]
    probe = subprocess.Popen(["true"])                            # the real class (the suite may wrap
    probe.wait()                                                  # the `Popen` name in a guard)
    popen, real_wait = type(probe), type(probe).wait
    t0 = fake_clock.monotonic()
    end, ceiling, stopped_at = t0 + 1.8, 1.55, []

    def wait(self, timeout=None):
        if self.args != argv or timeout is None or self.poll() is not None or stopped_at:
            return real_wait(self, timeout)
        if fake_clock.monotonic() + timeout < end:
            fake_clock.advance(max(timeout, 1e-6))
            raise subprocess.TimeoutExpired(self.args, timeout)
        fake_clock.advance(max(0.0, end - fake_clock.monotonic()))
        self.kill()
        return real_wait(self)
    real_watch, real_terminate = progress.Watch, proctree.terminate_session

    def terminate(token, exclude_pid, **kw):
        stopped_at.append(fake_clock.monotonic())
        return real_terminate(token, exclude_pid, **kw)
    monkeypatch.setattr(popen, "wait", wait)
    monkeypatch.setattr(progress, "Watch", lambda *a, **kw: real_watch(*a, clock=fake_clock.monotonic, **kw))
    monkeypatch.setattr(proctree, "terminate_session", terminate)
    rc, reason, _unverified = blr._run_step(argv, str(tmp_path), dict(os.environ), ceiling, None, 1.0)
    assert (rc, reason) == (124, "budget")
    assert ceiling <= stopped_at[0] - t0 <= ceiling + 1e-5         # stopped at the ceiling, not a slice past it
