"""A Settings save interrupted at every durable write is recovered and can be retried.

The config transaction (`config.apply_config_transaction`) journals the pre-images in
`state/config-txn.json`, replaces each target, then removes the journal. Each case fails ONE of
those writes (disk full, I/O error, Ctrl-C) and proves: what is left is recognised by the
recovery path — the eager one every `lhpc` process runs at start, or the next writer's
`config_lock` — recovery, run on its own, returns the files to their pre-save bytes with no
journal left BEFORE anything is written again, and only then does the same save succeed to the
bytes an uninterrupted save writes.
"""
from __future__ import annotations

import errno
import os
import stat

import pytest

from interrupts import FAILURES, durable_writes, run_interrupted, tree
from lhpc.core import config as cfgmod
from lhpc.core import runtime_fs
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

pytestmark = pytest.mark.safety("config-transaction")

# The save's durable writes, in order (config.py `_apply_config_transaction_locked`).
POINTS = [
    ("atomic_write", "state/config-txn.json"),       # the journal with every pre-image
    ("atomic_write", "config/local.toml"),
    ("atomic_write", "config/stacks/daemon@r1.toml"),   # K6: the instance's own store
    ("unlink", "state/config-txn.json"),             # commit
]
SKIP = ("config/.lock", "state/locks")               # lock files, not transaction state


def _svc(root):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))


def _seeded(root):
    svc = _svc(root)
    assert svc.save_config_bundle("daemon", values={"radio": "868"},
                                  remotes={"loraham-daemon": "", "radiolib": ""}).ok
    return svc


def _save(svc):
    return svc.save_config_bundle("daemon", values={"radio": "433"},
                                  remotes={"loraham-daemon": "https://example.invalid/d.git",
                                           "radiolib": ""})


def test_the_save_writes_exactly_the_pinned_points(tmp_path):
    """The parametrisation below covers every write: a write added to the save fails here first."""
    svc = _seeded(tmp_path)
    with durable_writes(tmp_path) as log:
        assert _save(svc).ok
    assert log == POINTS


@pytest.mark.parametrize("recovery", ["startup", "next-writer"])
@pytest.mark.parametrize("failure", sorted(FAILURES))
@pytest.mark.parametrize("point", range(len(POINTS)), ids=[f"{w}:{p}" for w, p in POINTS])
def test_an_interrupted_save_recovers_and_retries(tmp_path, point, failure, recovery):
    done_root = tmp_path / "uninterrupted"
    done = _seeded(done_root)
    assert _save(done).ok
    want_after = tree(done_root, skip=SKIP)

    root = tmp_path / "interrupted"
    svc = _seeded(root)
    before = tree(root, skip=SKIP)
    _, outcome = run_interrupted(root, lambda: _save(svc), fail_at=point, exc=FAILURES[failure])
    assert not getattr(outcome, "ok", False), "an interrupted save must not report success"

    paths = Paths(runtime_root=root)
    journal = (root / "state" / "config-txn.json").exists()
    if recovery == "startup":
        note = cfgmod.recover_config_journal_at_startup(paths)
        # (a) a journal left behind is recognised and finished; without one there is nothing to do
        assert bool(note) == journal
    else:
        # the next writer's first step, alone: `config_lock` finishes the journal before its holder
        # runs — taken here with nothing inside, so no write of the retry can mask what it left
        with cfgmod.config_lock(paths):
            pass
    # (b) the pre-save bytes, no journal, no stray temp leaf — before the retry writes anything
    assert tree(root, skip=SKIP) == before
    # (c) the retry succeeds
    assert _save(svc).ok
    assert tree(root, skip=SKIP) == want_after


_JOURNAL = ("unlink", "state", "config-txn.json")


def _watch(root, monkeypatch, operation, fsync_fails=""):
    """Run `operation`; returns (what it returned or raised, events). The events: every unlink that
    removed a leaf, as ("unlink", folder, leaf), and every fsync of a folder, as ("fsync", folder),
    folders relative to `root`. With `fsync_fails`, an fsync of that folder after an unlink in it
    raises EIO in place of the real one: the leaf is gone, but that is not safe on disk."""
    events = []
    real_unlink, real_fsync = os.unlink, os.fsync

    def folder(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            for path, _dirs, _files in os.walk(root):
                if os.stat(path).st_ino == st.st_ino:
                    return os.path.relpath(path, root)
        return None

    def unlink(path, *, dir_fd=None):
        real_unlink(path, dir_fd=dir_fd)
        if dir_fd is not None:
            events.append(("unlink", folder(dir_fd), path))

    def fsync(fd):
        where = folder(fd)
        if where and where == fsync_fails and any(e[:2] == ("unlink", where) for e in events):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        real_fsync(fd)
        if where:
            events.append(("fsync", where))

    with monkeypatch.context() as mp:
        mp.setattr(os, "unlink", unlink)
        mp.setattr(os, "fsync", fsync)
        try:
            outcome = operation()
        except Exception as exc:
            outcome = exc
    return outcome, events


def _cut_off(root, svc, failure):
    """A save whose second settings file is not written: `failure` comes in its place. Returns what
    the save answered."""
    return run_interrupted(root, lambda: _save(svc), fail_at=2, exc=FAILURES[failure])[1]


@pytest.mark.parametrize("removal", ["saved", "rolled-back", "recovered"])
def test_a_removed_journal_does_not_come_back_after_a_power_cut(tmp_path, monkeypatch, removal):
    """The journal's folder is fsynced AFTER its unlink: a journal that is back on disk rolls the
    save back at the next start."""
    svc = _seeded(tmp_path)
    if removal == "recovered":                      # a save cut off after its journal; the next start removes it
        _cut_off(tmp_path, svc, "KeyboardInterrupt")
    operation = {"saved": lambda: _save(svc),
                 "rolled-back": lambda: _cut_off(tmp_path, svc, "ENOSPC"),       # the disk refuses a settings file
                 "recovered": lambda: cfgmod.recover_config_journal_at_startup(Paths(runtime_root=tmp_path))}[removal]
    _, events = _watch(tmp_path, monkeypatch, operation)
    assert _JOURNAL in events, "the operation did not remove a journal"
    assert ("fsync", "state") in events[events.index(_JOURNAL):]
    assert not (tmp_path / "state" / "config-txn.json").exists()


def _new_file_save(root, failure):
    """A transaction that creates config/stacks/s.toml and is cut off at its next file by `failure`."""
    (root / "config").mkdir(exist_ok=True)
    targets = [("stack", root / "config" / "stacks" / "s.toml", "a = 1\n", 0o644),
               ("local", root / "config" / "local.toml", "", 0o644)]
    return run_interrupted(root, lambda: cfgmod.apply_config_transaction(Paths(runtime_root=root), targets),
                           fail_at=2, exc=FAILURES[failure])[1]


@pytest.mark.parametrize("removal", ["rolled-back", "recovered", "by-the-save"])
def test_a_removed_file_is_on_disk_before_its_journal_goes(tmp_path, monkeypatch, removal):
    """A file that the roll-back, the recovery or the save itself removes: its folder is fsynced
    before the journal is removed. A power cut between the two leaves the journal to do it again;
    after them the file cannot come back with no journal left."""
    paths = Paths(runtime_root=tmp_path)
    marker = tmp_path / "state" / "restart-required" / "s.json"
    if removal == "recovered":
        _new_file_save(tmp_path, "KeyboardInterrupt")
    if removal == "by-the-save":                    # a restart marker whose reason was undone
        marker.parent.mkdir(parents=True)
        marker.write_text("{}")
        (tmp_path / "config").mkdir()
    operation = {"rolled-back": lambda: _new_file_save(tmp_path, "ENOSPC"),
                 "recovered": lambda: cfgmod.recover_config_journal_at_startup(paths),
                 "by-the-save": lambda: cfgmod.apply_config_transaction(
                     paths, [("state", marker, cfgmod.REMOVE, 0o600)])}[removal]
    gone = (("unlink", "state/restart-required", "s.json") if removal == "by-the-save"
            else ("unlink", "config/stacks", "s.toml"))
    _, events = _watch(tmp_path, monkeypatch, operation)
    assert gone in events and _JOURNAL in events, events
    assert ("fsync", gone[1]) in events[events.index(gone):events.index(_JOURNAL)]


@pytest.mark.parametrize("case", ["saved", "rolled-back", "journal-kept"])
def test_a_journal_removal_that_fails_is_told_as_it_is(tmp_path, monkeypatch, case):
    """The journal is unlinked but the fsync of its folder fails: the save does not answer "saved"
    (a power cut can bring the journal back) and does not say the journal was kept. An unlink that
    fails keeps it and says so."""
    done_root, root = tmp_path / "uninterrupted", tmp_path / "interrupted"
    assert _save(_seeded(done_root)).ok
    svc = _seeded(root)
    before = tree(root, skip=SKIP)
    if case == "journal-kept":                      # the unlink itself is refused
        answer = run_interrupted(root, lambda: _save(svc), fail_at=3, exc=FAILURES["EIO"])[1]
    else:
        operation = {"saved": lambda: _save(svc), "rolled-back": lambda: _cut_off(root, svc, "ENOSPC")}[case]
        answer, _ = _watch(root, monkeypatch, operation, fsync_fails="state")
    text = " ".join(answer.details)
    assert not answer.ok
    assert (root / "state" / "config-txn.json").exists() == (case == "journal-kept")
    assert ("config-txn.json kept" in text) == (case == "journal-kept"), text
    assert ("not saved" in answer.summary) == (case != "saved"), answer.summary
    assert (answer.data.get("reason") == "saved-not-safe") == (case == "saved")
    if case == "saved":                             # the new settings are in place, and the answer says so
        assert tree(root, skip=SKIP) == tree(done_root, skip=SKIP)
        assert "uncertain" in text and "in place" in text, text
    if case == "rolled-back":
        assert tree(root, skip=SKIP) == before
        assert "uncertain" in text and "rolled back" in text, text


@pytest.mark.parametrize("operation", [lambda svc: svc.reset_config("daemon"),
                                       lambda svc: svc.set_operator_identity(callsign="XX0XXA")], ids=["reset", "callsign"])
def test_a_reset_and_the_callsign_say_too_that_they_are_in_place(tmp_path, monkeypatch, operation):
    """As the save above: the fsync after the journal's removal fails, and the files hold what was asked for."""
    done, svc = _seeded(tmp_path / "uninterrupted"), _seeded(tmp_path / "interrupted")
    assert operation(done).ok
    answer, _ = _watch(tmp_path / "interrupted", monkeypatch, lambda: operation(svc), fsync_fails="state")
    assert tree(tmp_path / "interrupted", skip=SKIP) == tree(tmp_path / "uninterrupted", skip=SKIP)
    assert not answer.ok and "but not safely on disk" in answer.summary, answer
    assert "not saved" not in answer.summary and "not modified" not in answer.summary, answer


@pytest.mark.parametrize("folder", ["config/stacks", "state"], ids=["the file", "the journal"])
def test_a_recovery_whose_removal_is_not_safe_on_disk_is_not_finished(tmp_path, monkeypatch, folder):
    """Recovery removes the cut-off save's new file, then the journal. When the fsync after one of
    the two fails, it does not report a recovered save."""
    paths = Paths(runtime_root=tmp_path)
    _new_file_save(tmp_path, "KeyboardInterrupt")

    def recover():
        with cfgmod._config_flock(paths, timeout=cfgmod.WEB_SESSION_LOCK_S):
            return cfgmod.recover_config_transaction(paths)[0]
    outcome, _ = _watch(tmp_path, monkeypatch, recover, fsync_fails=folder)
    assert outcome is cfgmod.ConfigRecovery.BLOCKED
    if folder == "config/stacks":
        # the journal is kept; the next recovery finds the file gone and still fsyncs its folder
        # before the journal goes: the first one did not get that removal onto the disk
        outcome, events = _watch(tmp_path, monkeypatch, recover)
        assert outcome is cfgmod.ConfigRecovery.RECOVERED
        assert ("fsync", folder) in events[:events.index(_JOURNAL)], events


@pytest.mark.parametrize("failure", ["ENOSPC", "EIO"])
@pytest.mark.parametrize("point", range(len(POINTS)), ids=[f"{w}:{p}" for w, p in POINTS])
def test_a_save_the_disk_refuses_answers_with_the_reason(tmp_path, point, failure):
    """A full or failing disk is an answer to the page and the command line, never an exception out of the service."""
    svc = _seeded(tmp_path)
    _, outcome = run_interrupted(tmp_path, lambda: _save(svc), fail_at=point, exc=FAILURES[failure])
    assert isinstance(outcome, ActionResult), outcome
    assert not outcome.ok and FAILURES[failure]().strerror in " ".join(outcome.details), outcome.details


def test_a_save_on_a_read_only_disk_answers_with_the_reason(tmp_path, monkeypatch):
    """There the config lock's own file is the first that cannot be opened, before any durable write."""
    svc = _seeded(tmp_path)
    before = tree(tmp_path, skip=SKIP)

    def refused(paths, path):
        raise OSError(errno.EROFS, os.strerror(errno.EROFS))
    monkeypatch.setattr(runtime_fs, "open_lock", refused)
    r = _save(svc)
    assert not r.ok and os.strerror(errno.EROFS) in " ".join(r.details), r.details
    assert tree(tmp_path, skip=SKIP) == before
