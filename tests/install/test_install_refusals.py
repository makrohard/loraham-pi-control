"""`lhpc install` and `lhpc update` refusals name their remedy: a command to run, or "nothing to run here — …" with what
the operator fixes first (the refusal-remedy contract of tests/repo/test_refusal_remedy.py, which
reads the same sites)."""

import types

import pytest

from lhpc.core import binary_install as bi
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

NOTHING = "nothing to run here — "
RADIOLIB_PATH = "src/RadioLib"


def _svc(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _binary_svc(tmp_path, monkeypatch):
    # Stubs the collaborator, the host: the binary channel is published for this target.
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    return _svc(tmp_path)


def _nothing(res):
    return any(NOTHING in d for d in res.details)


def test_an_install_with_inconsistent_shared_remotes_names_the_fix_and_the_retry(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text(
        '[remotes]\nloraham-kiss-tnc = "https://github.com/fork-a/loraham-kiss-tnc.git"\n'
        'loraham-kiss-serial = "https://github.com/fork-b/loraham-kiss-tnc.git"\n')
    res = _svc(tmp_path).install("kiss", apply=True, source="dev")
    assert not res.ok and _nothing(res)
    # The retry repeats the channel asked for (finding 130): without it, it installs another one.
    assert res.next_commands == ["lhpc install kiss --source dev --yes"]


def test_an_install_under_a_foreign_auto_install_context_says_to_start_again(tmp_path):
    res = _svc(tmp_path).install("kiss", apply=True, auto_install_ctx=object())
    assert not res.ok and _nothing(res)


def test_an_install_whose_shared_consumers_disagree_names_one_selection(tmp_path, monkeypatch):
    # Stubs the collaborator, the source planner: two consumers of one checkout disagree.
    monkeypatch.setattr(ControllerService, "_plan_source_groups",
                        lambda self, items, source, **k: (None, ["shared source conflict"]))
    res = _svc(tmp_path).install("kiss", apply=True)
    assert not res.ok
    assert res.next_commands == ["lhpc install kiss --source pinned --yes"]


def test_the_shared_checkout_conflict_names_each_consumer_with_its_selection(tmp_path):
    svc = _svc(tmp_path)
    kiss = svc.stack("kiss")
    comp = next(c for c in kiss.components if c.source)
    other = types.SimpleNamespace(id="other", components=kiss.components)
    groups, conflicts = svc._plan_source_groups(
        [(kiss, comp), (other, comp)], lambda sid, _comp: "pinned" if sid == "kiss" else "dev")
    assert groups is None and len(conflicts) == 1
    assert f"kiss/{comp.id} (pinned)" in conflicts[0] and f"other/{comp.id} (dev)" in conflicts[0]


def test_an_install_whose_meshcore_identity_cannot_be_kept_says_what_to_check(tmp_path,
                                                                            monkeypatch):
    # Stubs the collaborator, the identity copy: it fails.
    monkeypatch.setattr(ControllerService, "meshcore_identity_guard",
                        lambda self, comps: "the identity file could not be copied")
    res = _svc(tmp_path).install("kiss", apply=True)
    assert not res.ok and _nothing(res)


def test_a_switch_whose_journal_cannot_be_written_names_the_retry(tmp_path, monkeypatch,
                                                                  binary_receipt):
    svc = _binary_svc(tmp_path, monkeypatch)
    binary_receipt(svc)

    def full_disk(*a, **k):
        raise bi.BinaryInstallError("could not write the binary-install journal")
    # Stubs the collaborator, the journal write: the disk is full.
    monkeypatch.setattr(bi, "open_txn", full_disk)
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok and _nothing(res)
    assert res.next_commands == ["lhpc install daemon --source pinned --yes"]


def test_a_switch_whose_checkout_cannot_be_set_aside_names_the_retry(tmp_path, monkeypatch,
                                                                     binary_receipt, stub_adopt):
    svc = _binary_svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    stub_adopt(svc)
    # Stubs the collaborators: RadioLib's checkout must be replaced, and setting it aside fails.
    monkeypatch.setattr(ControllerService, "switch_source_plan",
                        lambda self, groups, owned_files=(): ({RADIOLIB_PATH}, []))
    monkeypatch.setattr(ControllerService, "_preserve_replaced_source",
                        lambda self, txn, rel: "the switch transaction is not writable")
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok
    assert res.next_commands == ["lhpc install daemon --source pinned --yes"]


def test_a_component_id_is_told_which_stack_owns_it(tmp_path):
    """`install` adopts a whole STACK (a lone component leaves unmet build_requires and
    a broken run order); `update` refreshes ONE source. That split is deliberate — but
    `lhpc install rns-lora-interface` answered "Unknown stack" and listed stacks, when
    the id IS known, just at the other granularity."""
    svc = _svc(tmp_path)
    res = svc._unknown_stack("rns-lora-interface")
    assert res.ok is False
    assert "component of the 'reticulum' stack" in res.summary
    assert "lhpc install reticulum" in res.next_commands
    assert "lhpc update rns-lora-interface" in res.next_commands

    # The command line tool has no source, but an update of its own.
    assert "lhpc update meshtastic-cli" in svc._unknown_stack("meshtastic-cli").next_commands

    # A genuine typo still gets the stack list.
    typo = svc._unknown_stack("retikulum")
    assert "Unknown stack" in typo.summary and "lhpc list" in typo.next_commands


@pytest.mark.parametrize("comp, stack", [("meshtastic-gps", "meshtastic"), ("meshcom-gps", "meshcom"),
                                         ("meshcore-gps", "meshcore")])
def test_a_component_without_a_source_points_at_its_stack_and_lhpc_never_at_itself(tmp_path, comp, stack):
    """`lhpc update <component>` of a component with no source of its own (on the CLI's lane): the refusal names its
    stack's update and lhpc's own, never `lhpc update <component>` (that comes straight back here)."""
    svc = _svc(tmp_path)
    res = svc.update(comp, source=svc.stack_lane(comp))
    assert not res.ok and f"component of the '{stack}' stack" in res.summary
    assert res.next_commands == [f"lhpc install {stack}", f"lhpc update {stack}", "lhpc self-update"]
    assert f"lhpc install {stack}" in [d.split(": ", 1)[-1] for d in res.details]   # the detail line's command, whole
    assert not any(f"lhpc update {comp}" in d for d in res.details)


def test_the_web_client_named_as_a_stack_keeps_its_own_update(tmp_path):
    """Control (green before the fix too): the web client has no source but updates on its own (a fetched package, by
    selector), so a non-update caller still points at `lhpc update meshtastic-web`."""
    res = _svc(tmp_path).status("meshtastic-web")
    assert not res.ok and "component of the 'meshtastic' stack" in res.summary
    assert res.next_commands == ["lhpc install meshtastic", "lhpc update meshtastic-web"]
