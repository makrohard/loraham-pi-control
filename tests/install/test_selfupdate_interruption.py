"""A self-update interrupted at every durable write is recovered by the next apply, and no update
changes saved configuration.

The self-update transaction (`service_selfupdate._self_update_locked`, `selfupdate.py`) takes the
controller admission marker, marks the firewall and proxy follow-ups BEFORE the checkout moves,
advances the checkout and refreshes the status cache. The markers and the cache go through
`runtime_fs`; the advance is a git call, gated as one point. Each case fails ONE write (disk full,
I/O error, Ctrl-C) during an update whose new manifest changes a default the saved config holds,
and proves: the next apply — the recovery path — ends at the new commit with the saved value as
saved, no migration journal and no git anchor.
"""
from __future__ import annotations

import os
import signal
import types

import pytest

import gitrepo
from selfupdate_fakes import WEB_INACTIVE
from interrupts import FAILURES, durable_writes, run_interrupted
from lhpc.core import config as cfgmod
from lhpc.core import selfupdate
from lhpc.core import updater_units as U
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, RealSystem
from lhpc.core.services import ActionResult, ControllerService

pytestmark = pytest.mark.safety("selfupdate-transaction")

MANIFEST = ('[[stack]]\nid="s"\nname="S"\nmain="c"\n'
            '[[stack.component]]\nid="c"\nname="C"\nkind="service"\nrun="true"\n'
            'readiness="process"\n'
            '  [[stack.component.param]]\n  name="ropt"\n  kind="str"\n  default="{}"\n')
# The checkout's advance (`merge --ff-only`) is a git call among many reads: routed through its
# own name so the harness gates it, and only it, as one point.
GIT = types.SimpleNamespace(__name__="git", advance=None)
RAW = [(GIT, "advance")]
# The apply's durable writes, in order.
POINTS = [
    ("write_marker", "state/locks/controller-task-admission.owner"),
    ("write_marker", "state/firewall-postupdate.pending"),   # the firewall follow-up, before any move
    ("write_marker", "state/webserver-render.pending"),      # the proxies' re-render, before any move
    ("git.advance", "merge"),                                # the checkout moves
    ("write_marker", "state/selfupdate.json"),               # status cache
    ("unlink", "state/locks/controller-task-admission.owner"),
]


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A self-hosted checkout at a manifest whose `ropt` defaults to OLD, the saved config holding
    OLD, and an upstream commit changing that default to NEW. Returns (service factory, work, rt)."""
    _origin, work, up = gitrepo.repos(tmp_path)
    monkeypatch.setattr(selfupdate, "repo_root", lambda: work)
    (work / "manifest.toml").write_text(MANIFEST.format("OLD"))
    gitrepo.git(work, "add", "manifest.toml")
    gitrepo.git(work, "commit", "-qm", "manifest")
    gitrepo.git(work, "push", "-q", "origin", "main")
    gitrepo.git(up, "fetch", "-q", "origin")
    gitrepo.git(up, "reset", "-q", "--hard", "origin/main")
    (up / "manifest.toml").write_text(MANIFEST.format("NEW"))
    gitrepo.git(up, "commit", "-qam", "new default")
    gitrepo.git(up, "push", "-q", "origin", "HEAD:main")

    real_git = selfupdate._git
    monkeypatch.setattr(GIT, "advance", real_git)
    monkeypatch.setattr(selfupdate, "_git", lambda system, root, args, timeout, net=False: (
        GIT.advance if args[0] == "merge" else real_git)(system, root, args, timeout, net))
    rt = tmp_path / "rt"
    (rt / "config" / "stacks").mkdir(parents=True)

    def svc():          # a fresh service: what the next process sees
        return ControllerService(manifest_path=work / "manifest.toml", system=RealSystem(),
                                 paths=Paths(runtime_root=rt))
    from stores_fixture import inst_of                      # K6: the instance's own file (the baseline list's r1)
    cfgmod.save_stack_config(svc()._paths, "s", {"ropt": "OLD"}, inst=inst_of(svc(), "s"))
    return svc, work, rt


def test_the_apply_writes_exactly_the_pinned_points(box):
    svc, _work, rt = box
    with durable_writes(rt, raw=RAW) as log:
        assert svc().self_update_apply().ok
    assert [(w, "merge" if w == "git.advance" else p) for w, p in log] == POINTS


def _kept_as_saved(svc, rt, work):
    """The saved `ropt` is still OLD, though the new manifest's default is NEW; no migration journal
    and no git anchor were written."""
    from stores_fixture import inst_of
    assert cfgmod.load_stack_config(svc()._paths, "s", inst=inst_of(svc(), "s"))["ropt"] == "OLD"
    assert svc().stack_config("s")["ropt"] == "OLD"
    assert not (rt / "state" / "selfupdate-migrate.json").exists()
    assert gitrepo.git(work, "for-each-ref", "refs/lhpc") == ""


def test_an_update_keeps_a_value_saved_at_the_old_default(box):
    """The update moves the checkout to a manifest whose default changed; the value saved equal to
    the old default stays saved, and the stack keeps it (no config default migration)."""
    svc, work, rt = box
    res = svc().self_update_apply()
    assert res.ok, res.summary
    assert gitrepo.git(work, "rev-parse", "HEAD") == gitrepo.git(work, "rev-parse", "origin/main")
    assert not any("migrat" in d for d in res.details), res.details
    _kept_as_saved(svc, rt, work)


@pytest.mark.parametrize("journal", ["{not json", '{"completed": null, "prepared": null, "v": 3}'])
def test_a_left_journal_and_anchor_are_not_read(box, journal):
    """An older release's migration journal (damaged, or well formed) and its git anchor are left as
    they are: the check and the apply neither block on them nor change them."""
    svc, work, rt = box
    (rt / "state").mkdir(parents=True, exist_ok=True)
    left = rt / "state" / "selfupdate-migrate.json"
    left.write_text(journal)
    head = gitrepo.git(work, "rev-parse", "HEAD")
    gitrepo.git(work, "update-ref", "refs/lhpc/selfupdate/" + "a" * 32, head)
    assert svc().self_update_check().ok
    res = svc().self_update_apply()
    assert res.ok, res.summary
    assert gitrepo.git(work, "rev-parse", "HEAD") == gitrepo.git(work, "rev-parse", "origin/main")
    assert left.read_text() == journal
    assert gitrepo.git(work, "for-each-ref", "--format=%(refname)", "refs/lhpc") == (
        "refs/lhpc/selfupdate/" + "a" * 32)
    from stores_fixture import inst_of
    assert cfgmod.load_stack_config(svc()._paths, "s", inst=inst_of(svc(), "s"))["ropt"] == "OLD"


CASES = [pytest.param(k, f, id=f"{w}:{p}-{f}")
         for k, (w, p) in enumerate(POINTS) for f in sorted(FAILURES)]


@pytest.mark.parametrize(("point", "failure"), CASES)
def test_an_interrupted_apply_is_finished_by_the_next(box, point, failure):
    svc, work, rt = box
    first = svc()
    run_interrupted(rt, first.self_update_apply, fail_at=point, exc=FAILURES[failure], raw=RAW)

    # the next apply recovers and finishes: new commit, the saved value as saved, no journal/anchor
    nxt = svc()
    assert nxt.self_update_apply().ok
    assert gitrepo.git(work, "rev-parse", "HEAD") == gitrepo.git(work, "rev-parse", "origin/main")
    _kept_as_saved(svc, rt, work)
    assert not (rt / "state" / "locks" / "controller-task-admission.owner").exists()
    # (d) the checkout moved, so its firewall follow-up is recorded for the next console start
    assert (rt / "state" / "firewall-postupdate.pending").exists()


@pytest.mark.parametrize("path", ["apply", "one-click"])
def test_an_interrupted_sync_to_refresh_gap_keeps_the_record(op_svc, monkeypatch, tmp_path, path):
    """`venv-unsynced` is recorded and the next run syncs the venv; an interruption before the unit
    refresh finishes must leave the record, so the next `--apply` resumes the refresh too — the
    record is cleared only with the units refreshed."""
    import json
    from lhpc.core.services import ActionResult, ControllerService
    monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None:
                        ActionResult(True, "Already up to date.", data={"already": True}))
    svc, _fake = (op_svc(dict(WEB_INACTIVE), invocation=False) if path == "apply"
                  else op_svc(units=True, invocation=True))
    rec = svc._incomplete_path()
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps({"state": "venv-unsynced", "detail": "the venv sync FAILED"}))

    def interrupted(self):
        raise KeyboardInterrupt
    # Stubs the collaborator, systemd: the unit refresh is interrupted (a stop between the sync
    # and the refresh).
    monkeypatch.setattr(ControllerService, "_refresh_units_post_update", interrupted)
    if path == "one-click":
        (svc._paths.runtime_root / "state" / "selfupdate.request").write_text("normal\n")
    with pytest.raises(KeyboardInterrupt):
        svc.self_update_apply_operator() if path == "apply" else svc.self_update_run_service()
    assert svc.self_update_incomplete()[0] == "venv-unsynced"


@pytest.mark.parametrize("record", ["", "{cut off"], ids=["none", "unreadable"])
def test_ctrl_c_taken_after_the_sync_leaves_the_unit_refresh_to_the_next_apply(op_svc, monkeypatch, record):
    """Ctrl-C in the venv sync goes its way out once the packages are in, before the unit refresh: it is recorded, so
    the next `--apply`, which finds the checkout current, does the refresh. A record nobody can read stays as it is."""
    results = [{}, {"already": True}]
    monkeypatch.setattr(ControllerService, "self_update_apply", lambda self, *, force=False, stop_console=None:
                        ActionResult(True, "x", data=results.pop(0)))
    svc, _fake = op_svc(dict(WEB_INACTIVE), invocation=False)
    refreshed = []
    monkeypatch.setattr(ControllerService, "_refresh_units_post_update",
                        lambda self: (refreshed.append(1), (True, "units canonical"))[1])
    if record:
        svc._incomplete_path().parent.mkdir(parents=True, exist_ok=True)
        svc._incomplete_path().write_text(record)

    def steps_with_ctrl_c(*_a):
        os.kill(os.getpid(), signal.SIGINT)
        return CommandResult(0, "", "")
    with monkeypatch.context() as during:
        during.setattr(selfupdate, "_venv_sync_steps", steps_with_ctrl_c)
        with pytest.raises(KeyboardInterrupt) as cut:
            svc.self_update_apply_operator()
    assert not refreshed
    [said] = cut.value.__notes__                              # the command line prints it below "interrupted"
    assert ("recovery-required" in said and svc._pip_sync_cmd() in said) if record else "--apply" in said, said
    if record:
        assert svc._incomplete_path().read_text() == record
        return
    assert svc.self_update_incomplete()[0] == "venv-unsynced"
    assert svc.self_update_apply_operator().ok and refreshed
    assert svc.self_update_incomplete() == ("", "")


def test_a_firewall_marker_that_cannot_be_written_stops_the_update_before_it_moves(
        box, monkeypatch):
    """The firewall follow-up is recorded before the checkout moves; when it cannot be, the
    update stops there: nothing moved, no journal, no anchor, and the result says why."""
    from lhpc.core import runtime_fs
    svc, work, rt = box
    head = gitrepo.git(work, "rev-parse", "HEAD")
    real = runtime_fs.write_marker

    def full_disk(paths, path, *a, **k):
        if str(path).endswith("firewall-postupdate.pending"):
            raise OSError(28, "No space left on device")
        return real(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "write_marker", full_disk)
    res = svc().self_update_apply()
    assert not res.ok and res.data.get("fw_mark_failed")
    assert "state/firewall-postupdate.pending" in res.details[0]     # the cause names its marker
    assert res.next_commands == ["lhpc self-update --apply"]
    assert gitrepo.git(work, "rev-parse", "HEAD") == head
    _kept_as_saved(svc, rt, work)


def test_a_render_marker_that_cannot_be_written_stops_the_update_before_it_moves(
        box, monkeypatch):
    """The proxies' re-render (CO-14) is recorded before the checkout moves; when it cannot be,
    the update stops there: nothing moved, no journal, no anchor, and the result says why."""
    from lhpc.core import runtime_fs
    svc, work, rt = box
    head = gitrepo.git(work, "rev-parse", "HEAD")
    real = runtime_fs.write_marker

    def full_disk(paths, path, *a, **k):
        if str(path).endswith("webserver-render.pending"):
            raise OSError(28, "No space left on device")
        return real(paths, path, *a, **k)
    monkeypatch.setattr(runtime_fs, "write_marker", full_disk)
    res = svc().self_update_apply()
    assert not res.ok and res.data.get("fw_mark_failed")   # the one follow-up branch
    assert "state/webserver-render.pending" in res.details[0]
    assert gitrepo.git(work, "rev-parse", "HEAD") == head
    _kept_as_saved(svc, rt, work)


# Home's Restart console: the helper claims a `restart` request, publishes its identity record and releases it
# (nothing is applied). Each write, with the state recovery finds when that write fails.
RESTART_POINTS = [
    ("write_marker", "state/locks/controller-task-admission.owner", "pending"),
    ("rename_leaf", "state/selfupdate.request", "pending"),     # the claim: request -> in-flight
    ("write_marker", "state/selfupdate.inflight", "malformed"),  # the identity record over the raw request
    ("unlink", "state/selfupdate.inflight", "in_flight"),        # the release
    ("unlink", "state/locks/controller-task-admission.owner", "absent"),
]


@pytest.fixture
def restart_box(op_svc, tmp_path):
    """A managed console with a recorded update outcome; returns (service, runtime root, that record)."""
    svc, _fake = op_svc(units=True, invocation=True)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    selfupdate.record_last_apply_strict(svc._paths, ok=True, summary="Update applied.", now=7)
    return svc, tmp_path, (tmp_path / "state" / "selfupdate.json").read_bytes()


def _queue_restart(rt):
    (rt / "state" / "selfupdate.request").write_text("restart\n")


def test_a_restart_writes_exactly_the_pinned_points(restart_box):
    svc, rt, _record = restart_box
    _queue_restart(rt)
    with durable_writes(rt) as log:
        res = svc.self_update_run_service()
    assert res.ok and res.data.get("restart"), res
    assert log == [(w, p) for w, p, _left in RESTART_POINTS], log


RESTART_CASES = [pytest.param(k, f, id=f"{w}:{p}-{f}")
                 for k, (w, p, _left) in enumerate(RESTART_POINTS) for f in sorted(FAILURES)]


@pytest.mark.parametrize(("point", "failure"), RESTART_CASES)
def test_an_interrupted_restart_is_recovered_and_the_next_restart_runs(restart_box, monkeypatch, point, failure):
    """Recovery clears what the interrupted restart left (an in-flight record without its identity is the
    operator's documented removal), the next restart runs, and the update outcome record never changes."""
    from lhpc.core import service_selfupdate
    svc, rt, record = restart_box
    _queue_restart(rt)
    run_interrupted(rt, svc.self_update_run_service, fail_at=point, exc=FAILURES[failure])
    left = RESTART_POINTS[point][2]
    assert svc.classify_request() == left
    # the helper is its own process on a box; here it is this test, so its end is stubbed
    monkeypatch.setattr(service_selfupdate, "_proc_ceased", lambda pid, start: True)
    res = svc.self_update_recover_request()
    if left == "malformed":
        assert not res.ok, res
        (rt / "state" / "selfupdate.inflight").unlink()
    else:
        assert res.ok, res
    assert svc.classify_request() == "absent"
    _queue_restart(rt)
    res = svc.self_update_run_service()
    assert res.ok and res.data.get("restart"), res
    assert svc.classify_request() == "absent"
    assert (rt / "state" / "selfupdate.json").read_bytes() == record


# --- the repair of the units (`lhpc _units-repair`) ---------------------------------------------

UNIT_WRITES = [(U, "os.replace")]
# Its durable writes, in order: the task admission's owner record, the log folder (best effort), the unit files, the
# runtime root's marker, the state's end, the admission's release.
ADMISSION = "controller-task-admission.owner"
REPAIR_POINTS = [("write_marker", ADMISSION), ("mkdir", "logs"), *(("os.replace", f".{kind}") for kind in U.ALL_UNITS),
                 ("write_marker", ".lhpc-root"), ("unlink", "selfupdate.incomplete"), ("unlink", ADMISSION)]
CUT_POINTS = range(2, len(REPAIR_POINTS) - 1)  # the repair's own writes after the logs, through the clear


def _button_run(svc):
    """What a one-click helper leaves that could not refresh the units (`unit_box` recorded the state)."""
    assert selfupdate.record_last_apply_strict(svc._paths, ok=False, summary="units-stale",
                                               after_units={"ok": True, "summary": "Update applied."})


def test_the_repairs_durable_writes(unit_box):
    svc, _fake, ud = unit_box()
    with durable_writes(ud.parents[2], raw=UNIT_WRITES) as log:
        assert svc.self_update_repair_integration(restart=False).ok
    leaf = [(op, name.rsplit("/", 1)[-1]) for op, name in log]                  # a staged unit: .<unit>.<random>.tmp
    assert [(op, name.rsplit(".", 2)[0] if op == "os.replace" else name) for op, name in leaf] == REPAIR_POINTS, log


@pytest.mark.parametrize("failure", sorted(FAILURES))
@pytest.mark.parametrize("point", CUT_POINTS, ids=[REPAIR_POINTS[i][1] for i in CUT_POINTS])
def test_a_repair_cut_at_any_write_stays_recorded_and_the_next_one_finishes(unit_box, point, failure):
    """The state goes last, and the console's line about that run goes with it."""
    svc, _fake, ud = unit_box()
    _button_run(svc)
    _log, outcome = run_interrupted(ud.parents[2], lambda: svc.self_update_repair_integration(restart=False),
                                    fail_at=point, exc=FAILURES[failure], raw=UNIT_WRITES)
    if failure == "KeyboardInterrupt":
        assert isinstance(outcome, KeyboardInterrupt), outcome
    else:                                                 # a write that fails is the repair's result, not a crash
        assert isinstance(outcome, ActionResult) and not outcome.ok, outcome
    assert svc.units_stale() and svc.self_update_status()["last_apply"]["ok"] is False
    assert svc.self_update_repair_integration(restart=False).ok
    assert svc.self_update_incomplete() == ("", "") and svc.self_update_status()["last_apply"]["ok"] is True
    assert set(svc.updater_integration()["per_unit"].values()) == {"ok"}


def test_a_repair_stopped_in_any_check_of_the_units_stays_recorded(unit_box, monkeypatch):
    """Ctrl-C in each check the repair makes of the units it wrote (which file systemd loaded, and the checkout's own
    check where a repair makes one), one run each: the record stays byte for byte, the line about the failed run
    stays, and the next repair finishes."""
    svc, _fake, _ud = unit_box()
    runner, checks, stop = svc._system.runner, [], [0]

    def counted(real):
        def run(argv, *a, **k):
            if "FragmentPath" in argv or "verify-set" in argv:
                checks.append(argv)
                if len(checks) == stop[0]:
                    raise KeyboardInterrupt
            return real(argv, *a, **k)
        return run
    monkeypatch.setattr(runner, "run", counted(runner.run))
    monkeypatch.setattr(selfupdate, "run_within", counted(selfupdate.run_within))
    assert svc.self_update_repair_integration(restart=False).ok
    count = len(checks)
    assert count >= len(U.ALL_UNITS), checks
    for n in range(1, count + 1):
        assert svc._incomplete_mark("units-stale", "the unit refresh has not finished") == ""
        _button_run(svc)
        record = svc._paths.under("state", "selfupdate.incomplete").read_bytes()
        checks[:], stop[0] = [], n
        with pytest.raises(KeyboardInterrupt):
            svc.self_update_repair_integration(restart=False)
        assert svc._paths.under("state", "selfupdate.incomplete").read_bytes() == record, n
        assert svc.self_update_status()["last_apply"]["ok"] is False, n
        stop[0] = 0
        assert svc.self_update_repair_integration(restart=False).ok and svc.self_update_incomplete() == ("", ""), n
