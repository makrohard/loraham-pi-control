"""Lifecycle serialization for applied update/uninstall/clean: config-stable -> source-txn
index -> ALL source-path locks -> FRESH runtime recheck -> plan/mutation, with zero mutation on a post-lock refusal. Races are injected deterministically
through the `_op_seam` hook using separate service instances over one runtime root."""

import threading

import pytest

from lhpc.core import reslock, source_registry
from lhpc.core.install import Installer, PlanAction
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from seams import observe_refused_writes

ADOPTED_AT = 1_700_000_000.0  # a fixed registry stamp: the registry stores it, nothing compares it with a clock

_KISS_REMOTE = "https://github.com/makrohard/loraham-kiss-tnc.git"


def _svc(tmp_path, cmdlines=None):
    fake = FakeSystem(cmdlines_data=cmdlines or {})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    svc._fake = fake                      # direct handle for deterministic race injection
    return svc


def _seed_kiss_env(tmp_path):
    """Installed kiss checkout + registry record + config/log."""
    paths = Paths(runtime_root=tmp_path)
    dest = tmp_path / "src" / "loraham-kiss-tnc"
    dest.mkdir(parents=True)
    (dest / "code.c").write_text("v1")
    assert source_registry.write_record(paths, source_registry.RegistryRecord(
        "src/loraham-kiss-tnc", "", "pinned", "", ADOPTED_AT, "",
        ("loraham-kiss-tnc", "loraham-kiss-serial")))
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "stacks" / "kiss.toml").write_text('x = "1"\n')
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "logs" / "build-loraham-kiss-tnc.log").write_text("log")
    return paths, dest


def _snapshot_state(tmp_path, paths):
    dest = tmp_path / "src" / "loraham-kiss-tnc"
    return {
        "source": (dest / "code.c").read_text() if (dest / "code.c").exists() else None,
        "record": source_registry.read_record(paths, "src/loraham-kiss-tnc"),
        "config": (tmp_path / "config" / "stacks" / "kiss.toml").exists(),
        "log": (tmp_path / "logs" / "build-loraham-kiss-tnc.log").exists(),
        "journals": sorted(p.name for p in
                           (tmp_path / "state" / "source-txn").glob("*.json"))
        if (tmp_path / "state" / "source-txn").exists() else [],
    }


def _inject_running_at(monkeypatch, svc, point: str):
    """At seam `point`, a kiss component STARTS (appears in the process table) — exactly
    the window between an operation's preflight and its lock acquisition."""
    fired = {"done": False}
    real = svc._op_seam
    def seam(p):
        if p == point and not fired["done"]:
            fired["done"] = True
            svc._fake.cmdlines_data[555] = ["loraham-kiss-tnc"]
        return real(p)
    monkeypatch.setattr(svc, "_op_seam", seam)
    return fired


def test_update_rechecks_running_after_locks(tmp_path, monkeypatch):
    monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"kiss": ["kiss@r1"]}.get(sid, []))   # the running instance (no record here)
    paths, dest = _seed_kiss_env(tmp_path)
    svc = _svc(tmp_path)
    before = _snapshot_state(tmp_path, paths)
    fired = _inject_running_at(monkeypatch, svc, "update-preflight")
    res = svc.update("kiss", apply=True, source="dev")
    assert fired["done"]
    assert not res.ok and "started while" in res.summary
    assert res.next_commands == ["lhpc stack stop kiss@r1 --yes"]
    assert _snapshot_state(tmp_path, paths) == before      # ZERO mutation, marker preserved


def test_uninstall_rechecks_running_after_locks(tmp_path, monkeypatch):
    paths, dest = _seed_kiss_env(tmp_path)
    svc = _svc(tmp_path)
    before = _snapshot_state(tmp_path, paths)
    fired = _inject_running_at(monkeypatch, svc, "uninstall-preflight")
    res = svc.uninstall("kiss", apply=True)
    assert fired["done"]
    assert not res.ok and "started while" in res.summary
    assert _snapshot_state(tmp_path, paths) == before      # sources/config/markers untouched


def test_clean_rechecks_running_after_locks(tmp_path, monkeypatch):
    paths, dest = _seed_kiss_env(tmp_path)
    svc = _svc(tmp_path)
    before = _snapshot_state(tmp_path, paths)
    fired = _inject_running_at(monkeypatch, svc, "clean-preflight")
    res = svc.clean("kiss", apply=True, purge=True)
    assert fired["done"]
    assert not res.ok and "started while" in res.summary
    assert _snapshot_state(tmp_path, paths) == before      # even config/log/markers untouched


@pytest.mark.slow                   # timed wait (M0: most of its time is a real wait)
def test_multi_source_update_holds_locks_across_groups(tmp_path, monkeypatch):
    # daemon stack updates TWO source groups (loraham-daemon + RadioLib). A Start injected
    # BETWEEN the groups meets the update that still runs: a refusal that names it, nothing
    # starts, and the second source is mutated only under the same original boundary.
    svc = _svc(tmp_path)
    start_results, held, entered = [], [], []
    monkeypatch.setattr(
        Installer, "_adopt_locked",
        lambda self, comp, spec, dest, action, force, source, pinned_expected=None:
        PlanAction("adopt", str(dest), f"adopt {comp.id}", status="done", detail="(fake)"))
    real = svc._op_seam
    fired = {"n": 0}
    def seam(p):
        if p == "update-between-groups" and fired["n"] == 0:
            fired["n"] = 1
            svc2 = _svc(tmp_path)                          # separate service, same root
            for path in ("src/loraham-daemon", "src/RadioLib"):     # both sources are locked, the finished one too
                with pytest.raises(reslock.ResourceBusy), reslock.operation_lock(
                        svc2._paths, reslock.source_lock_key(path), "start", "daemon"):
                    entered.append(path)
                held.append(path)
            start_results.append(svc2.start("daemon", apply=True))
        return real(p)
    monkeypatch.setattr(svc, "_op_seam", seam)
    res = svc.update("daemon", apply=True, source="dev")
    assert fired["n"] == 1 and len(held) == 2 and not entered
    assert res.ok, res.details                             # update completed both groups
    assert start_results and not start_results[0].ok      # the injected Start was refused
    assert "is busy: update on 'daemon'" in start_results[0].summary, start_results[0]
    assert not svc._fake.cmdlines_data                   # nothing actually started


def test_concurrent_remote_save_blocks_behind_update(tmp_path, monkeypatch):
    # A remote override save (EXCLUSIVE config lock) must WAIT while an applied update
    # holds config-stable (SHARED) — the update's identity/plan work never races a config
    # change, and the save lands coherently afterwards.
    paths, dest = _seed_kiss_env(tmp_path)
    svc = _svc(tmp_path)
    monkeypatch.setattr(
        Installer, "_adopt_locked",
        lambda self, comp, spec, dest_, action, force, source, pinned_expected=None:
        PlanAction("adopt", str(dest_), f"adopt {comp.id}", status="done", detail="(fake)"))
    refused = observe_refused_writes(monkeypatch)
    save_done = threading.Event()
    save_result = []

    def do_save():
        svc2 = _svc(tmp_path)
        save_result.append(svc2.save_component_remote("loraham-kiss-tnc", _KISS_REMOTE))
        save_done.set()
    real = svc._op_seam
    state = {"blocked_while_locked": None}
    def seam(p):
        if p == "update-locked" and state["blocked_while_locked"] is None:
            t = threading.Thread(target=do_save, daemon=True)
            t.start()
            # while update holds config-stable, the exclusive save is refused the lock and must NOT complete
            state["blocked_while_locked"] = refused.wait(5) and not save_done.is_set()
        return real(p)
    monkeypatch.setattr(svc, "_op_seam", seam)
    res = svc.update("kiss", apply=True, source="dev", build=False)   # stubbed adoption: no build
    assert res.ok, res.details
    assert state["blocked_while_locked"] is True           # save waited behind the update
    assert save_done.wait(5.0)                             # ...and completed after release
    assert save_result and save_result[0].ok
    assert not refused.unserved                            # it went on with the lock, not without it
    cfg = _svc(tmp_path).config()                          # coherent shared-group result
    assert cfg.remotes.get("loraham-kiss-tnc") == _KISS_REMOTE
    assert cfg.remotes.get("loraham-kiss-serial") == _KISS_REMOTE


@pytest.mark.parametrize("raised", ["busy", "txn"])
def test_a_refused_update_names_the_retry_with_its_own_source(tmp_path, monkeypatch, raised):
    """A busy lock or a blocked source transaction refuses the update; the command it names to
    run again keeps the requested `--source` — without it the retry would select the default."""
    from lhpc.core import reslock
    from lhpc.core.service_base import SourceTxnBlocked
    _seed_kiss_env(tmp_path)
    svc = _svc(tmp_path)

    def seam(p):
        if p == "update-locked":
            raise (reslock.ResourceBusy("source:x", {"operation": "build"}) if raised == "busy"
                   else SourceTxnBlocked("a journal is open"))
    monkeypatch.setattr(svc, "_op_seam", seam)
    res = svc.update("kiss", apply=True, source="dev", build=False)
    assert not res.ok and res.next_commands == ["lhpc update kiss --source dev --yes"], res
