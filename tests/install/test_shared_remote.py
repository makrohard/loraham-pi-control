"""One effective remote per shared source path: a checkout is ONE clone with ONE origin.
Saves atomically propagate a remote to every consumer (disclosed); conflicting submissions
are rejected; legacy divergent configuration blocks update/uninstall/clean with a typed result and zero source mutation."""

import pytest

from lhpc.core import config, source_registry
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

ADOPTED_AT = 1_700_000_000.0    # a record's adoption time: data no product path compares with now


_URL_A = "https://github.com/fork-a/loraham-kiss-tnc.git"
_URL_B = "https://github.com/fork-b/loraham-kiss-tnc.git"


def _svc(tmp_path, cmdlines=None):
    return ControllerService(system=FakeSystem(cmdlines_data=cmdlines or {}).system,
                             paths=Paths(runtime_root=tmp_path))


def _write_conflicting_overrides(tmp_path, a=_URL_A, b=_URL_B):
    """LEGACY hand-edited divergence: kiss-tnc and kiss-serial share src/loraham-kiss-tnc
    but point at different forks."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(
        f'[remotes]\nloraham-kiss-tnc = "{a}"\nloraham-kiss-serial = "{b}"\n')


# --- save-time enforcement --------------------------------------------------------------------

def test_a_save_that_the_config_lock_refuses_is_not_told_as_a_malformed_file(tmp_path, monkeypatch):
    # An install holds the lock for its whole run; only a file that does not parse is malformed, and it stays as it is.
    svc = _svc(tmp_path)
    with monkeypatch.context() as refused:
        def lock(paths, timeout=config.CONFIG_LOCK_TIMEOUT_S):
            raise config.ConfigLockBusy("an install is running")
        refused.setattr(config, "config_lock", lock)
        busy = svc.save_component_remote("loraham-kiss-tnc", _URL_A)
    assert not busy.ok and busy.details == ["an install is running"]
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text("[remotes\n")
    with pytest.raises(config.ConfigError, match="local.toml: "):
        svc.save_component_remote("loraham-kiss-tnc", _URL_A)
    assert (tmp_path / "config" / "local.toml").read_text() == "[remotes\n"


def test_single_remote_save_propagates_to_all_consumers_and_discloses(tmp_path):
    svc = _svc(tmp_path)
    res = svc.save_component_remote("loraham-kiss-tnc", _URL_A)
    assert res.ok
    assert any("loraham-kiss-serial" in d for d in res.details)        # disclosed propagation
    cfg = _svc(tmp_path).config()                                      # fresh read
    assert cfg.remotes.get("loraham-kiss-tnc") == _URL_A
    assert cfg.remotes.get("loraham-kiss-serial") == _URL_A            # same checkout, same remote
    # clearing propagates too
    res2 = svc.save_component_remote("loraham-kiss-serial", "")
    assert res2.ok
    cfg2 = _svc(tmp_path).config()
    assert "loraham-kiss-tnc" not in cfg2.remotes and "loraham-kiss-serial" not in cfg2.remotes


@pytest.mark.parametrize("save", [
    lambda svc: svc.save_config_bundle("daemon", remotes={"loraham-daemon": _URL_A}),
    lambda svc: svc.save_component_remote("loraham-chat", _URL_A)], ids=["page", "command"])
def test_one_repository_has_one_address_also_in_two_folders(tmp_path, save):
    (tmp_path / "config").mkdir()
    res = save(_svc(tmp_path))
    assert res.ok, res.details
    assert _svc(tmp_path).config().remotes == {"loraham-daemon": _URL_A, "loraham-chat": _URL_A}


def test_bundle_save_rejects_conflicting_shared_remotes(tmp_path):
    # kiss-tnc and kiss-serial (ONE stack) share src/loraham-kiss-tnc: a submission giving
    # them different remotes is rejected whole — zero mutation.
    svc = _svc(tmp_path)
    res = svc.save_config_bundle("kiss", values={}, remotes={
        "loraham-kiss-tnc": _URL_A, "loraham-kiss-serial": _URL_B})
    assert not res.ok
    assert any("conflicting remotes" in d for d in res.details)
    assert not (tmp_path / "config" / "local.toml").exists() or \
        "fork-a" not in (tmp_path / "config" / "local.toml").read_text()


def test_bundle_save_coherent_shared_remote_applies_to_both(tmp_path):
    svc = _svc(tmp_path)
    res = svc.save_config_bundle("kiss", values={}, remotes={
        "loraham-kiss-tnc": _URL_A, "loraham-kiss-serial": _URL_A})
    assert res.ok, res.details
    cfg = _svc(tmp_path).config()
    assert cfg.remotes.get("loraham-kiss-tnc") == _URL_A
    assert cfg.remotes.get("loraham-kiss-serial") == _URL_A


def test_bundle_save_expands_single_value_to_shared_group(tmp_path):
    # Submitting the remote for ONE consumer of the shared path applies it to the whole
    # group atomically, with an explicit disclosure in the result.
    svc = _svc(tmp_path)
    res = svc.save_config_bundle("kiss", values={},
                                 remotes={"loraham-kiss-tnc": _URL_A})
    assert res.ok, res.details
    assert any("one remote" in d and "loraham-kiss-serial" in d for d in res.details)
    cfg = _svc(tmp_path).config()
    assert cfg.remotes.get("loraham-kiss-serial") == _URL_A


# --- mutation gates on legacy divergent configuration -----------------------------------------

def test_update_blocked_by_conflicting_shared_remotes(tmp_path):
    _write_conflicting_overrides(tmp_path)
    (tmp_path / "src" / "loraham-kiss-tnc").mkdir(parents=True)
    svc = _svc(tmp_path)
    res = svc.update("loraham-kiss-tnc", apply=True)
    assert not res.ok
    assert "inconsistent" in res.summary or any("conflicting effective remotes" in d
                                                for d in res.details)
    assert (tmp_path / "src" / "loraham-kiss-tnc").exists()            # zero mutation


def test_uninstall_and_clean_blocked_by_conflicting_shared_remotes(tmp_path):
    # kiss pair with divergent overrides: the shared path reaches removal (both consumers
    # targeted) and the coherence gate refuses before any capture/detach.
    _write_conflicting_overrides(tmp_path)
    dest = tmp_path / "src" / "loraham-kiss-tnc"
    dest.mkdir(parents=True)
    assert source_registry.write_record(
        Paths(runtime_root=tmp_path),
        source_registry.RegistryRecord("src/loraham-kiss-tnc", "", "pinned", "", ADOPTED_AT,
                                       "", ("loraham-kiss-tnc", "loraham-kiss-serial")))
    res = _svc(tmp_path).uninstall("kiss", apply=True)
    assert not res.ok
    assert any("conflicting effective remotes" in d for d in res.details)
    assert dest.exists()                                               # zero mutation
    res2 = _svc(tmp_path).clean("kiss", apply=True, purge=True)
    assert not res2.ok
    assert any("conflicting effective remotes" in d for d in res2.details)
    assert dest.exists()


def test_coherent_shared_remote_update_reaches_adoption(tmp_path):
    # With ONE coherent override for the whole group, the gate passes and the update
    # proceeds to the (FakeSystem-refused) adoption step — not the coherence refusal.
    _write_conflicting_overrides(tmp_path, a=_URL_A, b=_URL_A)
    svc = _svc(tmp_path)
    res = svc.update("loraham-kiss-tnc", apply=True)
    assert "inconsistent" not in res.summary
    assert not any("conflicting effective remotes" in d for d in res.details)


# --- FINAL M1: install gated on shared-source remote coherence -------------------------------

def test_install_blocked_by_conflicting_shared_remotes_zero_mutation(tmp_path):
    _write_conflicting_overrides(tmp_path)
    for sub in ("bin", "src", "build", "start", "config", "profiles", "systemd", "state",
                "logs", "docs"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    svc = _svc(tmp_path)
    for apply in (False, True):                        # planning AND mutation are gated
        res = svc.install("kiss", apply=apply)
        assert not res.ok
        assert "inconsistent" in res.summary
    assert not (tmp_path / "src" / "loraham-kiss-tnc").exists()       # zero source mutation
    assert not list((tmp_path / "state").glob("source-registry/*"))   # zero registry mutation
    assert not list((tmp_path / "state").glob("source-txn/*"))        # zero journal mutation


def test_install_adopts_each_coherent_shared_group_once(tmp_path, monkeypatch):
    # ONE adoption per shared source path — not one attempt per consumer component.
    from lhpc.core.install import Installer
    for sub in ("bin", "src", "build", "start", "config", "profiles", "systemd", "state",
                "logs", "docs"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    calls = []
    def fake_adopt(self, comp, force=False, source="pinned", pinned_expected=None,
                   locked=False):
        calls.append(comp.source.path)
        from lhpc.core.install import PlanAction
        return PlanAction("adopt", "", f"adopt {comp.id}", status="failed", detail="(fake)")
    monkeypatch.setattr(Installer, "adopt_source", fake_adopt)
    svc = _svc(tmp_path)
    assert not svc.install("kiss", apply=True).ok  # the fake adoption fails; kiss-tnc + kiss-serial share ONE path
    assert calls.count("src/loraham-kiss-tnc") == 1    # adopted once per coherent group
