"""Binary CHANNEL resolution + coverage predicates.

The channel is a selector beside the source lanes, never a persisted preference: declaration + platform decide
availability, a valid receipt decides "is it on binary now", and SOURCE_CHOICES stays without it
so the git planners can never see "binary"."""


import errno
import pytest
import json
import os
from pathlib import Path

from lhpc.core import binary_receipt as brx, instances, radios, runtime_fs, source_registry, stable_lane
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService
from lhpc.core.model import SourceState

_LANES = json.loads((Path(__file__).resolve().parent.parent / "data" / "require_lanes.json").read_text())
_START_GATE, _DEPS_REPORT = _LANES["start_gate"], _LANES["deps_report"]


def _stamp_inputs(path, text):
    """Write the recorded inputs where a real build puts them — beside the built artifact, whose
    directory a real build has already created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _svc(tmp_path, target="aarch64-trixie", monkeypatch=None):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    if monkeypatch is not None:
        monkeypatch.setattr(ControllerService, "binary_target", lambda self: target)
    return svc


def test_declared_stacks_offer_binary(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    for sid in ("daemon", "meshtastic", "meshcom"):
        ok, why = svc.binary_available(sid)
        assert ok and why == ""
        assert svc.allowed_channels(sid)[0] == "binary"
        assert svc.default_channel(sid) == "binary"


def test_undeclared_stack_has_no_binary(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    ok, why = svc.binary_available("kiss")
    assert not ok and "no prebuilt binary" in why
    assert svc.allowed_channels("kiss") == svc.SOURCE_CHOICES
    # No binary for this stack -> the default is the PINNED composition, never the branch tip.
    assert svc.default_channel("kiss") == "pinned"


@pytest.mark.contract
def test_default_channel_is_never_the_branch_tip(tmp_path, monkeypatch):
    """THE contract behind the image and every bare install: a default install lands on a
    composition this release proved — the published binary, else `pinned`. `dev` is reachable
    only by asking for it, so upstream pushing to a branch can never change what a fresh box
    installs."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.stacks() and svc.auto_install_rows()                  # something is checked
    for st in svc.stacks():
        assert svc.default_channel(st.id) in (svc.BINARY_CHANNEL, "pinned")
    # every stack the auto-install (and so the image builder) plans for
    for row in svc.auto_install_rows():
        assert row["default_channel"] in (svc.BINARY_CHANNEL, "pinned"), row["id"]
        assert "dev" in row["channels"]           # still offered, never the default


def test_unsupported_platform_disables_binary(tmp_path, monkeypatch):
    svc = _svc(tmp_path, target="", monkeypatch=monkeypatch)
    ok, why = svc.binary_available("daemon")
    assert not ok and "not a supported binary target" in why
    assert svc.default_channel("daemon") == "pinned"


def test_other_target_disables_binary(tmp_path, monkeypatch):
    svc = _svc(tmp_path, target="aarch64-bookworm", monkeypatch=monkeypatch)
    ok, why = svc.binary_available("daemon")
    assert not ok and "aarch64-bookworm" in why


A64, X64 = "/lib/ld-linux-aarch64.so.1", "/lib64/ld-linux-x86-64.so.2"     # the arch's ELF interpreter
TRIXIE = 'ID=debian\nVERSION_CODENAME=trixie\n'


def _box(tmp_path, arch, os_release=TRIXIE, loaders=()):
    files = {"/etc/os-release": os_release, **({"/proc/sys/kernel/arch": arch} if arch else {})}
    return ControllerService(system=FakeSystem(files=files, paths=set(loaders)).system,
                             paths=Paths(runtime_root=tmp_path))


@pytest.mark.parametrize("arch, os_release, loaders, target", [
    ("aarch64\n", TRIXIE, {A64}, "aarch64-trixie"),
    ("x86_64\n", TRIXIE, {X64}, "amd64-trixie"),
    ("x86_64\n", 'ID=ubuntu\nVERSION_CODENAME="resolute"\n', {X64}, "amd64-resolute"),
    ("aarch64\n", TRIXIE, set(), ""),                # a 32-bit OS on a 64-bit kernel (Pi 4/5): no aarch64 userland
    ("x86_64\n", TRIXIE, set(), ""),                 # an i386 userland on an amd64 kernel
    ("x86_64\n", TRIXIE, {A64}, ""),                 # only the other arch's interpreter
    ("armv7l\n", TRIXIE, {A64, X64}, ""),            # no binary is built for 32-bit Arm
    ("x86_64\n", 'ID=debian\n', {X64}, ""),         # no codename: no target
    (None, TRIXIE, {A64, X64}, ""),                   # no CPU to read
])
def test_binary_target_is_the_cpu_its_userland_and_the_codename(tmp_path, arch, os_release, loaders, target):
    assert _box(tmp_path, arch, os_release, loaders).binary_target() == target


@pytest.mark.parametrize("loaders, available, channel", [
    ({X64}, True, "binary"),
    (set(), False, "pinned"),
])
def test_a_pc_without_an_amd64_userland_installs_from_source(tmp_path, loaders, available, channel):
    svc = _box(tmp_path, "x86_64\n", loaders=loaders)
    ok, why = svc.binary_available("daemon")
    assert (ok, svc.default_channel("daemon")) == (available, channel)
    assert ("not a supported binary target" in why) == (not available)   # the platform's reason, not the stack's


def test_a_binary_install_on_a_box_that_cannot_run_it_is_pointed_to_source(tmp_path, binary_receipt):
    """A box that installed a binary before its userland was checked: the bare update stays on the binary lane and
    is refused with the source install as the next command, never another binary it cannot run."""
    svc = _box(tmp_path, "x86_64\n")
    binary_receipt(svc, "daemon")
    assert svc.stack_lane("daemon") == "binary"
    res = svc.binary_install("daemon")
    assert (res.ok, res.next_commands) == (False, ["lhpc install daemon --source pinned --yes"])
    assert "not a supported binary target" in res.summary          # refused for this platform, not for the stack


@pytest.mark.parametrize("target", ["amd64-trixie", "amd64-resolute"])
def test_a_pc_offers_the_binary_for_every_binary_stack(tmp_path, monkeypatch, target):
    svc = _svc(tmp_path, target=target, monkeypatch=monkeypatch)
    sids = [s.id for s in svc.stacks() if svc.binary_spec(s.id) is not None]
    assert {"daemon", "meshtastic", "meshcom"} <= set(sids)
    for sid in sids:
        assert svc.binary_available(sid) == (True, "") and svc.default_channel(sid) == "binary", sid
    # a target the builder does not publish for (a Debian 12 PC) gets no binary
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "amd64-bookworm")
    assert svc.binary_available("daemon") == (False, "no binary is published for amd64-bookworm")


def test_channel_choices_keep_source_choices_pure():
    # adopt_source/the git planners must never be handed "binary".
    assert ControllerService.SOURCE_CHOICES == ("pinned", "dev", "stable", "manual")
    assert ControllerService.CHANNEL_CHOICES == ("pinned", "dev", "stable", "manual", "binary")


@pytest.mark.parametrize("channel,stack,ok", [
    ("pinned", "kiss", True), ("dev", "kiss", True), ("stable", "kiss", True),
    ("binary", "daemon", True),
    ("binary", "kiss", False),          # not declared
    ("bogus", "daemon", False),      # -> "invalid source" (historical wording)
])
def test_channel_error(tmp_path, monkeypatch, channel, stack, ok):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    err = svc.channel_error(stack, channel)
    assert (err == "") is ok


def test_receipt_drives_on_binary_channel(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.on_binary_channel("daemon") is False
    binary_receipt(svc)
    assert svc.on_binary_channel("daemon") is True
    assert svc.binary_receipt_state("daemon")[0] == "valid"


def test_binary_covers_only_covered_components(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    assert svc.binary_covers("loraham-daemon") is True
    assert svc.binary_covers("radiolib") is True            # covered by the same artifact
    assert svc.binary_covers("loraham-kiss-tnc") is False   # different stack, no receipt


def test_stack_without_declaration_never_covers(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.binary_receipt_state("kiss") == ("absent", None, "")
    assert svc.binary_covers("loraham-kiss-tnc") is False


def test_superseded_receipt_is_not_on_binary_channel(tmp_path, monkeypatch, binary_receipt):
    from lhpc.core import source_registry
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    rec = brx.BinaryReceipt(**{**rec.__dict__, "registry_baseline": {"src/loraham-daemon": ""}})
    assert brx.write_receipt(svc._paths, rec)
    assert svc.on_binary_channel("daemon") is True
    source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        source_rel="src/loraham-daemon", remote="https://example.invalid/d.git",
        selector="pinned", resolved_commit="c" * 40, adopted_at=1.0, txn_id="txn-x",
        components=("loraham-daemon",)))
    assert svc.binary_receipt_state("daemon")[0] == "superseded"
    assert svc.on_binary_channel("daemon") is False
    assert svc.binary_covers("loraham-daemon") is False


def test_block_reason_only_while_on_binary(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.binary_block_reason("daemon", "build") == ""
    binary_receipt(svc)
    msg = svc.binary_block_reason("daemon", "build")
    assert "prebuilt binary" in msg and "build" in msg


def test_open_journal_makes_the_receipt_unsafe(tmp_path, monkeypatch, binary_receipt):
    """A receipt written INSIDE an unfinished transaction is not the truth yet: recovery may
    still unwind it, so status must not report the stack as binary-installed."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("daemon")[0] == "valid"
    bi.open_txn(svc._paths, "daemon", "txnO")
    svc.invalidate_snapshot()
    state, rec, why = svc.binary_receipt_state("daemon")
    assert state == "unsafe" and rec is None and "interrupted" in why
    assert svc.on_binary_channel("daemon") is False


def test_open_journal_for_another_stack_does_not_shadow_this_one(tmp_path, monkeypatch, binary_receipt):
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    bi.open_txn(svc._paths, "meshcom", "txnP")
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("daemon")[0] == "valid"


def test_committed_journal_leaves_the_receipt_authoritative(tmp_path, monkeypatch, binary_receipt):
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    bi.open_txn(svc._paths, "daemon", "txnQ")
    j, _st = bi.read_journal(svc._paths)
    assert bi.write_journal(svc._paths, {**j, "state": "committed"})
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("daemon")[0] == "valid"


def test_unreadable_journal_reads_unsafe_for_every_stack(tmp_path, monkeypatch, binary_receipt):
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    bi.journal_path(svc._paths).write_text("{broken")
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("daemon")[0] == "unsafe"


def test_retire_recovers_an_interrupted_transaction_first(tmp_path, monkeypatch, binary_receipt):
    """Retiring must act on the SETTLED install: an open transaction is recovered first, so a
    half-published artifact is never the thing that gets removed."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    bi.open_txn(svc._paths, "daemon", "txnR", old_receipt=brx.read_raw(svc._paths, "daemon"))
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon")
    assert res.ok, res.summary
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert svc.binary_receipt_state("daemon")[0] == "absent"
    assert not (tmp_path / rec.files[0]).exists()


def test_retire_refuses_on_an_unrecoverable_journal(tmp_path, monkeypatch, binary_receipt):
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    bi.journal_path(svc._paths).write_text("{broken")
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon")
    assert not res.ok and "unreadable" in res.summary


def test_forced_retire_discards_an_unrecoverable_journal(tmp_path, monkeypatch, binary_receipt):
    """`clean --purge` is the escape hatch: it must still be able to remove every trace."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    bi.journal_path(svc._paths).write_text("{broken")
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon", force=True)
    assert res.ok, res.summary
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert not (tmp_path / rec.files[0]).exists()


def test_doctor_names_a_broken_binary_install(tmp_path, monkeypatch, binary_receipt):
    """A receipt whose files are gone (a source adoption of a shared checkout displaced them —
    live-found on the Zero) reads as an ordinary source state in `status`. `doctor` is where
    that must surface, with the reason and the command that fixes it."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    (tmp_path / rec.proof_paths[0]).unlink()          # what the source adoption did
    svc.invalidate_snapshot()
    out = svc.doctor()
    line = next((d for d in out.details if "binary install unsafe" in d), "")
    assert line and "daemon" in line
    assert any("lhpc install daemon --source binary --yes" in d for d in out.details)      # bare, it may start on Manual


def test_doctor_is_quiet_for_a_healthy_binary_install(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    svc.invalidate_snapshot()
    assert not any("binary install" in d for d in svc.doctor().details)


def test_reinstall_repairs_a_drifted_receipt(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """A receipt whose artifact file vanished reads unsafe, and re-installing is the DOCUMENTED
    repair — it must not be refused (doctor points at exactly this command). Only an unreadable
    receipt blocks, because then we cannot know what the previous install owned."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    (tmp_path / rec.proof_paths[0]).unlink()
    svc.invalidate_snapshot()
    stub_pipeline(svc)
    res = svc.binary_install("daemon", apply=True)
    assert not res.ok and "DOWNLOAD-REACHED" in res.summary      # got past the receipt gate


def test_unreadable_receipt_still_blocks_a_reinstall(tmp_path, monkeypatch, stub_pipeline):
    from lhpc.core import runtime_fs
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    runtime_fs.mkdir(svc._paths, "state", "binary")
    brx.receipt_path(svc._paths, "daemon").write_text("{not json")
    svc.invalidate_snapshot()
    stub_pipeline(svc)
    res = svc.binary_install("daemon", apply=True)
    assert not res.ok and "malformed" in res.summary
    assert res.next_commands == ["lhpc clean daemon --purge --yes"]


def test_retire_removes_a_receipt_whose_file_is_gone(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    (tmp_path / rec.files[0]).unlink()
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon")
    assert res.ok, res.summary
    assert svc.binary_receipt_state("daemon")[0] == "absent"


def test_retire_still_refuses_a_modified_file(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    (tmp_path / rec.files[0]).write_bytes(b"operator edit")
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon")
    assert not res.ok and "changed since installation" in res.summary


@pytest.mark.parametrize("unhashable", ["symlink", "over-bound"])
def test_retire_refuses_a_file_it_cannot_hash(tmp_path, monkeypatch, binary_receipt, unhashable):
    """A receipt file the hash cannot read (a symlink in its place, a file over the hash bound,
    equally a mode-000 file) is NOT "gone": it is operator content in that place, so retire
    refuses as for a modified file and leaves it there."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    victim = tmp_path / rec.files[0]
    victim.unlink()
    if unhashable == "symlink":
        (tmp_path / "elsewhere").write_bytes(b"operator data")
        victim.symlink_to(tmp_path / "elsewhere")
    else:
        # The 512 MiB bound itself is the seam: a file that size is no fixture.
        monkeypatch.setattr(brx, "_MAX_HASH_BYTES", 4)
        victim.write_bytes(b"operator data")
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon")
    assert not res.ok and "changed since installation" in res.summary
    assert os.path.lexists(victim)                               # left in place


def test_retire_refuses_a_file_whose_lstat_fails(tmp_path, monkeypatch, binary_receipt):
    """A receipt leaf whose `lstat` fails with anything but ENOENT/ENOTDIR (here EIO) is not
    known to be gone: retire refuses and the leaf stays."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    victim = tmp_path / rec.files[0]
    victim.write_bytes(b"operator data")                        # still there
    monkeypatch.setattr(brx, "_MAX_HASH_BYTES", 4)               # unhashable: only lstat decides
    real_lstat = os.lstat

    def lstat(path, *a, **kw):
        if os.fspath(path) == str(victim):
            raise OSError(errno.EIO, "Input/output error", str(victim))
        return real_lstat(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    svc.invalidate_snapshot()
    res = svc.binary_retire("daemon")
    monkeypatch.setattr(os, "lstat", real_lstat)
    assert not res.ok and "changed since installation" in res.summary
    assert victim.read_bytes() == b"operator data"               # preserved


def test_retire_removes_an_owned_directory(tmp_path, monkeypatch, binary_receipt):
    """A provisioned venv is owned as a DIRECTORY (half of it is symlinks the per-file guard
    cannot touch) — retirement must take the whole thing, not leave a broken environment."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    venv = tmp_path / "build" / "tools" / "meshtastic-cli" / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "meshtastic").write_bytes(b"x")
    (venv / "python3").symlink_to("/usr/bin/python3")
    import dataclasses
    rec = dataclasses.replace(rec, owned_dirs=("build/tools/meshtastic-cli",))
    assert brx.write_receipt(svc._paths, rec)
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("daemon")[0] == "valid"     # owned_dirs round-trips
    res = svc.binary_retire("daemon")
    assert res.ok, res.summary
    assert not (tmp_path / "build" / "tools" / "meshtastic-cli").exists()


def test_receipt_with_an_escaping_owned_dir_is_unsafe(tmp_path, monkeypatch, binary_receipt):
    import json
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    p = brx.receipt_path(svc._paths, "daemon")
    d = json.loads(p.read_text())
    d["owned_dirs"] = ["../../etc"]                 # every owned dir is rmtree'd at retirement
    p.write_text(json.dumps(d))
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("daemon")[0] == "unsafe"


def test_stale_paths_never_include_what_the_new_install_owns(tmp_path, monkeypatch):
    """The previous receipt may list a venv FILE-BY-FILE while the new one owns it as a
    DIRECTORY. Those paths are not stale: displacing them deleted the CLI the very same run had
    just provisioned, and the stack then refused to start (live-found on the Zero)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    prev = ["src/loraham-daemon/loraham_daemon/daemon", "build/tools/x/.venv/bin/cli",
            "build/tools/x/.venv/pyvenv.cfg", "build/old/dropped"]
    new = ["src/loraham-daemon/loraham_daemon/daemon"]
    assert svc._stale_paths(prev, new, ["build/tools/x"]) == ["build/old/dropped"]
    # …with no owned directory, every path the new install lacks IS stale
    assert svc._stale_paths(prev, new, []) == [
        "build/old/dropped", "build/tools/x/.venv/bin/cli", "build/tools/x/.venv/pyvenv.cfg"]
    # a directory name must match on a SEGMENT boundary, never a prefix
    assert svc._stale_paths(["build/tools/xyz/f"], [], ["build/tools/x"]) == ["build/tools/xyz/f"]


def test_recovery_sweeps_staging_left_by_a_killed_run(tmp_path, monkeypatch):
    """A killed install (OOM, power cut) cannot clean up after itself, and each staging
    directory holds a whole artifact — tens of megabytes on an SD card (live-found)."""
    from lhpc.core import runtime_fs
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    runtime_fs.mkdir(svc._paths, "state")
    orphan = tmp_path / "state" / "lhpc-binary-deadbeef"
    (orphan / "stage").mkdir(parents=True)
    (orphan / "art.tar.zst").write_bytes(b"x" * 100)
    keep = tmp_path / "state" / "jobs"
    keep.mkdir()
    ok, why = svc.binary_recover()
    assert ok and why == ""
    assert not orphan.exists()
    assert keep.is_dir()                       # only our own staging prefix is swept


def test_recovery_fails_loudly_when_the_receipt_cannot_be_removed(tmp_path, monkeypatch, binary_receipt):
    """There was no receipt before the run, so the failed install's one must go. If removal
    fails, the journal and backups MUST stay — dropping them discards the only evidence a
    later attempt could converge from."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    bi.open_txn(svc._paths, "daemon", "txnZ", old_receipt=None)     # nothing to restore
    with monkeypatch.context() as m:                    # only this stub is lifted afterwards
        m.setattr(brx, "remove_receipt", lambda *a, **k: False)
        ok, why = svc.binary_recover()
    assert not ok and "receipt could not be removed" in why
    assert bi.read_journal(svc._paths)[1] == "valid"                # evidence retained
    assert svc.binary_recover()[0] is True                          # …and it converges later
    assert bi.read_journal(svc._paths)[1] == "absent"


# ---- the receipt itself: validation and supersession -------------------------------------------
def _paths(tmp_path):
    return Paths(runtime_root=tmp_path)


def _install_file(tmp_path, rel, data=b"artifact"):
    p = tmp_path
    for seg in rel.split("/")[:-1]:
        p = p / seg
    p.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_bytes(data)
    return tmp_path / rel


def _receipt(tmp_path, **over):
    rel = "src/demo/bin/demo"
    _install_file(tmp_path, rel)
    import hashlib
    base = dict(
        stack="demo", artifact_sha256="a" * 64, artifact_size=123,
        filename="demo-" + "a" * 64 + ".tar.zst", url="https://example.invalid/x.tar.zst",
        components={"demo-main": "b" * 40}, provenance={"lhpc_commit": "c" * 40},
        files=(rel,), file_hashes={rel: hashlib.sha256(b"artifact").hexdigest()},
        proof_paths=(rel,), registry_baseline={"src/demo": ""}, probe="demo 1.0",
    )
    base.update(over)
    return brx.BinaryReceipt(**base)


def _write_registry(tmp_path, source_rel, txn_id):
    rec = source_registry.RegistryRecord(
        source_rel=source_rel, remote="https://example.invalid/demo.git", selector="pinned",
        resolved_commit="d" * 40, adopted_at=1000.0, txn_id=txn_id, components=("demo-main",))
    assert source_registry.write_record(_paths(tmp_path), rec)


def test_absent_when_no_receipt(tmp_path):
    assert brx.receipt_state(_paths(tmp_path), "demo") == ("absent", None, "")


def test_valid_round_trip(tmp_path):
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    state, got, reason = brx.receipt_state(paths, "demo")
    assert state == "valid" and reason == ""
    assert got.components == rec.components and got.files == rec.files
    assert got.artifact_sha256 == rec.artifact_sha256


def test_valid_with_matching_registry_baseline(tmp_path):
    # A source record that ALREADY existed at install time is recorded as the baseline and
    # must keep reading valid while it is unchanged.
    paths = _paths(tmp_path)
    _write_registry(tmp_path, "src/demo", "txn-1")
    assert brx.write_receipt(paths, _receipt(tmp_path, registry_baseline={"src/demo": "txn-1"}))
    assert brx.receipt_state(paths, "demo")[0] == "valid"


def test_superseded_when_registry_record_appears(tmp_path):
    # baseline "" (no record at install) -> a source adoption wrote one: superseded.
    paths = _paths(tmp_path)
    assert brx.write_receipt(paths, _receipt(tmp_path))
    _write_registry(tmp_path, "src/demo", "txn-new")
    state, _rec, reason = brx.receipt_state(paths, "demo")
    assert state == "superseded" and "source channel now owns" in reason


def test_superseded_when_txn_id_differs(tmp_path):
    paths = _paths(tmp_path)
    _write_registry(tmp_path, "src/demo", "txn-1")
    assert brx.write_receipt(paths, _receipt(tmp_path, registry_baseline={"src/demo": "txn-1"}))
    _write_registry(tmp_path, "src/demo", "txn-2")          # re-adopted
    assert brx.receipt_state(paths, "demo")[0] == "superseded"


def test_supersession_is_difference_not_ordering(tmp_path):
    # Txn ids are OPAQUE: a lexically SMALLER id is still a different adoption.
    paths = _paths(tmp_path)
    _write_registry(tmp_path, "src/demo", "zzz")
    assert brx.write_receipt(paths, _receipt(tmp_path, registry_baseline={"src/demo": "zzz"}))
    _write_registry(tmp_path, "src/demo", "aaa")
    assert brx.receipt_state(paths, "demo")[0] == "superseded"


def test_missing_proof_path_is_unsafe_not_superseded(tmp_path):
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    (tmp_path / rec.proof_paths[0]).unlink()
    state, _r, reason = brx.receipt_state(paths, "demo")
    # a missing artifact file is DRIFT, not source supersession
    assert state == "unsafe" and "is gone" in reason


def test_malformed_receipt_is_unsafe_never_absent(tmp_path):
    paths = _paths(tmp_path)
    runtime_fs.mkdir(paths, "state", "binary")
    brx.receipt_path(paths, "demo").write_text("{not json")
    state, rec, reason = brx.receipt_state(paths, "demo")
    assert state == "unsafe" and rec is None and "malformed" in reason


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(version=99),
    lambda d: d.update(stack="other"),
    lambda d: d.update(artifact_sha256="short"),
    lambda d: d.update(artifact_size=0),
    lambda d: d.update(files=[]),
    lambda d: d.update(proof_paths=["not/in/files"]),
    lambda d: d.update(components={"x": 7}),
    lambda d: d.update(registry_baseline={"src/demo": 5}),
    lambda d: d.pop("installed_at"),
])
def test_structurally_invalid_receipt_is_unsafe(tmp_path, mutate):
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    d = json.loads(brx.receipt_path(paths, "demo").read_text())
    mutate(d)
    brx.receipt_path(paths, "demo").write_text(json.dumps(d))
    assert brx.receipt_state(paths, "demo")[0] == "unsafe"


def test_unsafe_registry_record_blocks_judgement(tmp_path):
    paths = _paths(tmp_path)
    _write_registry(tmp_path, "src/demo", "txn-1")
    assert brx.write_receipt(paths, _receipt(tmp_path, registry_baseline={"src/demo": "txn-1"}))
    # corrupt the ownership record: we can no longer judge the binary install either way
    source_registry.record_path(paths, "src/demo").write_text("{broken")
    state, _r, reason = brx.receipt_state(paths, "demo")
    assert state == "unsafe" and "cannot judge" in reason


def test_disappeared_registry_record_is_conservative(tmp_path):
    # Recorded baseline txn -> record REMOVED: not proof of adoption, not proof of anything.
    paths = _paths(tmp_path)
    _write_registry(tmp_path, "src/demo", "txn-1")
    assert brx.write_receipt(paths, _receipt(tmp_path, registry_baseline={"src/demo": "txn-1"}))
    source_registry.record_path(paths, "src/demo").unlink()
    state, _r, reason = brx.receipt_state(paths, "demo")
    assert state == "unsafe" and "disappeared" in reason


def test_verify_files_detects_modification(tmp_path):
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    ok, bad = brx.verify_files(paths, rec)
    assert ok and bad == []
    (tmp_path / rec.files[0]).write_bytes(b"tampered")
    ok, bad = brx.verify_files(paths, rec)
    assert not ok and bad[0]["path"] == rec.files[0]


def test_verify_files_missing_file_is_mismatch(tmp_path):
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    (tmp_path / rec.files[0]).unlink()
    ok, bad = brx.verify_files(paths, rec)
    assert not ok and bad[0]["actual"] == ""


def test_status_read_does_not_hash(tmp_path, monkeypatch):
    # The cheap read must never hash owned files (a QEMU tree on every dashboard render).
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    monkeypatch.setattr(brx, "sha256_file",
                        lambda *a, **k: pytest.fail("receipt_state must not hash files"))
    assert brx.receipt_state(paths, "demo")[0] == "valid"


def test_remove_receipt_is_idempotent(tmp_path):
    paths = _paths(tmp_path)
    assert brx.write_receipt(paths, _receipt(tmp_path))
    assert brx.remove_receipt(paths, "demo") is True
    assert brx.receipt_state(paths, "demo")[0] == "absent"
    assert brx.remove_receipt(paths, "demo") is True        # already gone


@pytest.mark.parametrize("bad", ["/etc/passwd", "../../etc/passwd", "a/../../b", "~/x"])
def test_receipt_with_escaping_paths_is_unsafe(tmp_path, bad):
    # Every listed path is DELETED at retirement — a hand-edited receipt must read UNSAFE,
    # never reach the filesystem.
    paths = _paths(tmp_path)
    rec = _receipt(tmp_path)
    assert brx.write_receipt(paths, rec)
    d = json.loads(brx.receipt_path(paths, "demo").read_text())
    d["files"] = [bad]
    d["proof_paths"] = [bad]
    brx.receipt_path(paths, "demo").write_text(json.dumps(d))
    assert brx.receipt_state(paths, "demo")[0] == "unsafe"


@pytest.mark.parametrize("mutate", [
    lambda d: d["file_hashes"].pop(d["files"][0]),          # a file with no hash
    lambda d: d["file_hashes"].update({"src/demo/extra": "a" * 64}),   # hash without a file
    lambda d: d["file_hashes"].update({d["files"][0]: "NOTHEX" + "a" * 58}),
    lambda d: d["files"].extend(d["files"]),                 # duplicate entry
])
def test_receipt_hash_set_must_match_file_set(tmp_path, mutate):
    """Retirement deletes every `files` entry while verify_files only checks hashed ones — an
    unhashed file could authorize an unverified deletion."""
    paths = _paths(tmp_path)
    assert brx.write_receipt(paths, _receipt(tmp_path))
    d = json.loads(brx.receipt_path(paths, "demo").read_text())
    mutate(d)
    brx.receipt_path(paths, "demo").write_text(json.dumps(d))
    assert brx.receipt_state(paths, "demo")[0] == "unsafe"


# ---- what status reports for a binary-installed stack ------------------------------------------
ARTIFACT_HEAD = "cd" * 20


def _install_binary(binary_receipt, svc, stack="daemon"):
    """An artifact whose every covered component was built at ARTIFACT_HEAD (not the manifest
    pins), so the head status reports can only have come from the receipt."""
    spec = svc.binary_spec(stack)
    return binary_receipt(svc, stack, commits={c: ARTIFACT_HEAD for c in spec.covers},
                          provenance={"lhpc_commit": "ee" * 20})


def _cs(svc, stack, cid):
    return svc.build_snapshot().stack(stack).components[cid]


def test_without_receipt_source_reads_missing(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    st = _cs(svc, "daemon", "loraham-daemon")
    assert st.source_state is SourceState.MISSING
    assert st.run_state.value == "not-installed"


def test_binary_receipt_gives_binary_state_and_provenance(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _install_binary(binary_receipt, svc)
    st = _cs(svc, "daemon", "loraham-daemon")
    assert st.source_state is SourceState.BINARY
    assert st.source_version == "binary@" + ("ab" * 32)[:9]
    assert st.source_head == ARTIFACT_HEAD                  # the artifact's component commit
    assert st.run_state.value != "not-installed"            # THE bug this branch prevents


def test_every_covered_component_reports_binary(tmp_path, monkeypatch, binary_receipt):
    # RadioLib has no clone at all in binary mode; it must not read "missing".
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _install_binary(binary_receipt, svc)
    assert _cs(svc, "daemon", "radiolib").source_state is SourceState.BINARY


def test_uncovered_stacks_are_untouched(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _install_binary(binary_receipt, svc)
    assert _cs(svc, "kiss", "loraham-kiss-tnc").source_state is SourceState.MISSING


def test_superseded_receipt_falls_back_to_git_probe(tmp_path, monkeypatch, binary_receipt):
    from lhpc.core import source_registry
    import dataclasses
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, dataclasses.replace(
        rec, registry_baseline={"src/loraham-daemon": ""}))   # "no source record at install"
    svc.invalidate_snapshot()
    assert _cs(svc, "daemon", "loraham-daemon").source_state is SourceState.BINARY
    source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        source_rel="src/loraham-daemon", remote="https://example.invalid/d.git",
        selector="pinned", resolved_commit="c" * 40, adopted_at=1.0, txn_id="txn-1",
        components=("loraham-daemon",)))
    svc.invalidate_snapshot()
    # receipt superseded -> the ordinary git probe answers again
    assert _cs(svc, "daemon", "loraham-daemon").source_state is not SourceState.BINARY


def test_status_versions_shows_artifact_provenance(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _install_binary(binary_receipt, svc)
    res = svc.status_versions()
    line = next(d for d in res.details if "loraham-daemon" in d)
    assert "binary" in line and "binary@" in line and "built_from=" in line


def test_status_versions_unchanged_for_source_stacks(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _install_binary(binary_receipt, svc)
    line = next(d for d in svc.status_versions().details if "loraham-kiss-tnc" in d)
    assert "pin=" in line and "tag=" in line and "binary@" not in line


# ---- the predicates a binary install flips: installed, built, blockers -------------------------
# The artifact lays down the daemon binary only — NO clone, no RadioLib — plus the receipt.
def _comp(svc, cid):
    for st in svc.stacks():
        for c in st.components:
            if c.id == cid:
                return c
    raise AssertionError(cid)


def test_is_built_is_unchanged_for_binary_artifacts(tmp_path, monkeypatch, binary_receipt):
    # The artifact lands exactly at the manifest `bin` path, so the PHYSICAL probe answers
    # "built" with no receipt involvement at all.
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    assert svc.is_built(_comp(svc, "loraham-daemon")) is True


def test_install_blocker_accepts_covered_component_without_clone(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    daemon = _comp(svc, "loraham-daemon")
    assert "not installed" in svc.install_blocker(daemon)     # nothing there yet
    binary_receipt(svc)
    assert svc.install_blocker(daemon) == ""                  # binary-covered: no clone needed


def test_install_blocker_unchanged_for_uncovered_component(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    kiss = _comp(svc, "loraham-kiss-tnc")
    assert "not installed" in svc.install_blocker(kiss)       # different stack, still source


def test_auto_install_installed_predicate_ignores_covered_clones(tmp_path, monkeypatch, binary_receipt):
    # RadioLib has NO clone in binary mode; the stack must still read "installed".
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    st = svc.stack("daemon")
    assert svc._auto_install_stack_installed(st) is False
    binary_receipt(svc)
    assert svc._auto_install_stack_installed(st) is True


@pytest.mark.needs_session
def test_a_default_auto_install_asks_the_releases_api_nothing(tmp_path, monkeypatch):
    """The default auto-install (binary where published, else pinned) installs a binary stack's published artifact,
    never a commit of its sources: it asks GitHub's releases API nothing, so a rate-limited box (the API answers 429)
    still reaches the binary install. Red before: every binary source froze the stable target first, and the run was
    refused at the plan ("exact binary resolution failed — releases could not be checked")."""
    api: list = []
    fake_run = FakeSystem.run

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] == "curl" and any("api.github.com" in a for a in argv):
            api.append(argv)
            return CommandResult(0, '{"message": "API rate limit exceeded"}\n429', "")
        if argv[0] == "git" and "for-each-ref" in argv and "refs/tags" in argv:
            return CommandResult(0, "", "")
        return fake_run(self, argv, timeout, cwd=cwd, env=env)
    monkeypatch.setattr(FakeSystem, "run", run)
    monkeypatch.setattr(stable_lane, "fetch_history", lambda run, remote, branch, paths, **kw: (tmp_path / "mirror", ""))
    installed: list = []                                     # the binary install itself is not under test here
    monkeypatch.setattr(ControllerService, "binary_install",
                        lambda self, sid, **kw: installed.append(sid) or ActionResult(False, "not under test"))
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.default_channel("daemon") == svc.BINARY_CHANNEL, svc.binary_available("daemon")
    out: list = []
    r = svc.auto_install(source="", apply=True, tests=False, emit=out.append)        # the CLI's bare form
    text = "\n".join([r.summary, *r.details, *out])
    assert "==== daemon: binary channel ====" in out and "daemon" in installed, text    # the anchor: the binary row ran
    assert "resolution failed" not in text and "releases could not be checked" not in text, text
    assert api == []
    # control: the stable lane still reads the releases, and refuses while they cannot be read
    r = _svc(tmp_path, monkeypatch=monkeypatch).auto_install(apply=True, tests=False, source="stable",
                                                            emit=lambda s: None)
    assert not r.ok and stable_lane.TRY_LATER in " ".join([r.summary, *r.details]), r
    assert api


def test_predicates_revert_when_receipt_retired(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    assert svc._auto_install_stack_installed(svc.stack("daemon")) is True
    assert brx.remove_receipt(svc._paths, "daemon")
    # without the receipt the source-dir requirement is back (RadioLib is missing)
    assert svc._auto_install_stack_installed(svc.stack("daemon")) is False


def test_build_refused_on_binary_stack(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    res = svc.build("daemon", apply=True)
    assert not res.ok and "prebuilt binary" in res.summary
    assert res.data.get("binary_channel") is True
    assert any("--source pinned" in c for c in res.next_commands)


def _binary_meshtastic_with_adopted_bridge(svc, binary_receipt):
    """meshtastic on the binary channel with its bridge adopted at the manifest pin (binary_extras.adopt's result)."""
    binary_receipt(svc, "meshtastic")
    bridge = next(c for c in svc.stack("meshtastic").components if c.id == "meshtastic-bridge")
    svc._paths.resolve_source(bridge.source.path).mkdir(parents=True)
    source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        source_rel=bridge.source.path, remote=bridge.source.remote, selector="pinned",
        resolved_commit=bridge.source.pin_commit, adopted_at=2.0, txn_id="txn-1", components=(bridge.id,)))


def test_build_of_a_binary_install_extra_is_not_refused(tmp_path, monkeypatch, binary_receipt):
    """On a binary meshtastic the bridge (binary_extras: a backend's source the artifact does not cover) builds;
    the stack build stays refused. Kill pair: meshcom-gps-relay is uncovered too but shares the covered
    meshcom-qemu tree the artifact overlays, so its build stays refused (the refusal's own reason)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _binary_meshtastic_with_adopted_bridge(svc, binary_receipt)
    plan = svc.build("meshtastic-bridge", apply=False)
    assert plan.ok and plan.summary == "Build plan for 'meshtastic-bridge': 1 component(s).", plan.summary
    assert not plan.data.get("binary_channel")
    stack = svc.build("meshtastic", apply=False)
    assert not stack.ok and "prebuilt binary" in stack.summary
    binary_receipt(svc, "meshcom")
    relay = svc.build("meshcom-gps-relay", apply=False)
    assert not relay.ok and "prebuilt binary" in relay.summary and relay.data.get("binary_channel") is True


def test_host_test_refused_on_binary_stack(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    res = svc.test("daemon", apply=True)
    assert not res.ok and "host tests" in res.summary
    assert res.data.get("skipped") == "binary-install"


def test_build_and_test_allowed_without_receipt(tmp_path, monkeypatch):
    # No receipt -> the historical behaviour must be byte-identical (these fail for the
    # ordinary "not installed" reasons, never the binary refusal).
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    for res in (svc.build("daemon", apply=False), svc.test("daemon", apply=False)):
        assert "prebuilt binary" not in res.summary


def test_web_job_refuses_build_on_binary_stack(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    _job, state, reason = svc.spawn_web_job("build", "daemon")
    assert state == "blocked" and "prebuilt binary" in reason


def test_web_job_build_of_a_binary_install_extra_passes_the_binary_gate(tmp_path, monkeypatch, binary_receipt):
    """The console's build job takes `lhpc build`'s one gate (binary_extras.build_block_reason): on a binary
    meshtastic the bridge and the web client pass it, the stack and the uncovered-but-overlaid meshcom-gps-relay
    stay refused. The build round is stubbed to stop right after the gate, so nothing spawns."""
    from lhpc.core import web_build
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _binary_meshtastic_with_adopted_bridge(svc, binary_receipt)
    monkeypatch.setattr(web_build, "round_for", lambda *a, **kw: ([], "", "past the binary gate"))
    assert svc.spawn_web_job("build", "meshtastic-bridge")[1:] == ("blocked", "past the binary gate")
    assert svc.spawn_web_job("build", "meshtastic-web")[1:] == ("blocked", "past the binary gate")   # as `lhpc build`
    _job, state, reason = svc.spawn_web_job("build", "meshtastic")
    assert state == "blocked" and "prebuilt binary" in reason
    binary_receipt(svc, "meshcom")
    _job, state, reason = svc.spawn_web_job("build", "meshcom-gps-relay")
    assert state == "blocked" and "prebuilt binary" in reason


def test_web_job_accepts_binary_channel_for_install(tmp_path, monkeypatch):
    # The web install path must accept the new channel (and still reject nonsense).
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _job, state, reason = svc.spawn_web_job("install", "kiss", source="binary")
    assert state == "blocked" and "binary channel unavailable" in reason
    _job2, state2, reason2 = svc.spawn_web_job("install", "daemon", source="bogus")
    assert state2 == "blocked" and "invalid source" in reason2


# ---- what the binary channel does to the mesh password and the firewall model -------------------
def test_hmac_applies_stays_true_but_blocks_with_reason(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    # NOT flipped to "does not apply" — the UI must show the reason
    assert svc.hmac_applies("meshcom") is True
    reason = svc.hmac_binary_block("meshcom")
    assert "NO mesh password" in reason and "open auth" in reason


def test_hmac_apply_start_refused(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    res = svc.hmac_apply_start("meshcom", "enable")
    assert not res.ok and res.data.get("binary_channel") is True
    assert any("--source pinned" in c for c in res.next_commands)


def test_hmac_cli_refused(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    lines = []
    assert svc.hmac_apply_cli("meshcom", "enable", lines.append) == 1
    assert any("NO mesh password" in ln for ln in lines)


def test_hmac_driver_refused_authoritatively(tmp_path, monkeypatch, binary_receipt):
    # The shared step runner gates too — a CLI/web-only check could be bypassed.
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    lines = []
    assert svc._hmac_run_steps("meshcom", "enable", "f" * 32, lines.append) == 1
    assert any("refused" in ln and "NO mesh password" in ln for ln in lines)


def test_hmac_set_secret_enable_refused_disable_allowed(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    assert svc.hmac_set_secret("meshcom", "enable").ok is False
    # `disable` is what the binary install itself performs — it must stay available
    assert "NO mesh password" not in svc.hmac_set_secret("meshcom", "disable").summary


def test_hmac_unblocked_without_receipt(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_binary_block("meshcom") == ""


def _bridge_scope(svc):
    """Resolve the meshcom bridge listener's firewall scope directly — a loopback-bound
    listener is not offered as a selectable candidate row, but its AUTH classification is what
    the exposure model reasons with."""
    st = svc.stack("meshcom")
    for comp in st.components:
        for ep in comp.endpoints:
            if ep.kind == "tcp" and ep.role == "listener" and ep.firewall:
                return svc._fw_resolve_scope(st, comp, ep)
    return None


def test_bridge_listener_is_password_auth_on_source(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    ep = _bridge_scope(svc)
    assert ep is not None and ep["auth"] == "password"


def test_bridge_listener_is_open_auth_on_binary(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    ep = _bridge_scope(svc)
    assert ep is not None and ep["auth"] == "none"


def test_clean_force_retires_binary(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc, "meshcom")
    proof = tmp_path / svc.binary_spec("meshcom").proof_paths[0]
    assert proof.exists()
    assert svc.clean("meshcom", apply=True, purge=True).ok
    assert not proof.exists()
    assert brx.receipt_state(svc._paths, "meshcom")[0] == "absent"


def test_uninstall_retires_binary(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    proof = tmp_path / svc.binary_spec("daemon").proof_paths[0]
    assert proof.exists()
    res = svc.uninstall("daemon", apply=True)
    assert not proof.exists()
    assert brx.receipt_state(svc._paths, "daemon")[0] == "absent"
    assert any("binary" in d for d in res.details)


def test_uninstall_of_a_component_keeps_the_binary_install(tmp_path, monkeypatch, binary_receipt):
    """A COMPONENT target never retires the whole stack's binary install."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    proof = tmp_path / svc.binary_spec("daemon").proof_paths[0]
    res = svc.uninstall("loraham-daemon", apply=True)
    assert res.details and not [d for d in res.details if "[binary]" in d], res.details
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid" and proof.exists()


def test_bare_uninstall_retires_the_binary_install(tmp_path, monkeypatch, binary_receipt, capsys):
    """`lhpc uninstall --yes` (no target = all), through the CLI's own apply flow, retires every
    stack's binary install as the named uninstall does — its files are not met as sources without a
    record."""
    from lhpc.adapters.cli.main import _apply_flow
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    binary_receipt(svc, "meshtastic")
    proofs = [tmp_path / svc.binary_spec(s).proof_paths[0] for s in ("daemon", "meshtastic")]
    rc = _apply_flow(lambda a: svc.uninstall("", apply=a), yes=True)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert [brx.receipt_state(svc._paths, s)[0] for s in ("daemon", "meshtastic")] == ["absent", "absent"], out
    assert not [p for p in proofs if p.exists()] and out.count("[binary]") == 2, out
    assert "no ownership record" not in out


@pytest.mark.parametrize("mode", ["bare", "named", "preview", "locked"])
def test_uninstall_refuses_a_running_sourceless_component_of_a_binary_stack(
        tmp_path, monkeypatch, binary_receipt, mode):
    """A binary stack's GPS bridge declares no source; uninstall's running checks must still see it
    before the binary is retired under it — bare, named, the preview, and the recheck under the
    locks ([locked]: the bridge starts after the preflight). Refused, receipt and files kept."""
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    fake = FakeSystem()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    bridge = [svc.stack("meshtastic").component("meshtastic-gps").process.exec_path, "-m",
              "lhpc.adapters.cli.main", "_gps-bridge", "meshtastic", "--state",
              f"{tmp_path}/state/gps/meshtastic"]
    binary_receipt(svc, "meshtastic")
    proof = tmp_path / svc.binary_spec("meshtastic").proof_paths[0]
    if mode == "locked":
        real = svc._op_seam
        def seam(p):
            if p == "uninstall-preflight":
                fake.cmdlines_data[2001] = bridge
            return real(p)
        monkeypatch.setattr(svc, "_op_seam", seam)
    else:
        fake.cmdlines_data[2001] = bridge
    res = svc.uninstall("" if mode == "bare" else "meshtastic", apply=mode != "preview")
    assert not res.ok and ("started while" if mode == "locked" else "running") in res.summary, res
    assert any("meshtastic-gps" in d for d in res.details), res.details
    assert brx.receipt_state(svc._paths, "meshtastic")[0] == "valid" and proof.exists()


def _interrupted_meshcom_install(svc, monkeypatch, binary_receipt):
    """A MeshCom binary install interrupted after it journalled the previous mesh password and
    blanked the setting; every `binary_recover()` result is recorded."""
    from lhpc.core import binary_install as bi
    binary_receipt(svc, "meshcom")
    bi.open_txn(svc._paths, "meshcom", "txn-h4", old_receipt=None,
                auth={"param": "password_file", "previous": {"meshcom@r1": "config/secrets/prev_pw"}})
    assert svc.save_config_bundle("meshcom", values={"password_file": ""},
                                  _allow_managed_params=frozenset({"password_file"})).ok
    seen, real = [], ControllerService.binary_recover
    monkeypatch.setattr(ControllerService, "binary_recover",
                        lambda self, **kw: seen.append(real(self, **kw)) or seen[-1])
    return seen


def test_uninstall_recovering_an_interrupted_install_restores_the_mesh_password(
        tmp_path, monkeypatch, binary_receipt):
    """H4 (red before: the recovery's save met uninstall's own SHARED config guard, ConfigLockBusy
    after 15 s, and the forced retire then dropped the journal with the password still blank)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    seen = _interrupted_meshcom_install(svc, monkeypatch, binary_receipt)
    svc.uninstall("meshcom", apply=True)
    assert seen == [(True, "")]
    svc._invalidate_config()
    hc = svc._hmac_component("meshcom")
    assert svc._resolved_param_value("meshcom", "run", hc.id, "password_file") == "config/secrets/prev_pw"


def test_clean_purge_recovering_an_interrupted_install_recovers_under_its_own_lock(
        tmp_path, monkeypatch, binary_receipt):
    """H4 (red before: the same ConfigLockBusy under clean's SHARED config guard)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    seen = _interrupted_meshcom_install(svc, monkeypatch, binary_receipt)
    svc.clean("meshcom", apply=True, purge=True)
    assert seen == [(True, "")]


def test_clean_keeps_the_binary_when_a_component_started_mid_flight(tmp_path, monkeypatch, binary_receipt):
    """`clean` retires the artifact FORCEFULLY, so it must happen only after the authoritative
    post-lock running recheck — otherwise a start that slipped in loses its binary and the
    clean then aborts with nothing else done."""
    from lhpc.core.model import RunState
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    proof = tmp_path / svc.binary_spec("daemon").proof_paths[0]
    real = svc.build_snapshot

    def _started(fresh=False):
        snap = real(fresh=fresh)
        if fresh:                                  # the UNDER-LOCK read sees it running
            for ss in snap.stacks:
                for cid, cs in ss.components.items():
                    if cid == "loraham-daemon":
                        cs.run_state = RunState.RUNNING
        return snap
    monkeypatch.setattr(svc, "build_snapshot", _started)
    res = svc.clean("daemon", apply=True, purge=True)
    assert not res.ok and "started while" in res.summary
    assert proof.exists()                          # ZERO mutation
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"


def test_interrupted_install_restores_the_mesh_password(tmp_path, monkeypatch):
    """The install switches meshcom to open auth BEFORE downloading. The journal is opened
    first and carries the previous value, so an interrupted run puts password auth back —
    the crash used to leave the bridge open with nothing to recover from."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    r = svc.hmac_set_secret("meshcom", "enable")
    assert r.ok, r.summary
    before = svc._resolved_param_value("meshcom", "run",
                                       svc._hmac_component("meshcom").id, "password_file")
    assert before
    # exactly what binary_install does before touching anything else
    bi.open_txn(svc._paths, "meshcom", "txnH", old_receipt=None,
                auth={"param": "password_file", "previous": {"meshcom@r1": before}})
    assert svc.save_config_bundle("meshcom", values={"password_file": ""},
                                  _allow_managed_params=frozenset({"password_file"})).ok
    svc.invalidate_snapshot()
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == ""
    ok, why = svc.binary_recover()                    # …the box comes back up
    assert ok, why
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id,
                                     "password_file") == before
    assert bi.read_journal(svc._paths)[1] == "absent"


@pytest.mark.parametrize("err", ["tar", "containment", "value", "settings"])
def test_any_extraction_error_unwinds_the_transaction(tmp_path, monkeypatch, stub_pipeline, err):
    """A corrupt stream after the sha check (tarfile), an escaping path (containment), settings that
    do not read any more or any other error is a failed install like any other: typed result, journal
    closed, mesh password back."""
    import tarfile

    from lhpc.core import binary_install as bi
    from lhpc.core.paths import PathContainmentError
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_set_secret("meshcom", "enable").ok
    before = svc._resolved_param_value("meshcom", "run",
                                       svc._hmac_component("meshcom").id, "password_file")
    assert before
    # meshcom's run scripts need the pinned clone; a real clone needs a remote, so the adoption
    # is stubbed as a collaborator that succeeds.
    from lhpc.core.install import Installer
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc, download=lambda entry, path: None)
    def broken(*a, **k):
        if err == "settings":
            (tmp_path / "config" / "local.toml").write_text("[operator\n")
            svc.config()                       # refused within the install
        raise (tarfile.ReadError("unexpected end of data") if err == "tar"
               else PathContainmentError("escapes the runtime root") if err == "containment"
               else ValueError("bad member header"))
    monkeypatch.setattr(bi, "validate_and_extract", broken)
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and res.data.get("binary_failed")
    assert bi.read_journal(svc._paths)[1] == "absent"
    svc.invalidate_snapshot()
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == before


@pytest.mark.parametrize("spoiled", [False, True], ids=["settings read", "settings go bad"])
def test_unexpected_error_after_publish_unwinds_everything(tmp_path, monkeypatch, stub_pipeline, spoiled):
    """A programming error past publish (here: the receipt builder) is unwound like a typed
    failure: published files gone, previous receipt state unchanged, mesh password back. While the
    settings do not read, the password waits for the next recovery and the error is still named."""
    import os

    from lhpc.core import binary_install as bi
    from lhpc.core.install import Installer
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_set_secret("meshcom", "enable").ok
    before = svc._resolved_param_value("meshcom", "run",
                                       svc._hmac_component("meshcom").id, "password_file")
    receipt_before = svc.binary_receipt_state("meshcom")[0]
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc, download=lambda entry, path: None)
    spec = svc.binary_spec("meshcom")
    files = sorted({*spec.proof_paths, *(next(iter(a)) for a in spec.probes)})
    new = [f for f in files if not (tmp_path / f).exists()]
    assert new                                            # at least one file this run creates

    def stage(tar, stage_dir, roots):
        for rel in files:
            os.makedirs(os.path.dirname(os.path.join(stage_dir, rel)), exist_ok=True)
            with open(os.path.join(stage_dir, rel), "w") as fh:
                fh.write("staged")
        return files
    monkeypatch.setattr(bi, "validate_and_extract", stage)
    monkeypatch.setattr(bi, "run_probe", lambda paths, argv: "ok")
    monkeypatch.setattr(ControllerService, "_binary_provision", lambda self, *a: [])

    local = tmp_path / "config" / "local.toml"

    def broken(*a, **k):
        if spoiled:
            local.write_text("[operator\n")
        raise KeyError("components")
    monkeypatch.setattr(bi, "build_receipt", broken)
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and res.data.get("binary_failed") and "KeyError" in res.data["unexpected"]
    assert not any((tmp_path / f).exists() for f in new)
    if spoiled:
        assert bi.read_journal(svc._paths)[1] != "absent"
        local.write_text("")
        assert svc.binary_recover(sources_locked=True)[0]                # as the next install does
    assert bi.read_journal(svc._paths)[1] == "absent"
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("meshcom")[0] == receipt_before
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == before


@pytest.mark.parametrize("hostile", ["stderr", "repr"])
def test_a_failing_diagnostic_never_skips_the_unwind(tmp_path, monkeypatch, stub_pipeline,
                                                     hostile):
    """The diagnostic of an unexpected error runs AFTER the unwind and cannot raise: a broken
    stderr or an exception whose __repr__/__str__ raises still restores the journal, the files
    and the mesh password, and the typed failure is returned."""
    import os
    import sys

    from lhpc.core import binary_install as bi
    from lhpc.core.install import Installer
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_set_secret("meshcom", "enable").ok
    before = svc._resolved_param_value("meshcom", "run",
                                       svc._hmac_component("meshcom").id, "password_file")
    receipt_before = svc.binary_receipt_state("meshcom")[0]
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc, download=lambda entry, path: None)
    spec = svc.binary_spec("meshcom")
    files = sorted({*spec.proof_paths, *(next(iter(a)) for a in spec.probes)})
    new = [f for f in files if not (tmp_path / f).exists()]
    assert new

    def stage(tar, stage_dir, roots):
        for rel in files:
            os.makedirs(os.path.dirname(os.path.join(stage_dir, rel)), exist_ok=True)
            with open(os.path.join(stage_dir, rel), "w") as fh:
                fh.write("staged")
        return files
    monkeypatch.setattr(bi, "validate_and_extract", stage)
    monkeypatch.setattr(bi, "run_probe", lambda paths, argv: "ok")
    monkeypatch.setattr(ControllerService, "_binary_provision", lambda self, *a: [])

    class Hostile(Exception):
        def __repr__(self):
            raise RuntimeError("hostile __repr__")

        def __str__(self):
            raise RuntimeError("hostile __str__")

    class ClosedStderr:
        def write(self, *a, **k):
            raise ValueError("I/O operation on closed file")

        def flush(self):
            raise ValueError("I/O operation on closed file")

    def broken(*a, **k):
        raise (KeyError("components") if hostile == "stderr" else Hostile())
    monkeypatch.setattr(bi, "build_receipt", broken)
    if hostile == "stderr":
        monkeypatch.setattr(sys, "stderr", ClosedStderr())
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and res.data.get("binary_failed") and res.data.get("rolled_back")
    assert res.data["unexpected"] == ("KeyError" if hostile == "stderr" else "Hostile")
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert not any((tmp_path / f).exists() for f in new)
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("meshcom")[0] == receipt_before
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == before


@pytest.mark.no_default_hardware
def test_a_password_saved_before_the_hardware_list_never_blocks_the_binary_install(tmp_path, monkeypatch, stub_pipeline):
    # an upgraded box: meshcom.toml of an older version names the password file, and no instance reads it
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "stacks" / "meshcom.toml").write_text('password_file = "{runtime}/config/secrets/xr_pw"\n')
    stub_pipeline(svc, download=lambda entry, path: None)
    monkeypatch.setattr(bi, "validate_and_extract", lambda tar, stage_dir, roots: [])
    monkeypatch.setattr(bi, "move_clones", lambda *a: ([], "the step after the password"))
    res = svc.binary_install("meshcom", apply=True)
    assert "the step after the password" in " ".join([res.summary, *res.details]), (res.summary, res.details)


def test_failed_password_switch_unwinds_through_the_common_path(tmp_path, monkeypatch,
                                                                stub_pipeline):
    from lhpc.core import binary_install as bi
    from lhpc.core.install import Installer
    from lhpc.core.service_base import ActionResult
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_set_secret("meshcom", "enable").ok
    before = svc._resolved_param_value("meshcom", "run",
                                       svc._hmac_component("meshcom").id, "password_file")
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc)
    real_save = ControllerService.save_config_bundle

    def save(self, sid, values=None, **k):
        if values == {"password_file": ""}:                # only the switch-off is refused
            return ActionResult(False, "config write refused")
        return real_save(self, sid, values=values, **k)
    monkeypatch.setattr(ControllerService, "save_config_bundle", save)
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and res.data.get("binary_failed") and res.data.get("rolled_back")
    assert "DOWNLOAD-REACHED" not in res.summary
    assert bi.read_journal(svc._paths)[1] == "absent"
    svc.invalidate_snapshot()
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == before

@pytest.mark.parametrize("where", ["after_switch", "after_publish"])
def test_ctrl_c_inside_the_transaction_unwinds_now(tmp_path, monkeypatch, stub_pipeline, where):
    """A KeyboardInterrupt between open_txn and commit (the step after the mesh-password switch,
    or a step after publish) unwinds NOW, not at the next command: journal closed, published
    files gone, previous receipt state and mesh password back. The interrupt itself propagates
    unchanged."""
    import os

    from lhpc.core import binary_install as bi
    from lhpc.core.install import Installer
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_set_secret("meshcom", "enable").ok
    before = svc._resolved_param_value("meshcom", "run",
                                       svc._hmac_component("meshcom").id, "password_file")
    receipt_before = svc.binary_receipt_state("meshcom")[0]
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    spec = svc.binary_spec("meshcom")
    files = sorted({*spec.proof_paths, *(next(iter(a)) for a in spec.probes)})
    new = [f for f in files if not (tmp_path / f).exists()]
    assert new

    def interrupt(*a, **k):
        raise KeyboardInterrupt
    if where == "after_switch":
        stub_pipeline(svc, download=interrupt)
    else:
        stub_pipeline(svc, download=lambda entry, path: None)

        def stage(tar, stage_dir, roots):
            for rel in files:
                os.makedirs(os.path.dirname(os.path.join(stage_dir, rel)), exist_ok=True)
                with open(os.path.join(stage_dir, rel), "w") as fh:
                    fh.write("staged")
            return files
        monkeypatch.setattr(bi, "validate_and_extract", stage)
        monkeypatch.setattr(bi, "run_probe", lambda paths, argv: "ok")
        monkeypatch.setattr(ControllerService, "_binary_provision", lambda self, *a: [])
        monkeypatch.setattr(bi, "build_receipt", interrupt)
    with pytest.raises(KeyboardInterrupt):
        svc.binary_install("meshcom", apply=True)
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert not any((tmp_path / f).exists() for f in new)
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("meshcom")[0] == receipt_before
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == before


def _fail_past_publish(svc, tmp_path, monkeypatch, stub_pipeline, receipt_step):
    """Stage meshcom's proof and probe files, publish them, and let `receipt_step` replace the
    receipt builder (the first step past publish). Returns the files this run creates."""
    import os

    from lhpc.core import binary_install as bi
    from lhpc.core.install import Installer
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc, download=lambda entry, path: None)
    spec = svc.binary_spec("meshcom")
    files = sorted({*spec.proof_paths, *(next(iter(a)) for a in spec.probes)})

    def stage(tar, stage_dir, roots):
        for rel in files:
            os.makedirs(os.path.dirname(os.path.join(stage_dir, rel)), exist_ok=True)
            with open(os.path.join(stage_dir, rel), "w") as fh:
                fh.write("staged")
        return files
    monkeypatch.setattr(bi, "validate_and_extract", stage)
    monkeypatch.setattr(bi, "run_probe", lambda paths, argv: "ok")
    monkeypatch.setattr(ControllerService, "_binary_provision", lambda self, *a: [])
    monkeypatch.setattr(bi, "build_receipt", receipt_step)
    new = [f for f in files if not (tmp_path / f).exists()]
    assert new
    return new


def test_a_failing_traceback_print_is_one_line_and_changes_no_outcome(tmp_path, monkeypatch,
                                                                      stub_pipeline, capsys):
    """The traceback of an unexpected error is a diagnostic beside the failure: when printing it
    fails, one line says so and the typed, rolled-back failure is returned unchanged."""
    import traceback

    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)

    def broken(*a, **k):
        raise KeyError("components")

    def print_exc(*a, **k):
        raise RuntimeError("no terminal")
    new = _fail_past_publish(svc, tmp_path, monkeypatch, stub_pipeline, broken)
    monkeypatch.setattr(traceback, "print_exc", print_exc)
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and res.data.get("binary_failed") and res.data.get("rolled_back")
    assert res.data["unexpected"] == "KeyError"
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert not any((tmp_path / f).exists() for f in new)
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and "binary install of 'meshcom'" in lines[0], lines
    assert lines[0].endswith(": RuntimeError: no terminal"), lines


def test_a_failing_unwind_after_ctrl_c_is_one_line_and_the_interrupt_propagates(
        tmp_path, monkeypatch, stub_pipeline, capsys):
    """Ctrl-C past publish runs the unwind; when the unwind itself raises, one line says so and
    the operator's interrupt — the same object — propagates; the journal stays open for the next
    command, which restores the previous install."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    receipt_before = svc.binary_receipt_state("meshcom")[0]
    ctrl_c = KeyboardInterrupt()
    interrupted = []
    real_recover = ControllerService.binary_recover

    def interrupt(*a, **k):
        interrupted.append(True)
        raise ctrl_c

    def recover(self, **kw):
        if interrupted:                       # only the unwind after the Ctrl-C fails
            raise OSError(5, "I/O error")
        return real_recover(self, **kw)
    new = _fail_past_publish(svc, tmp_path, monkeypatch, stub_pipeline, interrupt)
    monkeypatch.setattr(ControllerService, "binary_recover", recover)
    with pytest.raises(KeyboardInterrupt) as got:
        svc.binary_install("meshcom", apply=True)
    assert got.value is ctrl_c
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and "binary install of 'meshcom'" in lines[0], lines
    assert lines[0].endswith(": OSError: [Errno 5] I/O error"), lines
    assert bi.read_journal(svc._paths)[1] != "absent"          # left for the next command
    monkeypatch.setattr(ControllerService, "binary_recover", real_recover)
    # the next binary install recovers under its source locks (the journal holds the moved checkout)
    ok, why = svc.binary_recover(sources_locked=True)
    assert ok, why
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert not any((tmp_path / f).exists() for f in new)
    svc.invalidate_snapshot()
    assert svc.binary_receipt_state("meshcom")[0] == receipt_before


def test_committed_transaction_keeps_open_auth(tmp_path, monkeypatch):
    """Past the commit point the NEW install is the truth: recovery must NOT put the password
    back (the installed firmware has none)."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.hmac_set_secret("meshcom", "enable").ok
    prev = svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file")
    bi.open_txn(svc._paths, "meshcom", "txnI", auth={"param": "password_file",
                                                     "previous": {"meshcom@r1": prev}})
    assert svc.save_config_bundle("meshcom", values={"password_file": ""},
                                  _allow_managed_params=frozenset({"password_file"})).ok
    j, _st = bi.read_journal(svc._paths)
    assert bi.write_journal(svc._paths, {**j, "state": "committed"})
    ok, why = svc.binary_recover()
    assert ok, why
    svc.invalidate_snapshot()
    assert svc._resolved_param_value("meshcom", "run",
                                     svc._hmac_component("meshcom").id, "password_file") == ""


def test_welcome_banner_does_not_call_a_binary_install_an_unmanaged_tree(tmp_path, monkeypatch, binary_receipt):
    """A binary artifact publishes INTO the component's source path and adopts no source, so there
    is no ownership record by design. Calling that an "unmanaged tree" told the operator to "move
    it away or Clean" — which would destroy a working binary install (live-found on a fresh Zero)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc)
    assert brx.write_receipt(svc._paths, rec)
    # the artifact's own file under the daemon's source path, with NO registry record
    src = tmp_path / "src" / "loraham-daemon" / "loraham_daemon"
    src.mkdir(parents=True, exist_ok=True)
    (src / "loraham_daemon").write_bytes(b"ELF")
    svc.invalidate_snapshot()
    assert svc.auto_install_welcome() is None, "a covered binary install is a managed install"


def test_welcome_banner_still_flags_a_truly_unmanaged_tree(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    d = tmp_path / "src" / "loraham-daemon"
    d.mkdir(parents=True)
    (d / "somebody-elses-checkout").write_text("x")
    svc.invalidate_snapshot()
    w = svc.auto_install_welcome()
    assert w and w["fresh"] is False and "unmanaged tree" in w["recovery"]


def _unmet(svc, sid):
    g = svc.deps_report(sid)
    return {d.label for d in g["system"] + g["build"] if not d.satisfied}


def test_binary_channel_drops_build_only_prerequisites(tmp_path, monkeypatch, binary_receipt):
    """`build` is REFUSED on the binary channel, so demanding its inputs is asking the operator
    for something they cannot act on. A fresh Zero was told to install a RadioLib checkout and
    PlatformIO for stacks it had just installed as binaries (live-found)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    before = _unmet(svc, "daemon")
    assert any("radiolib source checkout" in lbl for lbl in before)
    binary_receipt(svc)
    svc.invalidate_snapshot()
    after = _unmet(svc, "daemon")
    assert not any("radiolib source checkout" in lbl for lbl in after), after
    # the daemon's system rows are build tools and -dev probes (`sources` = the source lanes): the binary needs none
    # of them, its install checked the artifact's own runtime packages
    assert after == set(), after


def test_binary_daemon_deps_report_is_the_artifact_view(tmp_path, monkeypatch, binary_receipt):
    """The binary daemon (radiolib + libch341, never started; a valid receipt, no source checkout, every command and
    header absent): `deps_report("daemon")` compared WHOLE, every DepItem whole, to the literal
    (tests/data/require_lanes.json `deps_report`): no system row (each is a build tool or -dev probe of the source
    lanes), the one radiolib checkout item satisfied by the artifact, no runtime row."""
    import dataclasses
    import shutil
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None)
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    binary_receipt(svc)
    svc.invalidate_snapshot()
    report = {k: [dataclasses.asdict(d) for d in v] for k, v in svc.deps_report("daemon").items()}
    assert report == _DEPS_REPORT["daemon"]["binary"]


def test_binary_channel_separates_build_tools_from_artifact_delivered_runtime_deps(tmp_path, monkeypatch, binary_receipt):
    """The dependency report and the START gate must classify a provisioned requirement the SAME
    way: a pure BUILD tool the artifact never ships is irrelevant on the binary channel,
    while a path the receipt OWNS is a real, missing runtime dependency — cheap receipt validation
    only restats proof paths, so nothing else would notice it is gone."""
    import shutil
    real_which = shutil.which                   # socat absent through the files' which seam, not the host's PATH
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "socat" else real_which(n, *a, **k))
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    _QEMU = "qemu-system-xtensa (headless"      # PROVISIONED *and* a receipt proof path
    _PIO = "PlatformIO CLI"                     # PROVISIONED build tool, never shipped
    before = _unmet(svc, "meshcom")
    assert any(lbl.startswith(_QEMU) for lbl in before), before    # rule-10: a dependency label's name; its version text varies

    binary_receipt(svc, "meshcom")
    svc.invalidate_snapshot()
    assert svc.on_binary_channel("meshcom")
    report = [d for g in svc.deps_report("meshcom").values() for d in g]
    after = [d.label for d in report if not d.satisfied]

    assert not any(lbl.startswith(_PIO) for lbl in after), after    # rule-10: absence over a namespace; no value is compared by its prefix; build-only -> irrelevant
    comp_q = next(c for c in svc.stack("meshcom").components if c.id == "meshcom-qemu")
    pio_req = next(r for r in comp_q.requires if (r.note or "").startswith(_PIO))
    assert svc.binary_requirement_class("meshcom-qemu", pio_req) == "irrelevant"
    qemu = next(d for d in report if d.label.startswith(_QEMU))
    assert not qemu.satisfied                                         # artifact-owned -> still real
    assert "reinstall the binary artifact" in qemu.detail
    assert qemu.install_cmd == "lhpc install meshcom --source binary --yes"

    # ...and the start gate says exactly the same thing, with the same command.
    blocking = svc.start_blocking_requirements(comp_q)
    qreq = next(r for r in blocking if (r.note or "").startswith("binary-managed runtime"))
    assert qreq.install == qemu.install_cmd
    assert not any((r.note or "").startswith("PlatformIO") for r in blocking)    # rule-10: absence over a namespace; no value is compared by its prefix
    socat = next(r for r in comp_q.requires if r.cmd == "socat")    # a runtime command: holds on every lane
    assert [d.install_cmd for d in report if d.install_cmd == socat.install and not d.satisfied] == [socat.install]
    #                                                        ^ plain runtime requirements untouched (one per install key)
    assert not any("pixman" in lbl for lbl in after), after  # a -dev probe holds on the source lanes only (`sources`)


def test_source_channel_still_demands_its_build_inputs(tmp_path, monkeypatch):
    """The suppression is conditional — a source-channel stack must still be told what it needs."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert any("radiolib source checkout" in lbl for lbl in _unmet(svc, "daemon"))
    assert any(lbl.startswith("qemu-system-xtensa (headless")    # rule-10: a dependency label's name; its version text varies
               for lbl in _unmet(svc, "meshcom"))


def test_is_installed_rests_on_the_receipt_not_on_a_lucky_directory(tmp_path, monkeypatch, binary_receipt):
    """Every artifact today happens to create something under the main source path, so the
    directory probe is accidentally right. Make it intentional: with a valid receipt the stack is
    installed even if no source directory exists at all."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    assert svc.is_installed("daemon") is False
    binary_receipt(svc)
    svc.invalidate_snapshot()
    assert svc.is_installed("daemon") is True


def test_doctor_counts_binary_covered_sources_as_provided_not_missing(tmp_path, monkeypatch, binary_receipt):
    """A binary-covered component has no checkout BY DESIGN. Counting it as a missing source made
    a healthy binary install read half-installed (live-found on a fresh box)."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    before = next(d for d in svc.doctor().details if "configured sources" in d)
    assert "missing" in before
    binary_receipt(svc)
    svc.invalidate_snapshot()
    after = next(d for d in svc.doctor().details if "configured sources" in d)
    assert "provided by a binary artifact" in after


def test_prune_empty_dirs_clears_a_whole_emptied_tree(tmp_path, monkeypatch):
    """Retiring an artifact must leave no empty skeleton behind: a parent is tried only after
    its children (live-found — build/tools/meshtasticd/web/i18n/locales survived a retire).
    Shared and non-empty directories stay, and so does the runtime root's own top level."""
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rels = ["build/tools/mt/web/i18n/locales/de.json",      # short name, deep
            "build/tools/mt/web/static/a-very-long-file-name.js",   # long name, shallower
            "build/tools/mt/bin/mt",
            "src/checkout/keep/binary-file"]                # sits next to a foreign file
    for rel in rels:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    (tmp_path / "src/checkout/keep/NOT-OURS").write_bytes(b"x")
    (tmp_path / "build/tools/other").mkdir(parents=True, exist_ok=True)
    for rel in rels:
        (tmp_path / rel).unlink()
    svc._prune_empty_dirs(rels)
    assert not (tmp_path / "build/tools/mt").exists()        # the whole emptied tree is gone
    assert (tmp_path / "src/checkout/keep").is_dir()         # foreign file -> untouched
    assert (tmp_path / "build/tools/other").is_dir()         # sibling -> untouched
    assert (tmp_path / "build").is_dir()                     # runtime skeleton -> never pruned


def test_start_gate_uses_the_shared_classifier(tmp_path, monkeypatch, binary_receipt):
    """`start_blocking_requirements()` returns real `Requirement` objects (downstream renderers
    depend on that) and drops only what the shared classifier calls irrelevant — judged from
    the receipt of a real meshcom artifact, over meshcom-qemu's own declared requirements."""
    from lhpc.core.lifecycle import Lifecycle
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    rec = binary_receipt(svc, "meshcom")
    comp = _comp(svc, "meshcom-qemu")
    owned = next(r for r in comp.requires
                 if r.provisioned and r.check_file.endswith("/qemu-system-xtensa"))
    build_only = next(r for r in comp.requires if r.provisioned and r.check_file.endswith("/pio"))
    plain = next(r for r in comp.requires if not r.provisioned and r.cmd == "socat")   # holds on every lane
    assert any(f.endswith("/qemu-system-xtensa") for f in rec.files)   # the artifact SHIPS qemu
    # Stubbed as a collaborator: `missing_requirements` consults the host's own filesystem and
    # PATH, and this box may or may not carry socat or a `pio` — the gate's verdict on
    # exactly these three is the subject, not what this host has installed.
    monkeypatch.setattr(Lifecycle, "missing_requirements",
                        lambda self, c: [owned, build_only, plain])
    out = svc.start_blocking_requirements(comp)
    assert [r.note for r in out] == [svc.ARTIFACT_MISSING_NOTE, plain.note]
    assert out[0].install == "lhpc install meshcom --source binary --yes"   # artifact remedy
    assert out[1].install == plain.install                                  # untouched


# --- the start gate on every lane (`sources`) ------------------------------------------------------------



@pytest.mark.no_default_hardware
@pytest.mark.parametrize("cid, lane", [(c, lane) for c, by in _START_GATE.items() for lane in by])
def test_start_gate_holds_each_requirement_on_its_lanes(tmp_path, monkeypatch, binary_receipt, cid, lane):
    """Every service component with a lane-keyed requirement x every lane it has: the start gate's blockers, whole and
    in order, equal the literal (tests/data/require_lanes.json `start_gate`, per component, no dedup). The box: every
    command absent (`shutil.which`), every header and library file absent, the provisioned in-root tools present, no
    radio in the hardware list (backend "daemon": the backend=spi device and group rows stay out), no local gpsd. A
    source lane = a source record with that selector on every sourced component of the stack; binary = a valid
    receipt. A requirement dropped from, or added to, a lane changes a cell."""
    import shutil
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None)
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    stacks = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).stacks()
    provisioned = {r.check_file for s in stacks for c in s.components for r in c.requires if r.provisioned}
    assert all(f.startswith("{runtime}/") for f in provisioned)     # in-root tools: present at their real path
    svc = ControllerService(system=FakeSystem(paths={f.replace("{runtime}", str(tmp_path)) for f in provisioned}).system,
                            paths=Paths(runtime_root=tmp_path))
    assert radios.load(svc._paths).radios == ()
    sid = next(s.id for s in stacks for c in s.components if c.id == cid)
    if lane == "binary":
        binary_receipt(svc, sid)
        assert svc.binary_covers(cid)
    else:
        by_path = {}
        for c in svc.stack(sid).components:
            if c.source:
                by_path.setdefault(c.source.path, []).append(c.id)
        for path, comps in by_path.items():
            assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
                path, "", lane, "", 1.0, "", tuple(comps)))
            assert source_registry.recorded_selector(svc._paths, path) == lane     # the record reads back
    svc.invalidate_snapshot()
    comp = next(c for c in instances.stack_as(svc, svc.stack(sid), instances.in_use).components if c.id == cid)
    assert [r.check_file or r.cmd for r in svc.start_blocking_requirements(comp)] == _START_GATE[cid][lane]


@pytest.mark.no_default_hardware
@pytest.mark.wallclock("start path has no exit event: ownership race or the unchanged 6 s endpoint budget")
def test_a_service_missing_a_runtime_library_names_it_in_its_start_log(tmp_path, monkeypatch):
    """Intended: the binary install/update check (artifact runtime_deps) and, at start, the artifact's run script or
    the dynamic loader's error in the start log, own a binary box's runtime libraries (the start gate skips its
    source-lane rows). A service whose executable fails like the loader on a missing libslirp.so.0 (one ready
    endpoint that never appears, the default endpoint budget), started through the public start with the default
    spawn: the start is not ok and its start log holds the loader's line, on either timing branch (the ownership
    record sees the dead child, or the endpoint budget runs out)."""
    import subprocess
    line = "svc: error while loading shared libraries: libslirp.so.0: cannot open shared object file"
    stub = tmp_path / "svc"
    stub.write_text(f"#!/bin/sh\necho '{line}' >&2\nexit 127\n")
    os.chmod(stub, 0o755)
    mf = tmp_path / "manifest.toml"
    mf.write_text(f'''[[stack]]
id = "syn"
name = "Syn"
summary = "s"
main = "c"
[[stack.component]]
id = "c"
name = "C"
kind = "service"
purpose = "p"
readiness = "endpoint"
run = "{stub}"
  [[stack.component.endpoint]]
  kind = "tcp"
  address = "127.0.0.1:7000"
  ready = true
  role = "listener"
''')
    spawned, popen = [], subprocess.Popen          # the stub child is reaped here (the autouse reaper reaps shims)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(popen(*a, **k)) or spawned[-1])
    svc = ControllerService(manifest_path=mf, system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    try:
        res = svc.start("syn", apply=True)
    finally:
        for p in spawned:
            p.wait(timeout=30)
    assert [p.args[0] for p in spawned] == [str(stub)] and not res.ok, res.summary
    _path, lines = svc._lifecycle().logs(svc.stack("syn").components[0])
    assert line in lines, lines


# --- an artifact can be behind without any commit moving ---------------------------------------
# The Meshtastic web client and CLI are manifest VALUES compiled into the artifact, not component
# pins. The commit comparison says "current" about an artifact that is demonstrably older, so the
# artifact's own completion marker is consulted too.


def _mesh_on_binary(binary_receipt, tmp_path, monkeypatch, manifest=None):
    """A box with the Meshtastic artifact installed and its marker recording TODAY's inputs."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    svc = ControllerService(manifest_path=manifest, system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    # Components equal to the manifest pins: this box is current on the COMMIT half, so a
    # "behind" verdict below can only come from the marker.
    binary_receipt(svc, "meshtastic")
    comp = _comp(svc, "meshtastic")
    src = tmp_path / "src" / "meshtastic-firmware"
    src.mkdir(parents=True, exist_ok=True)
    (src / comp.build_marker).write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(comp))
    _stamp_inputs(svc.build_inputs_path(comp), svc.build_inputs_text(comp))
    return svc


def _manifest_with_a_newer_cli(tmp_path, moved):
    """`moved` is the `manifest_with_moved_input` fixture: the CLI pin bumped (the web client is
    its own component since Track F C3, so its pin is not one of meshtastic's build inputs)."""
    path = tmp_path / "newer-cli.toml"
    path.write_text(moved("meshtastic", "meshtastic-cli", "9.9.9")[0])
    return path


def test_the_remedy_for_a_covered_component_is_a_reinstall_not_a_build(tmp_path, monkeypatch, binary_receipt):
    """`lhpc build` is refused on the binary channel, so offering it to a box whose artifact is
    stale is a dead end: the console said "run: lhpc build meshtastic" and that command refuses."""
    svc = _mesh_on_binary(binary_receipt, tmp_path, monkeypatch)
    assert svc.build_remedy("meshtastic", "meshtastic") == \
        "lhpc install meshtastic --source binary --yes"


def test_the_remedy_for_a_source_component_is_still_the_build(tmp_path, monkeypatch, binary_receipt):
    svc = _mesh_on_binary(binary_receipt, tmp_path, monkeypatch)
    assert svc.build_remedy("kiss", "kiss-serial") == "lhpc build kiss"
    assert svc.build_remedy("meshtastic") == "lhpc build meshtastic"


def test_a_stale_artifact_starts(tmp_path, monkeypatch, manifest_with_moved_input, binary_receipt):
    """The operator-visible end of it: the artifact built before a CLI bump starts (U8). Whether it is
    behind is the binary lane's newest published entry (U9, test_binary_install.py), not its build inputs."""
    _mesh_on_binary(binary_receipt, tmp_path, monkeypatch)
    svc = ControllerService(manifest_path=_manifest_with_a_newer_cli(tmp_path, manifest_with_moved_input),
                            system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    # U8: changed build inputs alone never refuse a start.
    assert svc.install_blocker(_comp(svc, "meshtastic")) == ""
    assert "meshtastic" not in svc.start_readiness("meshtastic")[1]   # no "Rebuild available": a build is refused here


# ---- U8: an installed artifact behind the manifest still starts (a moved pin is an update) --------

def test_a_binary_artifact_behind_the_manifest_starts(tmp_path, monkeypatch, binary_receipt):
    """Publishing a new artifact never updates an installed copy, and a moved pin no longer refuses
    its start (U8): the receipt is valid and records the component, so the start goes past the
    readiness gate to the spawn. The update offer, not the start, says it is behind."""
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    spec = svc.binary_spec("meshtastic")
    comp = svc.stack("meshtastic").component("meshtastic")
    (tmp_path / comp.source.path).mkdir(parents=True)      # the artifact overlays a clone
    binary_receipt(svc, "meshtastic", commits={c: "b" * 40 for c in spec.covers})   # not the pin
    assert svc.on_binary_channel("meshtastic")
    assert svc.install_blocker(comp) == ""
    cfgmod.save_hardware_setup(svc._paths, "uputronics")
    svc._invalidate_config()
    assert svc.save_config_bundle("meshtastic", values={"node_name": "LHPC test", "node_short": "LHPT"}).ok
    # Everything outside the readiness gate is stubbed: the host has the packages, the spawn records.
    from lhpc.core.lifecycle import StartLaunch
    monkeypatch.setattr(type(svc), "start_blocking_requirements", lambda self, comp: [])
    spawned = []
    monkeypatch.setattr(type(svc._lifecycle()), "start", lambda self, stack, comp, *a, **k: spawned.append(
        comp.id) or StartLaunch(False, "", "stubbed spawn"))
    r = svc.start("meshtastic", apply=True)
    assert spawned == ["meshtastic"], r.details                  # past every readiness gate


@pytest.mark.parametrize("target", ["daemon", "meshcom"])
def test_a_daemon_binary_behind_the_manifest_starts_on_its_own_spawn_path(short_tmp_path, monkeypatch,
                                                                          target, binary_receipt):
    """The daemon is spawned by `_ensure_daemon`, not by the generic start loop: the same readiness
    (U8) lets a daemon artifact behind a moved pin reach the spawn, for a direct `start daemon` and
    for a dependent stack that asks for the band."""
    from lhpc.core import config as cfgmod
    svc = _svc(short_tmp_path, monkeypatch=monkeypatch)
    cfgmod.save_hardware_setup(svc._paths, "uputronics")
    svc._invalidate_config()
    assert svc.set_operator_identity(callsign="XX0XXA").ok        # meshcom's own identity gate
    spec = svc.binary_spec("daemon")
    daemon = svc.stack("daemon").component("loraham-daemon")
    (short_tmp_path / daemon.source.path).mkdir(parents=True, exist_ok=True)
    binary_receipt(svc, commits={c: "b" * 40 for c in spec.covers},      # not the manifest pins
                   probe="loraham_daemon 0.9.0")
    assert svc.on_binary_channel("daemon") and svc.install_blocker(daemon) == ""
    spawned = []
    monkeypatch.setattr(type(svc._lifecycle()), "start",
                        lambda self, stack, comp, *a, **k: spawned.append(comp.id) or (_ for _ in ()).throw(
                            AssertionError("spawned")))
    with pytest.raises(AssertionError, match="spawned"):
        svc.start(target, apply=True)
    assert spawned == ["loraham-daemon"]                          # the daemon reached the spawn


@pytest.mark.parametrize("action", ["enable", "renew", "disable"])
def test_hmac_cli_preview_refuses_on_binary_install(tmp_path, monkeypatch, capsys, binary_receipt, action):
    # The CLI's no-`--yes` preview printed "rebuilds the MeshCom firmware … Re-run to apply" for a
    # binary install that the apply then refused (image test 2026-09-27, C1): the refusal must come
    # without `--yes` too, and the preview must not offer a command that cannot run.
    from lhpc.adapters.cli.main import main
    rt = tmp_path / "rt"
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(rt))
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    assert main(["bootstrap", "--yes"]) == 0
    binary_receipt(ControllerService(paths=Paths(runtime_root=rt)), "meshcom")
    capsys.readouterr()
    assert main(["hmac", action, "meshcom"]) == 1
    out = capsys.readouterr().out
    assert "NO mesh password" in out and "Re-run to apply" not in out


@pytest.mark.parametrize("target", ["daemon", "meshcom"])
def test_a_daemon_that_is_not_installed_names_that_as_the_reason(short_tmp_path, monkeypatch, target):
    # P1.23 (audit P1.4, the note): this fatal return was tagged [skip], which the typed-reason
    # helper does not read, so the daemon's result (and the boot-restore record built from it)
    # said "daemon readiness/TX gating failed".
    from lhpc.core import config as cfgmod
    svc = _svc(short_tmp_path, monkeypatch=monkeypatch)
    cfgmod.save_hardware_setup(svc._paths, "uputronics")
    svc._invalidate_config()
    assert svc.set_operator_identity(callsign="XX0XXA").ok        # meshcom's own identity gate
    assert not svc._source_present(svc.stack("daemon").component("loraham-daemon"))
    r = svc.start(target, apply=True)
    dres = [x for x in r.results if x.component == "loraham-daemon"]
    assert not r.ok and dres and dres[0].summary == "daemon: not installed — run: lhpc install daemon"


@pytest.mark.parametrize("state", ["unsafe", "absent"])
def test_an_unreadable_journal_under_a_switch_is_recovery_required_not_a_defect(tmp_path,
                                                                                monkeypatch, state):
    """Retiring inside a channel switch needs the switch's open journal. One that cannot be read
    is the box's state (recovery-required, with what to inspect), never "an lhpc defect"."""
    from lhpc.core import binary_install as bi
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    monkeypatch.setattr(bi, "read_journal", lambda paths: (None, state))
    r = svc.binary_retire("meshtastic", txn="t1")
    assert not r.ok and "recovery-required" in r.summary and state in r.summary, r.summary
    assert "lhpc defect" not in " ".join(r.details) and "install.journal.json" in r.details[0]


# ---- refusal remedies: the behavioural twins of repo/test_refusal_remedy.py's guards ----------


@pytest.mark.contract
def test_receipt_refusals_name_the_invalid_path_cause(tmp_path, monkeypatch):
    """A retirement whose receipt path lhpc rejects as invalid (a stack id with a path
    separator): both refusals that follow a failed receipt removal (the switch path and the
    plain retirement) word that cause and say to report it."""
    from types import SimpleNamespace

    from lhpc.core import binary_install
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    rec = SimpleNamespace(files=(), owned_dirs=())
    line = "nothing to run here — the receipt path is invalid: state/binary/a/b.json; report it"
    monkeypatch.setattr(binary_install, "displace", lambda *a, **k: None)  # no files to move
    switch = svc._retire_body("a/b", "present", rec, "", force=True, locked=True, txn="t")
    plain = svc._retire_body("a/b", "present", rec, "", force=True, locked=True, txn="")
    for res in (switch, plain):
        assert not res.ok and "receipt" in res.summary
        assert any(line in d for d in res.details), res.details


def test_a_binary_install_switches_off_every_meshcom_instances_mesh_password(tmp_path, monkeypatch, stub_pipeline):
    # K8f S4-4c (the binary_ops rows :350/:364/:563): one published binary for the stack, so every saved instance's
    # password_file is journaled, switched off for the install and restored on its failure. Two radios on 433 run
    # meshcom (r1, r2). red on e46e04e0: only the fallback instance's value was journaled and cleared, r2 kept its
    # --password-file under a firmware without a mesh password
    import radios_fixture

    from lhpc.core import binary_install as bi
    from lhpc.core import instances
    from lhpc.core.install import Installer
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    ins = {r: instances.parse_target(svc, f"meshcom@{r}", "start")[1] for r in ("r1", "r2")}
    hc = svc._hmac_component("meshcom").id
    for r, i in ins.items():                                                       # each its own file
        assert svc.save_config_bundle("meshcom", values={"password_file": f"config/secrets/mc_pw_{r}"}, inst=i,
                                      _allow_managed_params=frozenset({"password_file"})).ok
    monkeypatch.setattr(type(svc), "hmac_applies", lambda self, sid: sid == "meshcom")
    monkeypatch.setattr(Installer, "adopt_source", lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc)                     # staged first; the swap comes after the password switch
    during = {}

    def broken(*a, **k):
        svc._invalidate_config()
        during.update({r: svc._resolved_param_value("meshcom", "run", hc, "password_file", "", i) for r, i in ins.items()})
        raise ValueError("bad member header")
    monkeypatch.setattr(bi, "publish", broken)
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and during == {"r1": "", "r2": ""}, during
    svc._invalidate_config()
    assert {r: svc._resolved_param_value("meshcom", "run", hc, "password_file", "", i) for r, i in ins.items()} == {
        "r1": "config/secrets/mc_pw_r1", "r2": "config/secrets/mc_pw_r2"}


def _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline, saved=("r1", "r2")):
    # meshcom on two 433 radios (r1, r2), the instances in `saved` with their own password_file; hmac applies
    import radios_fixture

    from lhpc.core import instances
    from lhpc.core.install import Installer
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _svc(tmp_path, monkeypatch=monkeypatch)
    ins = {r: instances.parse_target(svc, f"meshcom@{r}", "start")[1] for r in ("r1", "r2")}
    for r in saved:
        assert svc.save_config_bundle("meshcom", values={"password_file": f"config/secrets/mc_pw_{r}"}, inst=ins[r],
                                      _allow_managed_params=frozenset({"password_file"})).ok
    monkeypatch.setattr(type(svc), "hmac_applies", lambda self, sid: sid == "meshcom")
    monkeypatch.setattr(Installer, "adopt_source", lambda self, comp, **k: type("A", (), {"status": "done", "detail": ""})())
    stub_pipeline(svc)                     # staged first; the swap (publish) comes after the password switch
    hc = svc._hmac_component("meshcom").id

    def pw():
        svc._invalidate_config()
        return {r: svc._resolved_param_value("meshcom", "run", hc, "password_file", "", i) for r, i in ins.items()}
    return svc, ins, pw


def test_a_radio_gone_before_the_rollback_is_refused_by_name_and_no_other_radio_gets_its_password(
        tmp_path, monkeypatch, stub_pipeline):
    # G1-K8F-S4-4C B2: r2 leaves the hardware list during a failed install. red on d4543d26: meshcom@r2 resolved to no
    # instance and its password was saved with inst=None (the fallback store), the journal dropped
    import radios_fixture

    from lhpc.core import binary_install as bi
    svc, ins, pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline)

    def broken(*a, **k):
        radios_fixture.write(tmp_path, (radios_fixture.R1,))
        raise ValueError("bad member header")
    monkeypatch.setattr(bi, "publish", broken)                        # after the password switch
    res = svc.binary_install("meshcom", apply=True)
    text = " ".join([res.summary, *res.details])
    assert not res.ok and "meshcom@r2 names no radio now" in text, text
    assert pw()["r1"] == "config/secrets/mc_pw_r1"
    assert bi.read_journal(svc._paths)[1] == "valid"                     # kept: r2's value is still recorded


def test_every_journaled_password_is_tried_and_the_failures_are_named_together(tmp_path, monkeypatch, stub_pipeline):
    # G1-K8F-S4-4C B3: r1's restore fails, r2's succeeds. red on d4543d26: the loop returned at r1, r2 stayed cleared
    from lhpc.core import binary_install as bi
    from lhpc.core.service_base import ActionResult
    svc, ins, pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline)
    real = type(svc).save_config_bundle

    def save(self, target, *, values=None, inst=None, **k):
        if (values or {}).get("password_file") and getattr(inst, "rid", "") == "r1":
            return ActionResult(False, "r1 store unwritable")
        return real(self, target, values=values, inst=inst, **k)
    monkeypatch.setattr(bi, "publish", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad member")))
    monkeypatch.setattr(type(svc), "save_config_bundle", save)
    res = svc.binary_install("meshcom", apply=True)
    text = " ".join([res.summary, *res.details])
    assert not res.ok and "meshcom@r1: r1 store unwritable" in text, text
    assert pw() == {"r1": "", "r2": "config/secrets/mc_pw_r2"}
    assert bi.read_journal(svc._paths)[1] == "valid"


def _to_commit(svc, monkeypatch):
    # the install runs through to its commit point: extract, publish, probes, provisioning and the receipt answered
    from types import SimpleNamespace

    from lhpc.core import binary_install as bi
    spec = svc.binary_spec("meshcom")
    monkeypatch.setattr(bi, "validate_and_extract",
                        lambda *a, **k: sorted({*spec.proof_paths, *(next(iter(p)) for p in spec.probes)}))
    monkeypatch.setattr(bi, "publish", lambda *a, **k: None)
    monkeypatch.setattr(bi, "run_probe", lambda *a, **k: "")
    monkeypatch.setattr(type(svc), "_binary_provision", lambda self, *a, **k: ())
    monkeypatch.setattr(type(svc), "_binary_current", lambda self, *a: ("", None, ""))
    monkeypatch.setattr(bi, "build_receipt", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(brx, "write_receipt", lambda *a, **k: True)
    monkeypatch.setattr(brx, "receipt_state", lambda *a, **k: ("valid", None, ""))


def _hand_edit(svc, inst, value):
    # the bytes a hand edit writes to the instance's own file (password_file = value); the file is put back
    from lhpc.core.config import _stack_config_path
    path = _stack_config_path(svc._paths, "meshcom", inst)
    before = path.read_bytes() if path.exists() else None
    assert svc.save_config_bundle("meshcom", values={"password_file": value}, inst=inst,
                                  _allow_managed_params=frozenset({"password_file"})).ok
    edited = path.read_bytes()
    path.unlink() if before is None else path.write_bytes(before)
    return lambda: path.write_bytes(edited)


def test_a_mesh_password_set_by_hand_during_the_install_fails_it_by_name(tmp_path, monkeypatch, stub_pipeline):
    # G1-K8F-S4-4C B2 (the opposite transition): only r1 had a password when the journal opened; r2's file gets one by
    # hand before the commit. red on d4543d26: the install committed with r2's --password-file under a firmware
    # without a mesh password
    from lhpc.core import binary_install as bi
    svc, ins, pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline, saved=("r1",))
    _to_commit(svc, monkeypatch)
    edit = _hand_edit(svc, ins["r2"], "config/secrets/mc_pw_r2")
    monkeypatch.setattr(bi, "displace", lambda *a, **k: edit())
    res = svc.binary_install("meshcom", apply=True)
    text = " ".join([res.summary, *res.details])
    assert not res.ok and "the mesh password of meshcom@r2 was set during the install: install again" in text, text
    assert pw() == {"r1": "config/secrets/mc_pw_r1", "r2": "config/secrets/mc_pw_r2"}   # r1 restored, r2's kept


def test_a_journaled_password_changed_during_the_install_is_never_overwritten_by_the_rollback(
        tmp_path, monkeypatch, stub_pipeline):
    # G1-K8F-S4-4C-RE B2: r1 had A, the install journaled and cleared it, then r1 got B by hand; the pre-commit check
    # aborts. red on e458cbab: the rollback restored A over B, nothing said
    from lhpc.core import binary_install as bi
    svc, ins, pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline, saved=("r1",))
    _to_commit(svc, monkeypatch)
    edit = _hand_edit(svc, ins["r1"], "config/secrets/mc_pw_r1_new")
    monkeypatch.setattr(bi, "displace", lambda *a, **k: edit())
    res = svc.binary_install("meshcom", apply=True)
    text = " ".join([res.summary, *res.details])
    assert not res.ok and "the mesh password of meshcom@r1 was changed during the install: its new value kept" in text
    assert pw()["r1"] == "config/secrets/mc_pw_r1_new"
    assert bi.read_journal(svc._paths)[1] == "absent"                     # nothing left to restore


def test_a_save_during_a_direct_binary_install_is_refused_busy_and_the_install_completes(
        tmp_path, monkeypatch, stub_pipeline):
    # DEC-W409u: the install holds the config lock for its whole run (as an auto-install). red on e458cbab: another
    # process's save of r1's password landed between the clear and the commit
    import threading

    from lhpc.core import binary_install as bi
    from lhpc.core import config as cfgmod
    svc, ins, pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline, saved=("r1",))
    _to_commit(svc, monkeypatch)
    real = cfgmod.config_lock
    monkeypatch.setattr(cfgmod, "config_lock", lambda paths, timeout=None: real(paths, 0.3))  # the wait, short
    other, seen = _svc(tmp_path, monkeypatch=monkeypatch), {}             # another process: its own lock descriptor

    def save():
        seen["r"] = other.save_config_bundle("meshcom", values={"password_file": "config/secrets/mc_pw_r1_new"},
                                             inst=ins["r1"], _allow_managed_params=frozenset({"password_file"}))

    def displace(*a, **k):                                                # its own thread, as another process
        t = threading.Thread(target=save)
        t.start()
        t.join(10)
        assert not t.is_alive()
    monkeypatch.setattr(bi, "displace", displace)
    res = svc.binary_install("meshcom", apply=True)
    assert res.ok, " ".join([res.summary, *res.details])
    assert not seen["r"].ok and "busy" in " ".join([seen["r"].summary, *seen["r"].details]).lower(), seen["r"]
    assert pw()["r1"] == ""                                               # cleared by the install; the save never landed


def test_a_binary_install_journal_of_an_earlier_version_is_refused_by_name(tmp_path, monkeypatch, stub_pipeline):
    # G1-K8F-S4-4C B1 (W269: refused, not converted): an interrupted earlier install's journal keeps a scalar
    # `previous`. red on d4543d26: AttributeError from .items(), reported as an unexpected error
    from lhpc.core import binary_install as bi
    svc, ins, pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline)
    bi.open_txn(svc._paths, "meshcom", "txnOld", auth={"param": "password_file", "previous": "config/secrets/prev_pw"})
    ok, why = svc.binary_recover()
    assert not ok and "(an earlier version's: CHANGELOG 0.14.0 upgrade steps)" in why, why
    assert "state/binary/install.journal.json" in why
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and "an unreadable binary-install journal is present" in res.summary, res.summary
    assert bi.read_journal(svc._paths)[1] == "valid"


def test_a_binary_install_journal_whose_auth_is_not_a_map_is_refused_by_name(tmp_path, monkeypatch, stub_pipeline):
    # G2-0.14.0-DELTA NOTE 14 (W269: refused, never converted): a journal valid in every other field whose `auth` is a
    # string. red on 67f57e46: AttributeError from .get() on the string, before the shape guard
    from lhpc.core import binary_install as bi
    svc, _ins, _pw = _two_meshcom_passwords(tmp_path, monkeypatch, stub_pipeline)
    bi.open_txn(svc._paths, "meshcom", "txnOld", auth="config/secrets/prev_pw")
    assert bi.read_journal(svc._paths)[1] == "valid"
    ok, why = svc.binary_recover()
    assert not ok and "(an earlier version's: CHANGELOG 0.14.0 upgrade steps)" in why, why
    assert "state/binary/install.journal.json" in why
