"""B — verified ownership: LHPC only signals a process whose full identity (pid,
start time, pgid, sid, executable, argv fingerprint) still matches an ownership
record AND that is an LHPC-owned session leader, not the controller's own group.
Uses controlled real subprocesses."""

import os
import select
import signal
import subprocess
import sys
import time
import types

import pytest

from lhpc.core.lifecycle import Lifecycle
from lhpc.core import commands, jobs
from lhpc.core.model import Component, ComponentKind, ProcessSpec, Stack
from lhpc.core.config import Config
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem

STACK = Stack(id="daemon", name="d", main="loraham-daemon")
# ProcessSpec matches the real `sleep` we spawn (exact basename, no substring).
COMP = Component(id="loraham-daemon", name="d", kind=ComponentKind.SERVICE,
                 process=ProcessSpec(exec_name="sleep"))


@pytest.fixture
def reaper():
    procs = []
    yield procs
    for p in procs:
        try:
            p.kill()          # single PID only — never killpg (could hit pytest's group)
            p.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _life(tmp_path, cmdlines=None):
    sys = FakeSystem(cmdlines_data=cmdlines or {}).system
    return Lifecycle(Paths(runtime_root=tmp_path), (), Config(), sys, spawn=lambda a, l: None)


def _leader(reaper):
    """A real detached process in its OWN session (as LHPC starts components).
    Wait until its /proc identity is fully observable (exe symlink ready), so a
    record taken now matches a later verify (avoids a startup race)."""
    p = subprocess.Popen(["sleep", "30"], start_new_session=True,  # wallclock: a real long-lived process
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    reaper.append(p)
    for _ in range(50):
        ident = Lifecycle._proc_identity(p.pid)
        if ident and ident["exec"] == "sleep":
            break
        time.sleep(0.02)  # wallclock: the kernel's exec window of a real process, bounded at 1 s
    return p


def _ended_within(pid: int, bound: float = 5.0) -> None:
    """Wait on `pid`'s pidfd until it has ended (a zombie counts) or `bound` passes: the wait returns at the exit
    itself, it never polls and it reaps nothing. The caller asserts the end."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return                                            # already gone
    try:
        select.select([fd], [], [], bound)
    finally:
        os.close(fd)


def _lifecycle_clock(monkeypatch, fake_clock):
    """lifecycle's clock is the fake one: its bounded waits advance it and never block."""
    from lhpc.core import lifecycle
    monkeypatch.setattr(lifecycle, "time", types.SimpleNamespace(
        monotonic=fake_clock.monotonic, sleep=fake_clock.sleep, time=fake_clock.time,
        monotonic_ns=lambda: int(fake_clock.monotonic() * 1e9)))


@pytest.mark.needs_session
def test_owned_session_leader_is_verified_and_stopped(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    assert life.verify_owned(life.owned_records("loraham-daemon")[0])[0] is True
    res = life.stop(COMP)
    assert res.outcome.value == "stopped" and res.pid == p.pid
    assert life.owned_records("loraham-daemon") == []      # record cleared after cessation


@pytest.mark.wallclock("a real sleeping child is the live matching process; nothing is timed")
def test_manual_matching_process_without_record_is_not_killed(tmp_path, reaper):
    p = _leader(reaper)
    # A process that matches the ProcessSpec is running, but LHPC has NO record.
    life = _life(tmp_path, cmdlines={p.pid: ["sleep", "30"]})
    res = life.stop(COMP)
    assert res.outcome.value == "manual_required" and not res.ok
    assert life._proc_alive(p.pid)                         # untouched


@pytest.mark.needs_session
def test_stale_record_after_process_exit_is_cleaned_not_blocked(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    p.terminate(); p.wait()                                # process exits -> record is stale
    res = life.stop(COMP)
    # The original process is PROVABLY gone: its stale record is DROPPED (never signalled),
    # and the stop converges to STOPPED instead of being blocked forever as "unverified".
    assert res.outcome.value == "stopped" and res.ok
    assert res.pid is None                                 # nothing was killed
    assert life.owned_records("loraham-daemon") == []      # stale record cleaned up


@pytest.mark.needs_session
def test_wrong_start_time_fails_verification(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    rec = life.owned_records("loraham-daemon")[0]
    rec["starttime"] = str(int(rec["starttime"]) + 999)    # tamper: pid reused scenario
    ok, why = life.verify_owned(rec)
    assert not ok and "starttime" in why


@pytest.mark.wallclock("a real sleeping child in the controller's group; nothing is timed")
def test_controller_own_group_is_never_signalled(tmp_path, reaper):
    life = _life(tmp_path)
    # A child in the CONTROLLER's own session/group (no start_new_session).
    p = subprocess.Popen(["sleep", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    reaper.append(p)
    life.record_launch(STACK, COMP, p.pid, band="433")
    rec = life.owned_records("loraham-daemon")
    # Either there is no record (record_launch may still capture it) — if captured,
    # verification must refuse it as the controller's own group / not a leader.
    if rec:
        ok, why = life.verify_owned(rec[0])
        assert not ok and ("own group" in why or "session leader" in why)
    assert life._proc_alive(p.pid)


@pytest.mark.needs_session
def test_per_band_records_are_independent(tmp_path, reaper):
    life = _life(tmp_path)
    a, b = _leader(reaper), _leader(reaper)
    life.record_launch(STACK, COMP, a.pid, band="433")
    life.record_launch(STACK, COMP, b.pid, band="868")
    assert len(life.owned_records("loraham-daemon")) == 2
    assert len(life.owned_records("loraham-daemon", band="433")) == 1   # band-scoped
    assert len(life.owned_records("loraham-daemon", band="868")) == 1   # the other band, independent


@pytest.mark.needs_session
def test_record_is_restrictive_permissions(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    f = life.owned_records("loraham-daemon")[0]["_path"]
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"


# --- §6.1/§6.2/§6.4 ownership retention + PID-reuse-safe cleanup --------------

@pytest.mark.needs_session
def test_ceased_process_with_lingering_endpoint_retains_record(tmp_path, reaper, monkeypatch):
    # Process ceases on SIGTERM, but a ready=true endpoint still answers (even after the
    # bounded grace poll) -> the stop is ENDPOINT_STILL_PRESENT and the record is retained.
    from lhpc.core.model import Component, ComponentKind, EndpointSpec
    comp = Component(id="loraham-daemon", name="d", kind=ComponentKind.SERVICE,
                     readiness="endpoint",
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),))
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, comp, p.pid, band="433")
    # Genuinely-persistent endpoint (survives the grace) -> patch the grace-poll decision.
    monkeypatch.setattr(life, "_await_ready_endpoints_gone", lambda c, given=False: (False, ["127.0.0.1:9999"]))
    res = life.stop(comp)
    assert res.outcome.value == "endpoint_still_present" and not res.ok
    assert life.owned_records("loraham-daemon") != []      # evidence retained


def test_no_record_but_lingering_endpoint_is_not_already_stopped(tmp_path, monkeypatch):
    from lhpc.core.model import Component, ComponentKind, EndpointSpec
    comp = Component(id="x", name="x", kind=ComponentKind.SERVICE, readiness="endpoint",
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),))
    life = _life(tmp_path)
    monkeypatch.setattr(life, "_await_ready_endpoints_gone", lambda c, given=False: (False, ["127.0.0.1:9999"]))
    res = life.stop(comp)
    assert res.outcome.value == "endpoint_still_present" and not res.ok


@pytest.mark.needs_session
def test_lingering_endpoint_that_closes_within_grace_converges_to_stopped(tmp_path, reaper, monkeypatch):
    # THE meshcom-qemu case: the tracked wrapper (run.sh) ceases immediately while its
    # backgrounded child (qemu) takes a beat to close its 12323 listener. The endpoint is
    # present on the first check(s) then gone -> the bounded grace poll must converge to a
    # clean STOPPED (record cleared), NOT a spurious ENDPOINT_STILL_PRESENT.
    from lhpc.core.model import Component, ComponentKind, EndpointSpec
    comp = Component(id="loraham-daemon", name="d", kind=ComponentKind.SERVICE,
                     readiness="endpoint",
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),))
    life = _life(tmp_path)
    monkeypatch.setattr(life, "STOP_POLL_S", 0.01)         # keep the test fast
    p = _leader(reaper)
    life.record_launch(STACK, comp, p.pid, band="433")
    calls = {"n": 0}

    def _fake_gone(c, given=False):
        calls["n"] += 1
        return (calls["n"] >= 3, [] if calls["n"] >= 3 else ["127.0.0.1:9999"])

    monkeypatch.setattr(life, "_ready_endpoints_gone", _fake_gone)
    res = life.stop(comp)
    assert res.outcome.value == "stopped" and res.ok
    assert calls["n"] >= 3                                  # it actually POLLED past the first check
    assert life.owned_records("loraham-daemon") == []      # record cleared on the clean stop


def test_endpoint_grace_is_bounded(tmp_path, reaper, monkeypatch):
    # A genuinely-stuck endpoint must NOT poll forever — bounded by STOP_ENDPOINT_GRACE_S.
    from lhpc.core.model import Component, ComponentKind, EndpointSpec
    comp = Component(id="loraham-daemon", name="d", kind=ComponentKind.SERVICE,
                     readiness="endpoint",
                     endpoints=(EndpointSpec(kind="tcp", address="127.0.0.1:9999", ready=True),))
    life = _life(tmp_path)
    monkeypatch.setattr(life, "STOP_POLL_S", 0.01)
    monkeypatch.setattr(life, "STOP_ENDPOINT_GRACE_S", 0.05)
    p = _leader(reaper)
    life.record_launch(STACK, comp, p.pid, band="433")
    calls = {"n": 0}

    def _always_present(c, given=False):
        calls["n"] += 1
        return (False, ["127.0.0.1:9999"])

    monkeypatch.setattr(life, "_ready_endpoints_gone", _always_present)
    res = life.stop(comp)
    assert res.outcome.value == "endpoint_still_present" and not res.ok
    assert 2 <= calls["n"] <= 12                            # polled a few times, then gave up


def test_terminate_unobserved_refuses_on_identity_mismatch(tmp_path, reaper):
    # A reused PID (different start time than captured at launch) must NOT be signalled.
    life = _life(tmp_path)
    p = _leader(reaper)
    fake_launch_ident = {"starttime": 1, "pgid": p.pid, "sid": p.pid, "exec": "sleep", "argv_fp": ""}
    signalled = life._terminate_unobserved(p.pid, fake_launch_ident)   # start times differ
    assert signalled is False
    assert life._proc_alive(p.pid)                         # untouched


@pytest.mark.needs_session
def test_terminate_unobserved_signals_matching_identity(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    ident = life._proc_identity(p.pid)                     # real current identity
    signalled = life._terminate_unobserved(p.pid, ident)
    assert signalled is True
    assert not life._proc_alive(p.pid)


# --- ownership-record write is mandatory --------------------------------

def test_record_launch_symlink_leaf_rejected(tmp_path, reaper, monkeypatch):
    # The nonce'd filename makes a planted collision unguessable in practice; pin the nonce so
    # the safe-writer's symlink-leaf refusal stays directly enforced.
    import os
    from lhpc.core import lifecycle as _lm
    life = _life(tmp_path)
    p = _leader(reaper)
    owned = life._owned_dir(); owned.mkdir(parents=True)
    outside = tmp_path / "evil.json"; outside.write_text("{}")
    monkeypatch.setattr(_lm.secrets, "token_hex", lambda n=16: "ab" * n)
    os.symlink(outside, owned / f"loraham-daemon__433__{p.pid}__{'ab' * 16}.json")
    ok = life.record_launch(STACK, COMP, p.pid, band="433")
    assert ok is False                              # refused -> not owned
    assert outside.read_text() == "{}"              # link target untouched


def test_record_launch_write_failure_returns_false(tmp_path, reaper, monkeypatch):
    from lhpc.core import runtime_fs
    life = _life(tmp_path)
    p = _leader(reaper)
    monkeypatch.setattr(runtime_fs, "atomic_write",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert life.record_launch(STACK, COMP, p.pid, band="433") is False
    assert life.owned_records("loraham-daemon") == []   # nothing persisted


def test_start_fails_when_ownership_record_cannot_persist(tmp_path, monkeypatch):
    # A start whose ownership record can't be written must NOT report success — the
    # just-spawned session is cleaned up and the launch fails.
    from lhpc.core.lifecycle import Lifecycle
    import radios_fixture
    from lhpc.core import runtime_fs
    from lhpc.core.config import Config, OperatorConfig
    from lhpc.core.model import Component, ComponentKind, Stack
    cleaned = []
    life = Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()),
                     FakeSystem().system, spawn=lambda argv, log, cwd=None, env=None: radios_fixture.NO_PID)
    life.OBSERVE_TIMEOUT_S = 0.0
    monkeypatch.setattr(runtime_fs, "atomic_write",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(life, "_terminate_unobserved", lambda *a, **k: cleaned.append(a) or True)
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, run_argv=("true",))
    res = life.start(Stack(id="s", name="s", main="c"), comp)
    assert not res.ok                               # not reported started
    assert cleaned                                  # cleanup attempted


# --- truthful cleanup + complete-identity ownership ---------------------

def test_incomplete_identity_blocks_ownership(tmp_path, reaper, monkeypatch, fake_clock):
    _lifecycle_clock(monkeypatch, fake_clock)
    # An OBSERVED process whose /proc identity is incomplete must not be recorded.
    life = _life(tmp_path)
    p = _leader(reaper)
    monkeypatch.setattr(type(life), "_proc_identity",
                        staticmethod(lambda pid: {"pid": pid, "exec": "sleep"}))  # no starttime
    assert life.record_launch(STACK, COMP, p.pid, band="433") is False
    assert life.owned_records("loraham-daemon") == []


def test_terminate_unobserved_returns_false_when_still_alive(tmp_path, reaper, monkeypatch, fake_clock):
    # If the residual process does NOT cease, cleanup must report False (not a lie).
    life = _life(tmp_path)
    p = _leader(reaper)
    ident = life._proc_identity(p.pid)
    monkeypatch.setattr(type(life), "_proc_alive", staticmethod(lambda pid: True))  # never dies
    # patch killpg to a no-op so the real sleeper isn't actually signalled fast
    import os as _os
    monkeypatch.setattr(_os, "killpg", lambda *a: None)
    life.OBSERVE_POLL_S = 0.0
    t0 = fake_clock.monotonic()
    assert life._terminate_unobserved(p.pid, ident, sleep=fake_clock.sleep) is False   # its injected clock
    assert fake_clock.monotonic() - t0 >= 2.5                     # it waited out its whole bound first


def test_terminate_unobserved_true_when_gone(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    p.terminate(); p.wait()                        # already ceased
    assert life._terminate_unobserved(p.pid) is True


def test_record_launch_rejects_none_identity(tmp_path, reaper, monkeypatch):
    life = _life(tmp_path)
    p = _leader(reaper)
    monkeypatch.setattr(type(life), "_proc_identity", staticmethod(lambda pid: None))
    assert life.record_launch(STACK, COMP, p.pid, band="433") is False


def test_record_launch_rejects_empty_exec(tmp_path, reaper, monkeypatch, fake_clock):
    _lifecycle_clock(monkeypatch, fake_clock)
    life = _life(tmp_path)
    p = _leader(reaper)
    monkeypatch.setattr(type(life), "_proc_identity", staticmethod(
        lambda pid: {"starttime": 1, "pgid": pid, "sid": pid, "exec": "", "argv_fp": "ab"}))
    assert life.record_launch(STACK, COMP, p.pid, band="433") is False


# G1-ZB1 (DEC-W384bk): the leader of a thread group shows state Z after pthread_exit while a worker thread runs on
# (and may hold a radio); only a pid whose task list is the leader alone is dead (procident.pid_dead).
LEADER_Z = (
    "import ctypes, os, select, sys, threading\n"
    "def w():\n"
    "    while True:\n"
    "        st = open('/proc/self/stat').read()\n"
    "        if st[st.rindex(')') + 2] == 'Z':\n"
    "            break\n"
    "        select.select([], [], [], 0.01)\n"
    "    sys.stdout.write('leader-z\\n'); sys.stdout.flush()\n"
    "    select.select([], [], [], 60)\n"
    "threading.Thread(target=w).start()\n"
    "ctypes.CDLL(None).pthread_exit(None)\n")


def _read_line(stream, want: bytes, timeout: float = 10.0) -> None:
    """Read `want` from the child's stdout within a bounded number of 0.1 s waits (G1-DP1-RE N1): select, then os.read
    what is there; a partial line, EOF or running out of waits fails the test (the fixture's teardown still kills and
    reaps the child). No clock is read: the bound is the count of select timeouts."""
    got = b""
    for _ in range(int(timeout * 10)):
        if not select.select([stream], [], [], 0.1)[0]:
            continue
        chunk = os.read(stream.fileno(), 64)
        if not chunk:
            pytest.fail(f"the child closed its output before {want!r} (got {got!r})")
        got += chunk
        if got.endswith(b"\n"):
            assert got.strip() == want, got
            return
    pytest.fail(f"the child did not write {want!r} within {timeout} s (got {got!r})")


def test_g1_zb1_a_zombie_leader_with_a_live_thread_is_not_ceased(tmp_path, reaper):
    life = _life(tmp_path)
    p = subprocess.Popen([sys.executable, "-c", LEADER_Z], stdout=subprocess.PIPE, start_new_session=True)
    reaper.append(p)                                              # killed and reaped at teardown, also on a timeout
    _read_line(p.stdout, b"leader-z")                             # bounded (G1-DP1-RE N1): its leader is in state Z
    assert len(os.listdir(f"/proc/{p.pid}/task")) == 2
    assert life._proc_ceased(p.pid) is False                      # alive: a thread still runs
    assert life._terminate_unobserved(p.pid, None) is False       # the stop/verify path: cessation not proven


def test_g1_zb1_a_true_zombie_is_ceased(tmp_path):
    life = _life(tmp_path)
    z = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        os.waitid(os.P_PID, z.pid, os.WEXITED | os.WNOWAIT)        # exited, NOT reaped: a zombie
        assert os.listdir(f"/proc/{z.pid}/task") == [str(z.pid)]
        assert life._proc_ceased(z.pid) is True
    finally:
        z.wait()


def test_proc_ceased_transient_read_failure_is_not_cessation(tmp_path, reaper, monkeypatch):
    # /proc/<pid> still present but stat read raises a NON-ENOENT error -> not ceased.
    life = _life(tmp_path)
    p = _leader(reaper)
    import lhpc.core.lifecycle as L
    real_read = L.Path.read_text
    def flaky(self, *a, **k):
        if "/stat" in str(self):
            raise PermissionError("transient")
        return real_read(self, *a, **k)
    monkeypatch.setattr(L.Path, "read_text", flaky)
    assert life._proc_ceased(p.pid) is False     # transient failure != ceased


def test_empty_cmdline_argv_rejected_despite_nonempty_digest(tmp_path, reaper, monkeypatch, fake_clock):
    _lifecycle_clock(monkeypatch, fake_clock)
    import hashlib
    life = _life(tmp_path)
    p = _leader(reaper)
    # argv_fp is a valid SHA-256 of an EMPTY cmdline, but argv_len == 0 -> not ownable.
    monkeypatch.setattr(type(life), "_proc_identity", staticmethod(lambda pid: {
        "starttime": 1, "pgid": pid, "sid": pid, "exec": "sleep",
        "argv_fp": hashlib.sha256(b"").hexdigest(), "argv_len": 0}))
    assert life.record_launch(STACK, COMP, p.pid, band="433") is False


@pytest.mark.needs_session
def test_passed_identity_is_not_silently_resubstituted(tmp_path, reaper, monkeypatch):
    # When a complete identity is passed in, record_launch must use IT (not re-read a
    # weaker one). Make a re-read return None; the passed complete identity still records.
    life = _life(tmp_path)
    p = _leader(reaper)
    good = life._proc_identity(p.pid)
    assert life._identity_complete(good)
    monkeypatch.setattr(type(life), "_proc_identity", staticmethod(lambda pid: None))
    assert life.record_launch(STACK, COMP, p.pid, band="433", ident=good) is True


# --- stop truth: transient /proc, confirmed reuse, removal failure --------

@pytest.mark.needs_session
def test_transient_proc_error_during_stop_retains_record(tmp_path, reaper, monkeypatch):
    from lhpc.core.outcomes import Outcome
    import lhpc.core.lifecycle as L
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    # Make every /proc/<pid>/stat read raise a NON-ENOENT (transient) error.
    real_read = L.Path.read_text
    def flaky(self, *a, **k):
        if f"/proc/{p.pid}/stat" in str(self):
            raise PermissionError("transient")
        return real_read(self, *a, **k)
    monkeypatch.setattr(L.Path, "read_text", flaky)
    res = life.stop(COMP)
    assert res.outcome == Outcome.UNVERIFIED
    assert life.owned_records("loraham-daemon")             # record RETAINED as evidence


@pytest.mark.needs_session
def test_confirmed_pid_reuse_proves_cessation_without_signalling(tmp_path, reaper):
    # A record whose starttime no longer matches the live pid -> the original ceased
    # (PID reused). verify_owned must refuse to signal; _original_ceased proves cessation.
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    rec = life.owned_records("loraham-daemon")[0]
    rec = dict(rec); rec["starttime"] = str(int(rec["starttime"]) + 999999)
    assert life.verify_owned(rec)[0] is False               # identity mismatch -> no signal
    assert life._original_ceased(rec) is True               # reuse proves original gone


@pytest.mark.needs_session
def test_record_removal_failure_is_typed_unverified(tmp_path, reaper, monkeypatch):
    from lhpc.core.outcomes import Outcome
    life = _life(tmp_path)
    p = _leader(reaper)
    life.record_launch(STACK, COMP, p.pid, band="433")
    p.terminate(); p.wait()                                  # process ceases cleanly
    monkeypatch.setattr(type(life), "_remove_record", lambda self, rec: False)
    res = life.stop(COMP)
    assert res.outcome == Outcome.UNVERIFIED                 # ceased but record not removed
    assert life.owned_records("loraham-daemon")             # evidence retained


# --- no signal without a COMPLETE captured launch identity --------------

def test_terminate_refuses_without_complete_identity(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    assert life._terminate_unobserved(p.pid, None) is False        # no identity -> no signal
    assert life._proc_alive(p.pid)                                  # NOT signalled
    assert life._terminate_unobserved(p.pid, {"starttime": 1}) is False   # partial -> no signal
    assert life._proc_alive(p.pid)


def test_terminate_refuses_on_identity_mismatch(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    ident = life._capture_identity(p.pid)
    # A changed START TIME / pgid / sid means it is NOT our process -> never signal.
    for field, val in (("starttime", 999999999), ("pgid", 424242), ("sid", 424242)):
        bad = dict(ident); bad[field] = val
        assert life._terminate_unobserved(p.pid, bad) is False
        assert life._proc_alive(p.pid)


@pytest.mark.needs_session
def test_terminate_tolerates_exec_argv_change(tmp_path, reaper):
    # A legitimate later exec (e.g. env -> bash) changes exec/argv but NOT start time, so the
    # process is still safely cleanable (matches the accepted stable-identity ownership model).
    life = _life(tmp_path)
    p = _leader(reaper)
    ident = life._capture_identity(p.pid)
    bad = dict(ident); bad["exec"] = "env"; bad["argv_fp"] = "deadbeef"
    assert life._terminate_unobserved(p.pid, bad) is True          # exec change tolerated -> cleaned
    assert not life._proc_alive(p.pid)


@pytest.mark.needs_session
def test_terminate_signals_and_verifies_with_complete_identity(tmp_path, reaper):
    life = _life(tmp_path)
    p = _leader(reaper)
    ident = life._capture_identity(p.pid)
    assert life._identity_complete(ident)
    assert life._terminate_unobserved(p.pid, ident) is True        # complete -> signalled + ceased
    assert not life._proc_alive(p.pid)


# --- shebang-wrapper launches are owned (interpreter-prefix in /proc cmdline) -------

def test_argv_confirms_exact_suffix_and_mismatch():
    # Direct binary: observed argv equals intended exactly.
    direct = b"qemu-system-xtensa\x00-nographic\x00"
    assert Lifecycle._argv_confirms(direct, ["qemu-system-xtensa", "-nographic"])
    # Shebang script: kernel prepends the interpreter -> intended is a trailing SUFFIX.
    wrapped = b"/bin/sh\x00scripts/run.sh\x00--env\x00qemu-headless-extradio-gpsd\x00"
    assert Lifecycle._argv_confirms(
        wrapped, ["scripts/run.sh", "--env", "qemu-headless-extradio-gpsd"])
    # An unrelated process whose argv does not END with the intended tokens is rejected.
    assert not Lifecycle._argv_confirms(b"/bin/sh\x00other.sh\x00", ["scripts/run.sh"])
    # A prefix-only overlap (intended is not a contiguous suffix) is rejected.
    assert not Lifecycle._argv_confirms(b"scripts/run.sh\x00--env\x00x\x00", ["scripts/run.sh"])
    assert not Lifecycle._argv_confirms(b"sh\x00run.sh\x00", [])   # empty intended never confirms


@pytest.mark.needs_session
def test_start_records_ownership_for_shebang_wrapper(tmp_path, reaper):
    # A run command that is a shebang SCRIPT which forks a child and waits (exactly the
    # meshcom-qemu `run.sh` shape) must still be OWNED: the launched pid is the
    # interpreter, whose /proc cmdline is `<interp> <script> <args>` — intended argv as a
    # suffix. Regression: this previously timed out unowned -> UNVERIFIED.
    from lhpc.core.config import Config, OperatorConfig
    from lhpc.core.model import Component, ComponentKind, Stack
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\nsleep 30 &\nwait\n")
    os.chmod(script, 0o755)
    life = Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()),
                     FakeSystem().system)        # real _real_spawn (real Popen)
    comp = Component(id="meshcom-qemu", name="q", kind=ComponentKind.SERVICE,
                     run_argv=(str(script),))
    res = life.start(Stack(id="meshcom", name="m", main="meshcom-qemu"), comp)
    try:
        assert res.ok                            # launch is OWNED, not UNVERIFIED
        recs = life.owned_records("meshcom-qemu")
        assert recs and recs[0]["exec"] in ("sh", "dash", "bash")   # the interpreter pid
    finally:
        for rec in life.owned_records("meshcom-qemu"):
            try:
                os.killpg(rec["pgid"], signal.SIGKILL)   # reap wrapper + its child
            except OSError:
                pass


# --- 3.1: observed identity changes between spawn and marker persistence -------

@pytest.mark.wallclock("a real sleeping child is the spawned process; nothing is timed")
def test_reused_pid_between_spawn_and_persist_is_not_owned(tmp_path, reaper):
    # The launch identity is captured at spawn; if the SAME pid presents a different
    # start time when we go to record (i.e. it exited and was reused), ownership must
    # NOT be persisted — the start is reported unverified, not owned.
    from lhpc.core.config import Config, OperatorConfig
    from lhpc.core.model import Component, ComponentKind, Stack
    p = _leader(reaper)                                   # a real detached 'sleep'
    life = Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()),
                     FakeSystem().system, spawn=lambda argv, log, cwd=None, env=None: p.pid)
    life.OBSERVE_TIMEOUT_S = 1.0
    life.OBSERVE_POLL_S = 0.02
    real_capture = life._capture_identity
    calls = {"n": 0}
    def capture(pid):
        calls["n"] += 1
        ident = real_capture(pid)
        # First capture = the launch identity; a LATER capture reports a different
        # start time (simulating a PID reused by a new process before we persist).
        if ident and calls["n"] >= 2:
            ident = dict(ident); ident["starttime"] = int(ident["starttime"]) + 9999
        return ident
    life._capture_identity = capture
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, run_argv=("sleep", "30"))
    status = life._observe_and_record(Stack(id="s", name="s", main="c"), comp, p.pid, "", ["sleep", "30"])
    assert status == "unverified"                        # reused pid -> not owned
    assert life.owned_records("c") == []                 # nothing persisted


# --- 3.2: a spawned job that cannot be marker-tracked is terminated, not orphaned --

@pytest.mark.needs_session
def test_untracked_job_spawn_is_terminated_not_orphaned(tmp_path, reaper, monkeypatch):
    from lhpc.core.services import ControllerService
    from lhpc.core import jobs, runtime_fs
    from lhpc.core.probes.backends import FakeSystem
    p = _leader(reaper)                                   # a real detached session leader
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    life = svc._lifecycle()
    # Marker persistence fails after the process is already spawned.
    monkeypatch.setattr(runtime_fs, "write_marker",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    outcome, err = svc._track_or_terminate(life, "build-x", p.pid, "x", "build")
    assert outcome is jobs.TrackOutcome.TERMINATED and "was stopped" in err, err
    assert "could not be tracked" in err, err
    _ended_within(p.pid)
    assert not life._proc_alive(p.pid)                   # the untracked process was killed
    assert svc.active_jobs() == []                        # and never recorded as a job


@pytest.mark.needs_session
def test_stop_drops_reused_pid_record_without_signalling(tmp_path, reaper):
    # The reported bug's safety case: a record whose pid is ALIVE but is a REUSED pid
    # (recorded start time differs from the live process) is STALE. Stop must DROP it,
    # NEVER signal the unrelated live process, and converge to STOPPED — not loop forever
    # as "unverified — ownership retained".
    import json
    from pathlib import Path
    life = _life(tmp_path)
    p = _leader(reaper)                              # an unrelated live session leader
    life.record_launch(STACK, COMP, p.pid, band="433")
    rec_path = Path(life.owned_records("loraham-daemon")[0]["_path"])
    data = json.loads(rec_path.read_text())
    data["starttime"] = int(data["starttime"]) + 999999   # simulate pid reuse
    rec_path.write_text(json.dumps(data))
    res = life.stop(COMP)
    assert res.outcome.value == "stopped" and res.ok
    assert life._proc_alive(p.pid)                  # the unrelated live process was NOT killed
    assert life.owned_records("loraham-daemon") == []     # stale record dropped


# --- #3: job markers use FULL identity + descriptor-safe enumeration ----------

def _svc_rt(tmp_path):
    from lhpc.core.services import ControllerService
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _own_marker(name, skew=0):
    """A job marker for OUR live pid, its start time off by `skew`."""
    from lhpc.core import procident
    ident = procident.proc_identity(os.getpid())
    return (f'pid = {os.getpid()}\n'
            f'starttime = {int(ident["starttime"]) + skew}\n'
            f'pgid = {ident["pgid"]}\nsid = {ident["sid"]}\n'
            f'exec = "{ident["exec"]}"\nargv_fp = "{ident["argv_fp"]}"\nargv_len = {ident["argv_len"]}\n'
            f'log = "{name}"\n')


def _write_reused_pid_marker(svc, name):
    # OUR live pid with a TAMPERED start time -> simulates PID reuse
    # (the recorded process is gone; this pid now belongs to us/an unrelated process).
    d = jobs.jobs_dir(svc._paths); d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.job").write_text(_own_marker(name, skew=999999))


def test_log_running_rejects_reused_pid_marker(tmp_path):
    svc = _svc_rt(tmp_path)
    _write_reused_pid_marker(svc, "build-x")
    assert svc.log_running("x", job="build-x") is False    # identity mismatch, not bare pid


def test_active_jobs_rejects_reused_pid_marker(tmp_path):
    svc = _svc_rt(tmp_path)
    _write_reused_pid_marker(svc, "build-x")
    assert svc.active_jobs() == []                          # reused-pid marker not "active"


def test_active_jobs_symlinked_jobs_dir_fails_closed(tmp_path):
    svc = _svc_rt(tmp_path)
    svc._paths.under("state").mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "evil-jobs"; outside.mkdir()
    (outside / "build-x.job").write_text(_own_marker("build-x"))
    d = jobs.jobs_dir(svc._paths)
    os.symlink(outside, d)                                  # jobs dir is a symlink out
    assert svc.active_jobs() == []                          # unsafe dir -> no trusted jobs
    d.unlink()
    outside.rename(d)
    assert len(svc.active_jobs()) == 1                      # the same marker in a real jobs dir is an active job


def test_prune_logs_never_follows_symlinked_log(tmp_path):
    svc = _svc_rt(tmp_path)
    logs = svc._paths.under("logs"); logs.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "victim.log"; outside.write_text("KEEP")
    os.symlink(outside, logs / "evil.log")                 # symlinked log leaf
    svc.prune_logs()
    assert outside.read_text() == "KEEP"                    # never pruned through the symlink
    assert (logs / "evil.log").is_symlink()                # the symlink itself is left as-is


# --- #3: ONE shared identity-completeness rule for ownership + job markers -----

def test_identity_complete_predicate():
    from lhpc.core import procident
    ok = {"starttime": 123, "pgid": 5, "sid": 5, "exec": "app", "argv_fp": "ab", "argv_len": 10}
    assert procident.identity_complete(ok)
    assert not procident.identity_complete(None)
    assert not procident.identity_complete({**ok, "starttime": -1})    # sentinel
    assert not procident.identity_complete({**ok, "pgid": 0})          # non-positive
    assert not procident.identity_complete({**ok, "argv_len": 0})      # empty argv
    assert not procident.identity_complete({**ok, "exec": ""})         # blank exec
    assert not procident.identity_complete({k: v for k, v in ok.items() if k != "argv_len"})


def test_lifecycle_and_jobs_share_completeness_rule():
    from lhpc.core import procident
    assert Lifecycle._identity_complete is procident.identity_complete


def test_write_job_marker_refuses_incomplete_identity(tmp_path):
    svc = _svc_rt(tmp_path)
    bad = {"starttime": -1, "pgid": 1, "sid": 1, "exec": "x", "argv_fp": "a", "argv_len": 5}
    assert jobs.write_job_marker(svc._paths, "build-x", 12345, "x", "build", ident=bad) is False
    assert svc.active_jobs() == []                       # nothing persisted


def test_write_job_marker_refuses_empty_argv(tmp_path):
    svc = _svc_rt(tmp_path)
    bad = {"starttime": 100, "pgid": 1, "sid": 1, "exec": "x", "argv_fp": "a", "argv_len": 0}
    assert jobs.write_job_marker(svc._paths, "build-x", 12345, "x", "build", ident=bad) is False


def test_incomplete_marker_never_reported_active(tmp_path):
    from lhpc.core import procident
    svc = _svc_rt(tmp_path)
    d = jobs.jobs_dir(svc._paths); d.mkdir(parents=True, exist_ok=True)
    ident = procident.proc_identity(os.getpid())         # a LIVE pid, but marker omits argv_len
    body = (f'pid = {os.getpid()}\nstarttime = {ident["starttime"]}\n'
            f'pgid = {ident["pgid"]}\nsid = {ident["sid"]}\n'
            f'exec = "{ident["exec"]}"\nargv_fp = "{ident["argv_fp"]}"\nlog = "build-x"\n')
    (d / "build-x.job").write_text(body)
    assert svc.active_jobs() == []                        # incomplete record -> not active
    assert svc.log_running("x", job="build-x") is False


def test_symlinked_marker_leaf_not_active_and_no_crash(tmp_path):
    svc = _svc_rt(tmp_path)
    d = jobs.jobs_dir(svc._paths); d.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "evil.job"; outside.write_text('pid = 1\n')
    os.symlink(outside, d / "build-x.job")               # symlinked marker leaf
    assert svc.active_jobs() == []                        # skipped, never followed, no crash
    assert (d / "build-x.job").is_symlink()              # evidence retained


@pytest.mark.needs_session
def test_identity_tolerates_exec_change_same_starttime():
    # A process that exec's after launch (e.g. `#!/usr/bin/env bash`: env -> bash) changes its
    # exec/argv but NOT its start time. Ownership must still match (start time is reuse-proof);
    # requiring exec/argv wrongly disowned MeshCom's run.sh and blocked its stop.
    import os
    from lhpc.core import procident
    live = procident.proc_identity(os.getpid())
    assert live is not None
    rec = dict(live); rec["exec"] = "env"; rec["argv_fp"] = "0" * 64; rec["argv_len"] = 1
    assert procident.identity_matches(rec, os.getpid()) is True          # exec changed, same proc
    reused = dict(live); reused["starttime"] = int(live["starttime"]) + 7
    assert procident.identity_matches(reused, os.getpid()) is False       # different start = reuse


def test_wait_ceased_honours_the_components_stop_timeout(tmp_path, monkeypatch):
    """A component's `stop_timeout` is the cessation budget on its stop; 0 means the lifecycle
    default (STOP_WAIT_S). Measured as the time waited (an injected sleep that only adds up what
    it is asked to sleep) against a process that never ceases."""
    from lhpc.core.model import Component, ComponentKind
    life = _life(tmp_path)
    monkeypatch.setattr(life, "STOP_POLL_S", 0.01)
    monkeypatch.setattr(life, "STOP_WAIT_S", 0.05)
    monkeypatch.setattr(life, "_original_ceased", lambda rec: False)
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", slept.append)

    def waited(timeout=None):
        slept.clear()
        args = () if timeout is None else (timeout,)
        assert life._wait_ceased({"pid": 1}, *args) is False
        return sum(slept)
    # the budget, give or take the one poll that may cross it
    assert 0.05 - 1e-9 <= waited() <= 0.05 + 0.01 + 1e-9         # the default
    assert 0.3 - 1e-9 <= waited(0.3) <= 0.3 + 0.01 + 1e-9         # the component's own budget
    assert 0.05 - 1e-9 <= waited(0.0) <= 0.05 + 0.01 + 1e-9       # 0 = the default
    # and the stop path passes the component's value through
    comp = Component(id="loraham-daemon", name="d", kind=ComponentKind.SERVICE,
                     readiness="process", stop_timeout=0.3)
    seen = {}

    def spy(rec, timeout=0.0, *a, **k):
        seen["timeout"] = timeout
        return True
    monkeypatch.setattr(life, "_wait_ceased", spy)
    monkeypatch.setattr(life, "verify_owned", lambda rec, *a, **k: (True, ""))
    monkeypatch.setattr(life, "_remove_record", lambda rec, *a, **k: True)
    monkeypatch.setattr(life, "_await_ready_endpoints_gone", lambda c, *a, **k: (True, []))
    monkeypatch.setattr(life, "owned_records", lambda cid, *a, **k: [
        {"pid": 424242, "pgid": 424242, "sid": 424242, "start_time": 1, "band": "", "comp": cid}])
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)
    life.stop(comp)
    assert seen["timeout"] == 0.3


_FAILED_START_MANIFEST = (
    '[[stack]]\nid = "s"\nname = "s"\nmain = "b"\n'
    '[[stack.component]]\nid = "a"\nname = "a"\nkind = "service"\nrun_argv = ["sleep", "60"]\n'
    'readiness = "process"\nstart_order = 0\n'
    '[[stack.component]]\nid = "b"\nname = "b"\nkind = "service"\nrun_argv = ["sleep", "60"]\n'
    'readiness = "endpoint"\nstart_order = 1\n'
    '[[stack.component.endpoint]]\nkind = "path"\naddress = "state/never"\nready = true\n'
    'role = "provider"\ndescription = "never appears"\n')


@pytest.mark.needs_session
def test_a_failed_start_leaves_nothing_of_the_stack_running(tmp_path):
    """Real box (meshcore): a failed `stack start` left the daemon running. `a` starts and
    verifies; `b`'s ready endpoint never appears, so the start fails — and must not leave `a`
    up."""
    from lhpc.core.probes import RealSystem
    from lhpc.core.services import ControllerService
    manifest = tmp_path / "m.toml"
    manifest.write_text(_FAILED_START_MANIFEST)
    svc = ControllerService(manifest_path=manifest, system=RealSystem(),
                            paths=Paths(runtime_root=tmp_path / "rt"))
    try:
        res = svc.start("s", apply=True)
        assert not res.ok
        owned = tmp_path / "rt" / "state" / "owned"
        assert not owned.exists() or list(owned.iterdir()) == []
    finally:
        assert svc.stop("s", apply=True).ok


_DAEMON_FAILED_START_MANIFEST = (
    '[[stack]]\nid = "daemon"\nname = "d"\nmain = "loraham-daemon"\n'
    '[[stack.component]]\nid = "loraham-daemon"\nname = "d"\nkind = "service"\n'
    'run_argv = ["sleep", "60"]\nreadiness = "process"\n'
    + _FAILED_START_MANIFEST.replace('readiness = "endpoint"',
                                     'readiness = "endpoint"\ndepends_on = ["loraham-daemon"]'))


def _daemon_failed_start(tmp_path, monkeypatch, daemon_up_before: bool, a_argv=None):
    """`s` over a daemon: `a` verifies, `b` never does. The daemon's ensure is the one stub
    (with the real signature): for a band not yet served it launches the daemon through the
    real lifecycle, as `_ensure_daemon` does, so ownership and stop are the real ones."""
    from lhpc.core.probes import RealSystem
    from lhpc.core.services import ControllerService
    manifest = tmp_path / "m.toml"
    text = _DAEMON_FAILED_START_MANIFEST
    if a_argv:
        text = text.replace('id = "a"\nname = "a"\nkind = "service"\nrun_argv = ["sleep", "60"]',
                            f'id = "a"\nname = "a"\nkind = "service"\nrun_argv = {a_argv}')
    manifest.write_text(text)
    svc = ControllerService(manifest_path=manifest, system=RealSystem(),
                            paths=Paths(runtime_root=tmp_path / "rt"))
    daemon = svc.stack("daemon")

    def ensure(self, life, stack, comp, running, radio, start_sid, *,
               requested_target="", start_scope="", rid=""):
        if not life.owned_records(comp.id, rid=rid or None):         # one daemon per radio, as the real ensure
            assert life.start(stack, comp, {}, band="433", inst=commands.Instance(rid) if rid else None).ok
        return ["  [ok] start daemon --radio 433"], True, ""
    # Stubs the collaborator, the daemon: its ensure starts a sleeper in its place.
    monkeypatch.setattr(type(svc), "_ensure_daemon", ensure)
    if daemon_up_before:                                             # the band's one radio, r1, already served
        assert svc._lifecycle().start(daemon, daemon.main_component, {}, band="433", inst=commands.Instance("r1")).ok
    return svc


def _owned_ids(svc):
    return sorted(r["component"] for r in svc._lifecycle().owned_inventory()[0])


@pytest.mark.needs_session
@pytest.mark.parametrize("daemon_up_before", [False, True])
def test_a_failed_start_stops_the_daemon_only_if_it_launched_it(tmp_path, monkeypatch,
                                                                daemon_up_before):
    """The daemon instance a failed start launched is stopped again with the rest; a daemon that
    already served the band before the start is left as it was (finding 64: on a real box a failed
    `stack start meshcore` left the daemon running)."""
    svc = _daemon_failed_start(tmp_path, monkeypatch, daemon_up_before)
    try:
        res = svc.start("s", apply=True)
        assert not res.ok
        assert _owned_ids(svc) == (["loraham-daemon"] if daemon_up_before else [])
        rows = {(r.component, r.action): r.outcome.value for r in res.results}
        assert rows[("a", "start")] == "stopped"            # its start row reads the roll-back
        assert (("loraham-daemon", "stop") in rows) is not daemon_up_before
    finally:
        svc.stop("s", apply=True)
        svc.stop("daemon", apply=True)


@pytest.mark.needs_session
@pytest.mark.wallclock("a real sleeping child is the owned process; nothing is timed")
def test_a_failed_start_on_one_radio_stops_only_the_daemon_it_launched(tmp_path, monkeypatch):
    """Two radios on 433 (r1, r2); r1's daemon and a@r1 run (`a` has no per-radio state here: the start reads it as
    already running). A start of `s@r2` launches r2's daemon, then fails on b (its ready endpoint never appears): its
    roll-back reads r2's records only and stops r2's daemon; r1's daemon and a@r1 keep running."""
    import radios_fixture
    from lhpc.core import instances
    radios_fixture.write(tmp_path / "rt", (radios_fixture.R1, radios_fixture.R2))
    svc = _daemon_failed_start(tmp_path, monkeypatch, False)
    life = svc._lifecycle()
    daemon, s = svc.stack("daemon"), svc.stack("s")
    assert life.start(daemon, daemon.main_component, {}, band="433", inst=commands.Instance("r1")).ok
    assert life.start(s, s.component("a"), {}, band="433", inst=commands.Instance("r1")).ok

    def live(cid):
        return sorted(r.get("rid", "") for r in life.owned_records(cid) if life.verify_owned(r)[0])
    try:
        target, r2 = instances.parse_target(svc, "s@r2", "start")[:2]
        res = svc.start(target, apply=True, inst=r2)
        stop = next(r for r in res.results if (r.component, r.action) == ("loraham-daemon", "stop"))
        # red-before (fd1f4194): BLOCKED "a still running" (a@r1's record kept r2's daemon up); with only that
        # check scoped, the band-wide daemon stop leaves no daemon at all
        assert (res.ok, stop.outcome.value, live("loraham-daemon"), live("a")) == (False, "stopped", ["r1"], ["r1"]), \
            res.details
    finally:
        for rec in life.owned_inventory()[0]:
            life.stop(svc.stack("daemon" if rec["component"] == "loraham-daemon" else "s").component(rec["component"]))


@pytest.mark.needs_session
@pytest.mark.wallclock("a real TERM-ignoring child outlives the roll-back's real 0.5 s stop wait")
def test_a_failed_start_names_what_it_could_not_stop(tmp_path, monkeypatch):
    """When a component this start launched does not cease on the roll-back's SIGTERM, the
    result names it with its typed stop outcome, and the daemon this start launched stays up
    under it — named, with the reason — rather than being stopped beneath a live client."""
    from lhpc.core import procident
    svc = _daemon_failed_start(tmp_path, monkeypatch, False,
                               a_argv='["sh", "-c", "trap \\"\\" TERM; sleep 60"]')
    monkeypatch.setattr(Lifecycle, "STOP_WAIT_S", 0.5)
    try:
        res = svc.start("s", apply=True)
        assert not res.ok
        rows = {(r.component, r.action): r for r in res.results}
        assert rows[("a", "start")].outcome.value == "still_running"
        kept = rows[("loraham-daemon", "stop")]
        assert kept.outcome.value == "blocked"
        # The kept band and the component that holds it are what the operator acts on.
        assert (kept.summary.startswith("433 MHz instance")  # rule-10: no typed reason in this result; the sentence's lead names the refusal
                and "a is not verified stopped" in kept.summary), kept.summary
        assert _owned_ids(svc) == ["a", "loraham-daemon"]
    finally:
        for rec in svc._lifecycle().owned_inventory()[0]:
            if procident.identity_matches(rec, rec["pid"]):
                os.killpg(rec["pgid"], signal.SIGKILL)


@pytest.mark.needs_session
def test_a_rolled_back_start_keeps_the_operators_stop_intent(tmp_path):
    """A start that brought nothing of its stack up (everything it launched was stopped again)
    must not erase the operator's standing stop intent — like a refused start."""
    from lhpc.core.probes import RealSystem
    from lhpc.core.services import ControllerService
    manifest = tmp_path / "m.toml"
    manifest.write_text(_FAILED_START_MANIFEST)
    svc = ControllerService(manifest_path=manifest, system=RealSystem(),
                            paths=Paths(runtime_root=tmp_path / "rt"))
    svc._write_stop_intent(["s"])
    try:
        assert not svc.start("s", apply=True).ok
        assert svc._stop_intent_stacks() == {"s"}
    finally:
        svc.stop("s", apply=True)


def test_the_daemon_band_held_for_a_client_names_why_it_is_up(tmp_path):
    """The daemon band this start launched is kept while a run-order component still holds an
    ownership record. The reason names each one by what THIS start did: one it rolled back and
    that did not cease is "not verified stopped"; one that was already running before the start
    (ALREADY_HEALTHY, never asked to stop) is "still running (not started by this call)"."""
    import types
    from lhpc.core.outcomes import CompResult, Outcome
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = lambda cid: types.SimpleNamespace(id=cid)
    order = [(types.SimpleNamespace(id="s"), comp(c)) for c in ("loraham-daemon", "web", "ui", "node")]

    # A lifecycle stand-in, and why: it decides which run-order components still hold an
    # ownership record after the roll-back (here `web`, which ran before the start, and `ui`, whose
    # stop did not cease), which a real start cannot arrange on demand.
    class Life:
        stopped = []

        def stop(self, c, band=""):
            self.stopped.append(c.id)
            return CompResult(component=c.id, action="stop", outcome=Outcome.STILL_RUNNING,
                              summary="did not cease")

        def owned_records(self, cid, rid=None):
            return [{"component": cid}] if cid in ("web", "ui") else []
    results = [CompResult(component="loraham-daemon", action="start", outcome=Outcome.VERIFIED),
               CompResult(component="web", action="start", outcome=Outcome.ALREADY_HEALTHY),
               CompResult(component="ui", action="start", outcome=Outcome.VERIFIED),
               CompResult(component="node", action="start", outcome=Outcome.UNVERIFIED)]
    life = Life()
    svc._roll_back_start(life, order, results, "", {"433"})
    assert life.stopped == ["ui"]                       # never the one that ran before
    kept = [r for r in results if r.action == "stop"]
    assert [(r.component, r.outcome) for r in kept] == [("loraham-daemon", Outcome.BLOCKED)]
    # The band and both holders are named (how each is classified is the pure
    # `residual_reason`'s, owned by test_start_plan.py).
    assert kept[0].summary.startswith("433 MHz instance"), kept[0].summary  # rule-10: no typed reason in this result; the sentence's lead names the refusal
    assert "ui is not verified stopped" in kept[0].summary and "web still running" in kept[0].summary


def test_a_launch_whose_own_cleanup_did_not_cease_is_named_as_started_by_this_call(tmp_path):
    """A component THIS start launched that failed verification, and whose immediate cleanup
    did not cease (UNVERIFIED, ownership retained), is not rolled back again — but it was
    started by this call: the daemon band kept for it names it "not verified stopped", never
    "not started by this call" (that is only for the one that was already running)."""
    import types
    from lhpc.core.outcomes import CompResult, Outcome
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    order = [(types.SimpleNamespace(id="s"), types.SimpleNamespace(id=c)) for c in ("loraham-daemon", "web", "node")]

    # A lifecycle stand-in, and why: it keeps an ownership record for `web` (running before the
    # start) and `node` (its cleanup did not cease), which a real start cannot arrange on demand.
    class Life:
        stopped = []

        def stop(self, c, band=""):
            self.stopped.append(c.id)
            return CompResult(component=c.id, action="stop", outcome=Outcome.STOPPED)

        def owned_records(self, cid, rid=None):
            return [{"component": cid}] if cid in ("web", "node") else []
    results = [CompResult(component="loraham-daemon", action="start", outcome=Outcome.VERIFIED),
               CompResult(component="web", action="start", outcome=Outcome.ALREADY_HEALTHY),
               CompResult(component="node", action="start", outcome=Outcome.UNVERIFIED,
                          summary="ready endpoint(s) never came up; cleanup: cessation NOT "
                                  "verified — ownership retained")]
    life = Life()
    svc._roll_back_start(life, order, results, "", {"433"})
    assert life.stopped == []
    kept = [r for r in results if r.action == "stop"]
    assert [(r.component, r.outcome) for r in kept] == [("loraham-daemon", Outcome.BLOCKED)]
    assert "node is not verified stopped" in kept[0].summary, kept[0].summary
    assert "web still running (not started by this call)" in kept[0].summary, kept[0].summary


def _radio_comp(cid, order, extra=""):
    """One service of stack `s` whose process names its instance by an argv token pair, as the shipped stacks do
    (manifest.example.toml `instance_arg`), so r1's and r2's processes are told apart."""
    return (f'[[stack.component]]\nid = "{cid}"\nname = "{cid}"\nkind = "service"\nband = "433"\n'
            f'run_argv = ["python3", "-c", "import time; time.sleep(60)", "--inst", "{{runtime}}/state/{{instance_dir}}{cid}"]\n'  # wallclock: a real sleeping child, ended by the test's cleanup
            f'start_order = {order}\n{extra}'
            f'[stack.component.process]\nexec_name = "python3"\n'
            f'instance_arg = ["--inst", "{{runtime}}/state/{{instance_dir}}{cid}"]\n')


_ROLLBACK_MANIFEST = ('[[stack]]\nid = "s"\nname = "s"\nmain = "b"\n'
                      + _radio_comp("a", 0, 'readiness = "process"\n')
                      + _radio_comp("b", 1, 'readiness = "endpoint"\n')
                      + '[[stack.component.endpoint]]\nkind = "path"\naddress = "state/never"\nready = true\n'
                        'role = "provider"\ndescription = "never appears"\n')


@pytest.mark.needs_session
@pytest.mark.wallclock("a real sleeping child is the owned process; nothing is timed")
def test_a_failed_start_on_one_radio_leaves_the_other_radios_instance_running(tmp_path):
    """intended: two radios on 433 (r1, r2); `a@r1` runs. A start of `s@r2` launches a@r2, then fails on b (its
    ready endpoint never appears) and rolls back what IT launched: a@r2 only; a@r1 keeps running and owned.
    red on b8da243c: the roll-back stopped `a` on the whole band, a@r1 too."""
    import radios_fixture
    from lhpc.core import instances
    from lhpc.core.probes import RealSystem
    from lhpc.core.services import ControllerService
    root = tmp_path / "rt"
    radios_fixture.write(root, (radios_fixture.R1, radios_fixture.R2))
    manifest = tmp_path / "m.toml"
    manifest.write_text(_ROLLBACK_MANIFEST)
    svc = ControllerService(manifest_path=manifest, system=RealSystem(), paths=Paths(runtime_root=root))

    def rids():
        life = svc._lifecycle()
        return sorted(r.get("rid", "") for r in life.owned_records("a") if life.verify_owned(r)[0])
    try:
        target, r1 = instances.parse_target(svc, "a@r1", "start")[:2]
        up = svc.start(target, apply=True, inst=r1)
        assert up.ok and rids() == ["r1"], (up.summary, up.details)
        target, r2 = instances.parse_target(svc, "s@r2", "start")[:2]
        res = svc.start(target, apply=True, inst=r2)
        rows = {(r.component, r.action): r.outcome.value for r in res.results}
        assert not res.ok and rows[("a", "start")] == "stopped", (rows, res.details)   # a@r2 launched, rolled back
        assert rids() == ["r1"], res.details
    finally:
        for rec in svc._lifecycle().owned_inventory()[0]:
            svc._lifecycle().stop(svc.stack("s").component(rec["component"]))


_CLEANUP_MANIFEST = (
    '[[stack]]\nid = "s"\nname = "s"\nmain = "b"\n'
    '[[stack.component]]\nid = "b"\nname = "b"\nkind = "service"\nband = "433"\n'
    'run_argv = ["python3", "-c", "import time; time.sleep(60)", "--inst", "{runtime}/state/{instance_dir}b"]\n'  # wallclock: a real sleeping child, ended by the test's cleanup
    'readiness = "endpoint"\n'
    '[stack.component.process]\nexec_name = "python3"\n'
    'instance_arg = ["--inst", "{runtime}/state/{instance_dir}b"]\n'
    '[[stack.component.endpoint]]\nkind = "tcp"\naddress = "127.0.0.1:{port:4403}"\nready = true\n'
    'role = "provider"\ndescription = "its API port"\n')


@pytest.mark.needs_session
@pytest.mark.wallclock("a real sleeping child is the owned process; nothing is timed")
def test_a_failed_start_on_one_radio_reports_its_own_cleanup(tmp_path):
    """intended: two radios on 433; r1's instance serves the template port 4403 (r2's is its own). A start of `s@r2`
    whose ready endpoint never appears waits for r2's port, stops r2's process and reports "cleanup: stopped".
    red on b8da243c: the cleanup checked r1's port 4403, still served, and said "cessation NOT verified"."""
    import radios_fixture
    from lhpc.core import instances
    from lhpc.core.probes.backends import Listener
    from lhpc.core.services import ControllerService
    root = tmp_path / "rt"
    radios_fixture.write(root, (radios_fixture.R1, radios_fixture.R2))
    manifest = tmp_path / "m.toml"
    manifest.write_text(_CLEANUP_MANIFEST)
    fake = FakeSystem(listeners=[Listener("ipv4", "127.0.0.1", 4403, 1)])        # the instance on r1 serves its port
    svc = ControllerService(manifest_path=manifest, system=fake.system, paths=Paths(runtime_root=root))
    life = svc._lifecycle()
    try:
        before = life.owned_inventory()[2]
        target, r2 = instances.parse_target(svc, "s@r2", "start")[:2]
        res = svc.start(target, apply=True, inst=r2)
        row = next(r for r in res.results if r.component == "b" and r.action == "start")
        assert not res.ok and "never came up" in row.summary, (res.summary, res.details)
        assert "127.0.0.1:4403" not in row.summary, row.summary                 # it waited for ITS port, not r1's
        assert row.summary.endswith("cleanup: stopped"), row.summary
        valid, issues, state = life.owned_inventory()
        assert before == "missing", before                                       # the owned dir exists only through r2's launch
        assert state == "ok" and not issues, (state, issues)                     # anchor: r2's launch wrote it; read cleanly
        assert not [r for r in valid if r["component"] == "b" and r.get("rid") == "r2"], valid
    finally:
        for rec in life.owned_inventory()[0]:
            life.stop(svc.stack("s").component(rec["component"]))


def test_rollback_takes_what_the_start_verified_last_started_first():
    """The pure roll-back selection: only VERIFIED `start` rows, newest first; `keep` exempts
    the daemon's ensure row, which reads VERIFIED for a band that was already served."""
    from lhpc.core.outcomes import CompResult, Outcome
    from lhpc.core.service_lifecycle_ops import rollback_ids

    def row(component, outcome, action="start"):
        return CompResult(component=component, action=action, outcome=outcome)
    results = [row("loraham-daemon", Outcome.VERIFIED), row("gps", Outcome.VERIFIED),
               row("web", Outcome.ALREADY_HEALTHY), row("node", Outcome.UNVERIFIED),
               row("ui", Outcome.VERIFIED), row("cli", Outcome.MANUAL_REQUIRED),
               row("x", Outcome.SKIPPED), row("old", Outcome.VERIFIED, action="stop")]
    assert rollback_ids(results, keep={"loraham-daemon"}) == ["ui", "gps"]
    assert rollback_ids(results) == ["ui", "gps", "loraham-daemon"]
    assert rollback_ids([]) == []


# --- the exec window: a just-spawned process's identity is waited for, within a bound -------

def _identity_after(life, clock, seconds):
    """The real /proc identity, but with an empty exe and argv until `seconds` have passed on `clock` — the exec
    window right after a spawn, stretched the way a loaded box stretches it."""
    real, start = life._proc_identity, clock.monotonic()

    def read(p):
        ident = real(p)
        if ident is not None and clock.monotonic() - start < seconds:
            ident = dict(ident, exec="", argv_fp="", argv_len=0)
        return ident
    return read


def test_an_identity_that_completes_late_is_still_captured_complete(tmp_path, reaper, monkeypatch, fake_clock):
    _lifecycle_clock(monkeypatch, fake_clock)
    life = _life(tmp_path)
    p = _leader(reaper)
    life._proc_identity = _identity_after(life, fake_clock, 0.5)
    t0 = fake_clock.monotonic()
    assert life._identity_complete(life._capture_identity(p.pid))
    assert 0.5 <= fake_clock.monotonic() - t0 < Lifecycle.CAPTURE_WAIT_S     # it waited past the window, in bound


def test_an_identity_that_never_completes_is_returned_weak_within_the_bound(tmp_path, reaper, monkeypatch,
                                                                           fake_clock):
    _lifecycle_clock(monkeypatch, fake_clock)
    life = _life(tmp_path)
    p = _leader(reaper)
    life._proc_identity = _identity_after(life, fake_clock, 3600)
    t0 = fake_clock.monotonic()
    ident = life._capture_identity(p.pid)
    waited = fake_clock.monotonic() - t0
    assert ident is not None and not life._identity_complete(ident)   # fail-closed
    assert Lifecycle.CAPTURE_WAIT_S <= waited < Lifecycle.CAPTURE_WAIT_S + Lifecycle.CAPTURE_POLL_S + 1e-9


def test_a_process_that_already_ended_is_not_waited_for(tmp_path, reaper, monkeypatch, fake_clock):
    """A component that crashes at once is a zombie until reaped: its /proc entry stays, with
    an empty exe and argv. Its identity can never complete, so the capture must not wait."""
    life = _life(tmp_path)
    p = subprocess.Popen(["true"], start_new_session=True)
    reaper.append(p)                       # NOT waited on here: it stays a zombie
    _ended_within(p.pid)
    assert not life._proc_alive(p.pid)
    _lifecycle_clock(monkeypatch, fake_clock)
    t0 = fake_clock.monotonic()
    ident = life._capture_identity(p.pid)
    assert fake_clock.monotonic() == t0                               # not one poll waited
    assert not life._identity_complete(ident)
