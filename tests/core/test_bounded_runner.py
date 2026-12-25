"""B — the shared command runner bounds captured output in memory and terminates the whole
child process group (TERM→KILL) on timeout, so a runaway build/test cannot exhaust memory
or orphan sub-processes. Uses harmless local subprocesses (python3/sleep) — no RF/hardware."""

import os
import select
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from lhpc.core.probes.backends import RealCommandRunner, _MAX_CAPTURE_BYTES


def test_large_output_is_bounded_in_memory():
    r = RealCommandRunner().run(
        ["python3", "-c", "import sys; sys.stdout.write('x' * (5 * 1024 * 1024))"], timeout=20)
    assert r.returncode == 0
    assert 0 < len(r.stdout) <= _MAX_CAPTURE_BYTES        # capped to the tail
    assert set(r.stdout) == {"x"}                          # the retained tail is real output


def test_stdout_stderr_kept_separate():
    r = RealCommandRunner().run(
        ["python3", "-c", "import sys; sys.stdout.write('OUT'); sys.stderr.write('ERR')"],
        timeout=10)
    assert r.stdout == "OUT" and r.stderr == "ERR"        # streams not merged (git parsing safe)


@pytest.mark.wallclock("a real child is killed at a real 0.4 s timeout; the 5 s bound tells the kill from waiting "
                        "out its 30 s sleep")
def test_timeout_kills_process_group_promptly():
    t0 = time.time()
    r = RealCommandRunner().run(["sleep", "30"], timeout=0.4)
    assert r.timed_out and r.returncode == 124
    assert time.time() - t0 < 5.0                          # killed, not waited out


def _timeout_once_ready(monkeypatch, ready):
    """The run's timeout on a fake clock: the exit wait (the runner's poll that registers POLLIN alone; the pipe
    drains keep the real poll) reaches its deadline only once `ready` exists, i.e. once the program has built its
    whole tree. No real start margin: a slow start (a loaded host) only delays the deadline. The program must get
    there within 30 s of real time, else the test fails here, never later on a partial tree."""
    import select
    real = select.poll

    class ExitWaitOnFakeClock:
        def __init__(self):
            self._p, self._exit_wait = real(), False

        def register(self, fd, mask):
            self._exit_wait = mask == select.POLLIN
            self._p.register(fd, mask)

        def poll(self, *a):
            if not self._exit_wait:
                return self._p.poll(*a)
            for _ in range(300):                          # bounded: 300 x 0.1 s of real time
                if ready.exists():
                    return []                             # the clock is at the deadline: timed out
                if self._p.poll(100):
                    raise AssertionError("the program exited before its tree was ready")
            raise AssertionError("the program did not build its tree within 30 s")
    monkeypatch.setattr(select, "poll", ExitWaitOnFakeClock)


@pytest.mark.wallclock("a real parent and grandchild sleep until they are killed; the time limit itself is the "
                       "fake clock's")
def test_timeout_terminates_child_tree(tmp_path, monkeypatch):
    # A parent that spawns a grandchild sleep in the SAME session; on timeout the whole
    # group is killed, so the grandchild does not outlive the run.
    ready = tmp_path / "ready"
    prog = ("import pathlib, subprocess, time, sys;"
            "p = subprocess.Popen(['sleep', '30']);"
            "sys.stdout.write(str(p.pid) + '\\n'); sys.stdout.flush();"
            f"pathlib.Path({str(ready)!r}).touch();"
            "time.sleep(30)")
    _timeout_once_ready(monkeypatch, ready)
    r = RealCommandRunner().run(["python3", "-c", prog], timeout=30)
    assert r.timed_out
    child_pid = int(r.stdout.strip().splitlines()[0])
    # The grandchild was killed with the group. Use the PRODUCTION liveness predicate, which reads
    # /proc/<pid>/stat and treats a reaped-pending zombie (Z/X) as ceased — `kill -0` would call a
    # zombie "alive", so it fails on any non-reaping init (containers/some CI).
    import os
    import select

    from lhpc.core import procident
    try:
        fd = os.pidfd_open(child_pid)                  # readable once it has exited (a zombie too): no sleep loop
    except ProcessLookupError:
        fd = None                                      # already gone
    if fd is not None:
        try:
            select.select([fd], [], [], 5.0)           # bounded: the KILL lands well within it
        finally:
            os.close(fd)
    assert not procident.proc_alive(child_pid)


def _dead_or_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            st = fh.read()
        return st[st.rindex(")") + 2] in ("Z", "X", "x")
    except (OSError, ValueError):
        return True                                       # /proc gone -> dead


def _ready_line(p, bound: float = 10.0) -> bytes:
    """The next complete line of `p`'s stdout, or a loud failure when the line is not complete within one overall
    `bound` or the pipe ends first (a child that died before its marker, or hangs part-way, must not block the
    test). One byte per read, so the next line stays in the pipe for the next call."""
    fd = p.stdout.fileno()
    os.set_blocking(fd, False)
    deadline = time.monotonic() + bound  # wallclock: the bound on a real child's line
    buf = b""
    while True:
        remaining = deadline - time.monotonic()  # wallclock: the bound on a real child's line
        assert remaining > 0, f"no complete line from the child within {bound} s (got {buf!r})"
        if not select.select([fd], [], [], remaining)[0]:
            continue                                      # the bound ran out; the next pass fails loudly
        chunk = os.read(fd, 1)
        assert chunk, f"EOF from the child before a complete line (got {buf!r})"
        buf += chunk
        if chunk == b"\n":
            return buf


def _wait_ended(pid: int, bound: float = 5.0) -> None:
    """Wait on `pid`'s pidfd until it has ended (a zombie counts) or `bound` passes: the wait returns at the exit
    itself, it never polls. The caller still asserts the end."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return                                            # already gone
    try:
        select.select([fd], [], [], bound)
    finally:
        os.close(fd)


@pytest.mark.slow
@pytest.mark.wallclock("a real leader sleeps until it is told to end; the time limit itself is the fake clock's")
def test_timeout_kills_term_ignoring_child_that_outlives_parent(tmp_path, monkeypatch):
    # The parent spawns a child that IGNORES SIGTERM and, on its own SIGTERM, the parent
    # exits immediately — so the leader dies but the child survives in the original session.
    # The runner must detect the surviving session member and SIGKILL the whole group.
    import sys
    ready = tmp_path / "ready"
    prog = (
        "import signal, subprocess, sys, os, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"   # leader exits on TERM
        "child = subprocess.Popen([sys.executable, '-c',"
        " 'import pathlib, signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        " pathlib.Path(sys.argv[1]).touch(); signal.pause()', sys.argv[1]])\n"   # ready once it ignores TERM
        "sys.stdout.write(str(child.pid) + '\\n'); sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    _timeout_once_ready(monkeypatch, ready)
    r = RealCommandRunner().run([sys.executable, "-c", prog, str(ready)], timeout=30)
    assert r.timed_out
    child_pid = int(r.stdout.strip().splitlines()[0])
    _wait_ended(child_pid)                                # bounded wait for the KILL to land
    assert _dead_or_zombie(child_pid)                     # TERM-ignoring child was SIGKILLed


@pytest.mark.slow
@pytest.mark.wallclock("a real leader and its child sleep until they are killed")
def test_proctree_valid_token_kills_term_ignoring_child():
    # #13: a VALID token still kills a TERM-ignoring child that outlives its parent.
    import subprocess, sys, os
    from lhpc.core import proctree
    p = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess, signal, sys, time\n"
         "subprocess.Popen(['sleep', '60'])\n"           # child in the same session
         "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"  # leader ignores TERM
         "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
         "time.sleep(60)\n"],
        stdout=subprocess.PIPE, bufsize=0, start_new_session=True)  # unbuffered: _ready_line reads the pipe itself
    token = proctree.capture_session_token(p.pid)         # FULL typed token at spawn
    assert token and token.sid == p.pid and token.pgid == p.pid
    assert _ready_line(p) == b"ready\n"                 # the child runs and the leader ignores TERM
    res = proctree.terminate_session(token, os.getpid())  # TERM ignored -> escalates to KILL
    try:
        p.wait(timeout=2)
    except Exception:
        pass
    assert res == proctree.Termination.TERMINATED         # whole session cleared
    assert not proctree.session_members(p.pid, os.getpid())


@pytest.mark.wallclock("a real child sleeps through the refused signals")
def test_proctree_missing_or_incomplete_token_never_signals():
    # #11: no/incomplete token -> fail closed, UNVERIFIED, never signal.
    import subprocess, sys, os, dataclasses
    from lhpc.core import proctree
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         start_new_session=True)
    try:
        assert proctree.terminate_session(None, os.getpid()) is proctree.Termination.UNVERIFIED
        real = proctree.capture_session_token(p.pid)
        incomplete = dataclasses.replace(real, starttime=0)     # zeroed field -> not complete
        assert proctree.terminate_session(incomplete, os.getpid()) is proctree.Termination.UNVERIFIED
        assert p.poll() is None                            # NOT signalled
    finally:
        p.kill(); p.wait()


def _raw_token(pid):
    """A SessionToken for ANY pid, bypassing capture_session_token's session-leader
    invariant — these tests intentionally probe NON-leader pids to exercise
    terminate_session's fail-closed ownership checks."""
    from lhpc.core import proctree
    import os
    with open(f"/proc/{pid}/stat") as fh:
        data = fh.read()
    rest = data[data.rindex(")") + 2:].split()
    return proctree.SessionToken(pid=pid, starttime=int(rest[19]),
                                 sid=os.getsid(pid), pgid=os.getpgid(pid))


@pytest.mark.wallclock("a real child sleeps through the refused signal")
def test_proctree_wrong_token_does_not_signal():
    # #12: a live pid that is NOT a session leader + a WRONG start-time token -> neither the
    # token nor a session member matches -> nothing is signalled.
    import subprocess, sys, os, dataclasses
    from lhpc.core import proctree
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])  # no new session
    try:
        wrong = dataclasses.replace(_raw_token(p.pid), starttime=987654321)
        res = proctree.terminate_session(wrong, os.getpid(), term_grace=0.2, kill_grace=0.2)
        assert not res.ok and p.poll() is None             # NOT signalled (ownership not proven)
    finally:
        p.kill(); p.wait()


def test_proctree_absent_pid_no_throw():
    from lhpc.core import proctree
    tok = proctree.SessionToken(pid=999_999_999, starttime=123, sid=999_999_999, pgid=999_999_999)
    res = proctree.terminate_session(tok, 1)               # nothing owned, no throw
    assert res is proctree.Termination.ALREADY_CEASED and res.ok


def test_proctree_never_signals_controller_group():
    # §1 #6: a token that resolves to the CONTROLLER's own group is never signalled — a
    # stale/mismatched token must not authorize killing ourselves (if it did, pytest dies).
    import os, dataclasses
    from lhpc.core import proctree
    stale = dataclasses.replace(_raw_token(os.getpid()), starttime=987654321)  # stale
    res = proctree.terminate_session(stale, os.getpid(), term_grace=0.1, kill_grace=0.1)
    assert res is proctree.Termination.UNVERIFIED                     # no signal; we're alive


def test_command_result_may_still_be_running_flags():
    from lhpc.core.probes.backends import CommandResult
    assert CommandResult(124, "", "", timed_out=True, termination="incomplete").may_still_be_running
    assert CommandResult(124, "", "", timed_out=True, termination="unverified").may_still_be_running
    assert not CommandResult(124, "", "", timed_out=True, termination="terminated").may_still_be_running
    assert not CommandResult(0, "", "").may_still_be_running


@pytest.mark.wallclock("a real child is terminated at a real 0.4 s timeout")
def test_runner_surfaces_termination_status_on_timeout():
    # #11: a normal timeout is cleanly TERMINATED and the status is carried on the result.
    r = RealCommandRunner().run(["sleep", "30"], timeout=0.4)
    assert r.timed_out and r.returncode == 124
    assert r.termination == "terminated" and not r.may_still_be_running


@pytest.mark.slow
@pytest.mark.wallclock("a real leader and its descendant sleep until they are killed")
def test_proctree_kills_setpgrp_descendant_in_session():
    # #12: a descendant that calls setpgrp() (new group, SAME session) and ignores TERM,
    # outliving its leader, is still reached — we signal EVERY group in the private session.
    import subprocess, sys, os
    from lhpc.core import proctree
    prog = (
        "import os, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c',"
        " 'import os,signal,sys,time; os.setpgrp();"
        " signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        " sys.stdout.write(\"ignoring\\\\n\"); sys.stdout.flush(); time.sleep(60)'])\n"
        "sys.stdout.write(str(child.pid) + '\\n'); sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", prog], stdout=subprocess.PIPE, bufsize=0,
                         start_new_session=True)
    try:
        token = proctree.capture_session_token(p.pid)
        lines = {_ready_line(p).strip(), _ready_line(p).strip()}  # the pid and the descendant's line,
        assert b"ignoring" in lines                                         # in either order: it ignores TERM
        child_pid = int((lines - {b"ignoring"}).pop())
        res = proctree.terminate_session(token, os.getpid())
        try:
            p.wait(timeout=3)
        except Exception:
            pass
        _wait_ended(child_pid, bound=6.0)
        assert _dead_or_zombie(child_pid)                    # setpgrp child was reached + killed
        assert res == proctree.Termination.TERMINATED
    finally:
        try:
            p.kill(); p.wait()
        except Exception:
            pass


@pytest.mark.wallclock("a real leader and its escaped child sleep until the test ends them")
def test_setsid_descendant_is_outside_proven_ownership():
    # §4: a descendant that calls setsid() LEAVES our private session and is OUTSIDE the
    # proven ownership set — session_members does not include it (documented behavior: we
    # neither see nor claim to have killed a session escapee; we never falsely report it).
    import subprocess, sys, os
    from lhpc.core import proctree
    prog = ("import os, subprocess, sys, time\n"
            "c = subprocess.Popen([sys.executable, '-c',"
            " 'import os,sys,time; os.setsid(); sys.stdout.write(\"setsid\\\\n\"); sys.stdout.flush(); time.sleep(30)'])\n"
            "sys.stdout.write(str(c.pid) + '\\n'); sys.stdout.flush()\n"
            "time.sleep(30)\n")
    p = subprocess.Popen([sys.executable, "-c", prog], stdout=subprocess.PIPE, bufsize=0,
                         start_new_session=True)
    child = None
    try:
        lines = {_ready_line(p).strip(), _ready_line(p).strip()}  # the pid and the grandchild's line,
        assert b"setsid" in lines                                           # in either order: its setsid() landed
        child = int((lines - {b"setsid"}).pop())
        assert os.getsid(child) != p.pid                        # p was spawned start_new_session -> sid == p.pid
        members = proctree.session_members(p.pid, os.getpid())
        assert child not in members                             # setsid escapee not in our session
        assert p.pid in members                                 # the leader IS ours (so members is non-empty)
    finally:
        if child:
            try:
                os.kill(child, 9)
            except OSError:
                pass
        p.kill(); p.wait()


# --- F42: a build step ends on a stall, not on the clock ------------------------------------------

@pytest.mark.slow
@pytest.mark.wallclock("the stall rule samples a real sleeping step's process tree (CPU, I/O) over real time; the 5 s bound "
                       "tells a stall at 1 s from the 60 s ceiling")
@pytest.mark.parametrize("controlled", [False, True], ids=["fast", "controlled"])
def test_sleeping_step_is_stalled(tmp_path, controlled):
    # A step whose whole session sleeps (no CPU, no I/O, no output after its first line) is ended
    # by the stall rule long before its ceiling, and no member survives.
    log = tmp_path / "step.log"
    kw = {"should_cancel": lambda: False} if controlled else {}
    t0 = time.time()
    with open(log, "wb" if controlled else "w") as fh:
        r = RealCommandRunner().run_streaming(["sh", "-c", "sleep 30 & echo $!; wait"],
                                              timeout=60, log_fh=fh, stall_s=1, sample_s=0.2, **kw)
    assert r.timed_out and r.returncode == 124 and r.stop_reason == "stalled"
    assert time.time() - t0 < 5.0
    bg = int(log.read_text().split()[0])
    _wait_ended(bg)
    assert _dead_or_zombie(bg)                            # the background sleep is gone too


@pytest.mark.slow
@pytest.mark.parametrize("controlled", [False, True], ids=["fast", "controlled"])
def test_a_busy_step_still_ends_at_its_ceiling(tmp_path, controlled):
    # preservation: the ceiling still applies to a step that is busy all the time.
    kw = {"should_cancel": lambda: False} if controlled else {}
    with open(tmp_path / "step.log", "wb" if controlled else "w") as fh:
        r = RealCommandRunner().run_streaming(["python3", "-c", "while True: pass"], timeout=1.5,
                                              log_fh=fh, stall_s=1, sample_s=0.2, **kw)
    assert r.timed_out and r.stop_reason == "budget"


@pytest.mark.parametrize("controlled", [False, True], ids=["fast", "controlled"])
def test_a_step_cannot_outlive_its_ceiling_by_a_wait_slice(tmp_path, controlled, monkeypatch, fake_clock):
    # Ceiling 1.55 s (on no slice boundary: the fast path waits 1 s slices, the controlled path 0.1 s), sample 1 s: a
    # step that would end on its own at 1.8 s ends AT the ceiling, never past it — each wait is capped by the time
    # REMAINING to the ceiling, not by a whole slice. The time is the fake clock's (the Watch's, through the runner's
    # _watch seam), so no margin can be lost to load: a wait advances it by exactly its timeout (at least 1 µs, as a
    # real wait takes); at 1.8 s the child "ends on its own" (it is killed, as its own exit). A wait on a child that has
    # already ended, or without a timeout, is the real wait and moves no fake time.
    import subprocess
    probe = subprocess.Popen(["true"])                            # the real class (the suite may wrap
    probe.wait()                                                  # the `Popen` name in a guard)
    popen, real_wait = type(probe), type(probe).wait
    t0 = fake_clock.monotonic()
    end, ceiling = t0 + 1.8, 1.55

    def wait(self, timeout=None):
        if timeout is None or self.poll() is not None:
            return real_wait(self, timeout)
        if fake_clock.monotonic() + timeout < end:
            fake_clock.advance(max(timeout, 1e-6))
            raise subprocess.TimeoutExpired(self.args, timeout)
        fake_clock.advance(max(0.0, end - fake_clock.monotonic()))
        self.kill()
        return real_wait(self)
    monkeypatch.setattr(popen, "wait", wait)
    monkeypatch.setattr(RealCommandRunner, "_watch", staticmethod(
        lambda progress, stall_s, timeout, sample_s, token, out_size:
            progress.Watch(stall_s, timeout, sample_s, clock=fake_clock.monotonic)))
    kw = {"should_cancel": lambda: False} if controlled else {}
    with open(tmp_path / "step.log", "wb" if controlled else "w") as fh:
        r = RealCommandRunner().run_streaming(["python3", "-c", "import signal; signal.pause()"], timeout=ceiling,
                                              log_fh=fh, sample_s=1.0, **kw)
    assert r.timed_out and r.returncode == 124 and r.stop_reason == "budget"
    assert ceiling <= fake_clock.monotonic() - t0 <= ceiling + 1e-5    # ended at the ceiling, not a slice past it


# A child whose descendant leaves the session (setsid) still holding stdout, prints that
# descendant's pid and exits at once. The escapee outlives the call by design; it is killed after.
_ESCAPEE = ["sh", "-c", "setsid sleep 8 & echo $!; echo hi"]  # wallclock: a real escapee that outlives the call


def _kill(pid_text):
    import os
    try:
        os.kill(int(pid_text.split()[0]), 9)
    except (ValueError, IndexError, OSError):
        pass


@pytest.mark.wallclock("a real child sleeps until the interrupted wait ends it")
@pytest.mark.parametrize("controlled", [False, True], ids=["fast", "controlled"])
@pytest.mark.parametrize("moment", ["set-up", "wait"])
def test_ctrl_c_ends_a_streamed_step(tmp_path, monkeypatch, controlled, moment):
    # The step has a session of its own, so the terminal's Ctrl-C reaches LHPC only.
    steps = []

    def ctrl_c():
        raise KeyboardInterrupt

    def interrupted_wait(progress, stall_s, timeout, sample_s, token, out_size):
        steps.append(token.pid)
        return ctrl_c() if moment == "set-up" else SimpleNamespace(remaining=ctrl_c)
    monkeypatch.setattr(RealCommandRunner, "_watch", staticmethod(interrupted_wait))
    kw = {"should_cancel": lambda: False} if controlled else {}
    with open(tmp_path / "step.log", "wb") as fh, pytest.raises(KeyboardInterrupt):
        RealCommandRunner().run_streaming(["sleep", "30"], timeout=30, log_fh=fh, **kw)
    _wait_ended(steps[0])
    assert _dead_or_zombie(steps[0])


_READY_ESCAPEE = "setsid sh -c 'echo $$; exec sleep 8' & sleep 30"   # wallclock: it names itself once it is in its own session


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
@pytest.mark.wallclock("the call's own bounded waits for a real escapee that holds the output")
def test_an_interrupted_step_no_longer_writes_into_its_log(tmp_path):
    """The log is the caller's again once the call is over, also when an exception ended it."""
    log, before = tmp_path / "job.log", set(threading.enumerate())

    def ctrl_c():
        if log.read_text().strip():                 # the escapee holds the output now
            raise KeyboardInterrupt
    try:
        with open(log, "wb") as fh, pytest.raises(KeyboardInterrupt):
            RealCommandRunner().run_streaming(["sh", "-c", _READY_ESCAPEE], timeout=30, log_fh=fh,
                                              should_cancel=ctrl_c)
        assert set(threading.enumerate()) <= before
    finally:
        _kill(log.read_text())


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
@pytest.mark.wallclock("the 6 s bound tells a return at once from a wait for the real escapee's 8 s sleep")
def test_run_returns_while_an_escaped_descendant_holds_stdout():
    # Closing the pipe used to wait for the drain thread's buffer lock, i.e. for the escapee to
    # exit: the bounded joins did not bound the call.
    t0 = time.time()
    r = RealCommandRunner().run(_ESCAPEE, timeout=20)
    try:
        assert time.time() - t0 < 6.0
        assert r.returncode == 0 and r.stdout.split()[1:] == ["hi"]
    finally:
        _kill(r.stdout)


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
@pytest.mark.wallclock("the 6 s bound tells a return at once from a wait for the real escapee's 8 s sleep")
def test_streaming_run_returns_and_flags_unverified_output(tmp_path):
    log = tmp_path / "job.log"
    t0 = time.time()
    with open(log, "wb") as fh:
        r = RealCommandRunner().run_streaming(_ESCAPEE, timeout=20, log_fh=fh,
                                              should_cancel=lambda: False)
    try:
        assert time.time() - t0 < 6.0
        assert r.returncode == 0 and r.output_unverified          # the pipe never reached EOF
        assert log.read_text().split()[1:] == ["hi"]
    finally:
        _kill(log.read_text())


def test_a_short_command_is_reaped_without_a_sleep_loop(monkeypatch):
    # A timed `Popen.wait` polls in sleeps of 1 to 50 ms, so every git/systemctl probe was noticed
    # late (on a Zero, 141 sleeps per status page). The runner blocks on the child's exit instead.
    import subprocess

    def no_sleep(_s):
        raise AssertionError("the runner slept while waiting for the child")
    monkeypatch.setattr(subprocess.time, "sleep", no_sleep)
    r = RealCommandRunner().run(["python3", "-c", "print('ok')"], timeout=10)
    assert (r.returncode, r.stdout, r.timed_out) == (0, "ok\n", False)


@pytest.mark.wallclock("the timed-wait fallback kills a real child at a real 0.4 s timeout; the 5 s bound tells "
                       "the kill from waiting out its 30 s sleep")
def test_without_pidfd_the_runner_falls_back_to_the_timed_wait(monkeypatch):
    import os

    def unsupported(_pid, *_a):
        raise OSError(38, "Function not implemented")
    monkeypatch.setattr(os, "pidfd_open", unsupported)
    r = RealCommandRunner().run(["python3", "-c", "import sys; sys.exit(3)"], timeout=10)
    assert (r.returncode, r.timed_out) == (3, False)
    t0 = time.time()
    r = RealCommandRunner().run(["sleep", "30"], timeout=0.4)
    assert r.timed_out and r.returncode == 124 and time.time() - t0 < 5.0


def test_a_child_killed_by_a_signal_reports_the_signal():
    r = RealCommandRunner().run(["sh", "-c", "kill -TERM $$"], timeout=10)
    assert (r.returncode, r.timed_out) == (-15, False)            # as Popen reports it


def test_a_failing_poll_falls_back_to_the_timed_wait_on_the_same_deadline(monkeypatch):
    import select

    real, failed = select.poll, []

    class ExitPollFails:
        # Only the exit wait registers POLLIN alone; the pipe drains (POLLIN|POLLHUP|POLLERR) run
        # on the real poll, so the output is still captured.
        def __init__(self):
            self._p, self._exit_wait = real(), False

        def register(self, fd, mask):
            self._exit_wait = mask == select.POLLIN
            self._p.register(fd, mask)

        def poll(self, *a):
            if self._exit_wait:
                failed.append(1)
                raise OSError(5, "Input/output error")
            return self._p.poll(*a)
    monkeypatch.setattr(select, "poll", ExitPollFails)
    r = RealCommandRunner().run(["python3", "-c", "print('ok')"], timeout=10)
    assert failed == [1]                                          # the fallback branch ran
    assert (r.returncode, r.stdout, r.timed_out) == (0, "ok\n", False)


def test_the_exit_wait_and_its_fallback_share_one_deadline(monkeypatch):
    # Whatever the exit wait has used of the timeout is not given again: the poll waits for what is
    # left of the deadline when it starts, and when it fails part-way the timed wait gets only the rest.
    import select
    import subprocess
    import time as _time
    now = [1000.0]
    monkeypatch.setattr(_time, "monotonic", lambda: now[0])
    real_poll, polls, waits = select.poll, [], []

    class ExitPollFailsLate:
        def __init__(self):
            self._p, self._exit_wait = real_poll(), False

        def register(self, fd, mask):
            self._exit_wait = mask == select.POLLIN
            self._p.register(fd, mask)

        def poll(self, *a):
            if self._exit_wait:
                polls.append(a[0])
                now[0] += 4.0                                     # 4 s of the budget go by
                raise OSError(5, "Input/output error")
            return self._p.poll(*a)
    probe = subprocess.Popen(["true"])                            # the real class (the suite may wrap
    probe.wait()                                                  # the `Popen` name in a guard)
    popen, real_wait = type(probe), type(probe).wait

    def wait(self, timeout=None):
        waits.append(timeout)
        return real_wait(self, timeout)
    import os
    real_open = os.pidfd_open

    def slow_open(pid, *a):
        now[0] += 1.0                                             # 1 s goes by before the poll
        return real_open(pid, *a)
    monkeypatch.setattr(os, "pidfd_open", slow_open)
    monkeypatch.setattr(select, "poll", ExitPollFailsLate)
    monkeypatch.setattr(popen, "wait", wait)
    r = RealCommandRunner().run(["python3", "-c", "print('ok')"], timeout=10)
    assert (r.returncode, r.stdout) == (0, "ok\n")
    assert polls == [9000.0]                                      # what is left when the poll starts
    assert waits[0] == 5.0                                        # the fallback: what is left after it


def test_a_command_gets_the_runners_environment_plus_its_own_variables():
    # `env` adds to the runner's fixed environment; it never brings in the controller's own.
    from lhpc.core.probes.backends import _FIXED_ENV
    r = RealCommandRunner().run(["env"], timeout=10, env={"GIT_OPTIONAL_LOCKS": "0"})
    got = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    assert got == {**_FIXED_ENV, "GIT_OPTIONAL_LOCKS": "0"}


def test_a_command_in_a_test_cannot_reach_the_users_own_systemd():
    # the suite's isolation (tests/conftest.py): else a self-update test restarts the developer's running console
    r = RealCommandRunner().run(["env"], timeout=10)
    got = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    assert "DBUS_SESSION_BUS_ADDRESS" not in got and "DBUS_SESSION_BUS_ADDRESS" not in os.environ
    assert got.get("XDG_RUNTIME_DIR") == os.environ["XDG_RUNTIME_DIR"]
    assert not os.path.exists(os.path.join(got["XDG_RUNTIME_DIR"], "systemd/private"))


@pytest.mark.parametrize("cache", ["/srv/pio-build-cache", None])
def test_platformios_build_cache_reaches_a_step_only_when_set(cache):
    """PlatformIO's own build cache: set in LHPC's environment, every runner child (a build step through the
    detached launcher too) gets it; unset, the child has none — the same build as before."""
    probe = ("from lhpc.core.probes.backends import RealCommandRunner; "
             "print(RealCommandRunner().run(['sh', '-c', 'echo \"[${PLATFORMIO_BUILD_CACHE_DIR-unset}]\"'],"
             " 30).stdout, end='')")
    env = {k: v for k, v in os.environ.items() if k != "PLATFORMIO_BUILD_CACHE_DIR"}
    if cache:
        env["PLATFORMIO_BUILD_CACHE_DIR"] = cache
    out = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True,
                         timeout=60, check=False).stdout
    assert out.strip() == f"[{cache or 'unset'}]"


def test_the_runner_hands_the_text_over_on_stdin_and_a_command_that_reads_none_still_ends():
    text = "set x y\nquit\n"
    run = RealCommandRunner().run
    assert run([sys.executable, "-c", "import sys; print(sys.stdin.read().count(chr(10)))"], 20.0, stdin_text=text).stdout == "2\n"
    assert run([sys.executable, "-c", "print(1)"], 20.0, stdin_text=text).returncode == 0
    assert run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], 20.0).stdout == "''\n", "no text: nothing to read"
