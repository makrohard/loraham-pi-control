"""Binary install transaction: index → verify → extract → publish → probe → receipt.

Everything runs against a LOCAL fake release (no network): `_http_get` is stubbed with a
byte-serving fake, and tarballs are built on the fly — including the hostile ones (symlink
escape, `..`, member outside the declared publish roots, oversize, sha/size mismatch)."""


import dataclasses
import errno
import hashlib
import io
import json
import os
import tarfile
import pytest
import zstandard
from lhpc.core import binary_install as bi, binary_receipt as brx, source_registry
from lhpc.core.config import config_lock
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService
from lhpc.core.probes import RealSystem


_REAL_HTTP_GET = bi._http_get      # captured at import, before the conftest's network stub


def _paths(tmp_path):
    return Paths(runtime_root=tmp_path)


def _make_tar(tmp_path, members, name="art.tar.zst"):
    """Build a genuine zstd tarball in-process.

    `members` is EITHER a mapping {relpath: bytes|('dir',)|('sym', target)} OR an ordered
    sequence [(relpath, val), ...] — the sequence form allows DUPLICATE member names (the
    "same file twice" hostile archive) that a dict cannot express.
    """
    items = members.items() if isinstance(members, dict) else list(members)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel, val in items:
            if isinstance(val, tuple) and val[0] == "dir":
                info = tarfile.TarInfo(rel)
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            elif isinstance(val, tuple) and val[0] == "sym":
                info = tarfile.TarInfo(rel)
                info.type = tarfile.SYMTYPE
                info.linkname = val[1]
                tf.addfile(info)
            else:
                info = tarfile.TarInfo(rel)
                info.mode = 0o755
                info.size = len(val)
                tf.addfile(info, io.BytesIO(val))
    out = tmp_path / name
    out.write_bytes(zstandard.ZstdCompressor().compress(buf.getvalue()))
    return out


def _entry(tar_path, stack="demo", **over):
    data = tar_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    d = dict(stack=stack, filename=f"{stack}-{sha}.tar.zst",
             url=f"https://example.invalid/{stack}-{sha}.tar.zst", sha256=sha,
             size=len(data), components={"demo-main": "c" * 40},
             runtime_deps=("libc6",), target="aarch64-trixie",
             provenance={"smoke": {"mode": "mandatory", "result": "passed"}})
    d.update(over)
    return bi.IndexEntry(**d)


def _index(entry):
    return {"schema": 3, "stacks": {entry.stack: [{
        "filename": entry.filename, "url": entry.url, "sha256": entry.sha256,
        "size": entry.size, "built_from": "b" * 40, "components": entry.components,
        "runtime_deps": list(entry.runtime_deps), "target": entry.target, "os": "trixie",
        "smoke": {"mode": "mandatory", "result": "passed"},
        "lhpc_commit": "d" * 40, "builder_commit": "e" * 40,
        "container_digest": "debian@sha256:" + "f" * 64, "extract_to": "runtime-root",
        "inputs": {}, "published_at": "2026-01-01T00:00:00Z"}]}}


def _serve_stream(monkeypatch, blobs):
    """Stub the streaming seam used by download_artifact."""
    import contextlib
    import io

    def fake_stream(url, timeout):
        if url not in blobs:
            raise OSError(f"no route to {url}")
        return contextlib.closing(io.BytesIO(blobs[url]))
    monkeypatch.setattr(bi, "_open_stream", fake_stream)


def _serve(monkeypatch, blobs):
    def fake_get(url, max_bytes):
        if url not in blobs:
            raise bi.BinaryInstallError(f"download failed: no route to {url}")
        data = blobs[url]
        if len(data) > max_bytes:
            raise bi.BinaryInstallError(f"download exceeds the {max_bytes} byte bound: {url}")
        return data
    monkeypatch.setattr(bi, "_http_get", fake_get)


def test_index_and_entry_round_trip(tmp_path, monkeypatch):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"BINARY"})
    e = _entry(tar)
    _serve(monkeypatch, {"https://idx/index.json": json.dumps(_index(e)).encode()})
    idx = bi.fetch_index("https://idx/index.json")
    [got] = bi.index_entries(idx, "demo")
    assert got.sha256 == e.sha256 and got.target == "aarch64-trixie"
    assert got.components == {"demo-main": "c" * 40}


@pytest.mark.requires_zstd
@pytest.mark.parametrize("payload,msg", [
    (b"{not json", "not valid JSON"),
    (json.dumps({"schema": 1, "stacks": {}}).encode(), "schema 1 is not supported"),
    (json.dumps({"schema": 2, "stacks": {}}).encode(), "schema 2 is not supported"),   # index.json (<= v0.12.10)
    (json.dumps({"schema": 4, "stacks": {}}).encode(), "not supported"),
    (json.dumps({"schema": 3}).encode(), "no stacks table"),
])
def test_index_rejections(monkeypatch, payload, msg):
    _serve(monkeypatch, {"https://idx/index.json": payload})
    with pytest.raises(bi.BinaryInstallError, match=msg):
        bi.fetch_index("https://idx/index.json")


def test_unknown_stack_in_index(tmp_path, monkeypatch):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"X"})
    idx = _index(_entry(tar))
    assert bi.index_entries(idx, "other") == []          # none published: the caller names it


def test_entry_requires_content_addressed_filename(tmp_path):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"X"})
    idx = _index(_entry(tar))
    idx["stacks"]["demo"][0]["filename"] = "demo.tar.zst"
    with pytest.raises(bi.BinaryInstallError, match="content-addressed"):
        bi.index_entries(idx, "demo")


def test_entry_requires_mandatory_passed_smoke(tmp_path):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"X"})
    idx = _index(_entry(tar))
    idx["stacks"]["demo"][0]["smoke"] = {"mode": "skipped", "result": "skipped"}
    with pytest.raises(bi.BinaryInstallError, match="mandatory smoke test"):
        bi.index_entries(idx, "demo")


@pytest.mark.parametrize("sha", ["A" * 64, "a" * 63, "g" * 64])
def test_entry_requires_a_lowercase_hex_sha256(tmp_path, sha):
    idx = _index(_entry(_make_tar(tmp_path, {"src/demo/bin/demo": b"X"})))
    idx["stacks"]["demo"][0].update(sha256=sha, filename=f"demo-{sha}.tar.zst")
    with pytest.raises(bi.BinaryInstallError, match="malformed sha256"):
        bi.index_entries(idx, "demo")


@pytest.mark.parametrize("inputs", [[], [["demo-main", "0" * 64]], "x"])
def test_entry_requires_an_inputs_object(tmp_path, inputs):
    idx = _index(_entry(_make_tar(tmp_path, {"src/demo/bin/demo": b"X"})))
    idx["stacks"]["demo"][0]["inputs"] = inputs        # dict() would turn a list into a map
    with pytest.raises(bi.BinaryInstallError, match="components/inputs not an object"):
        bi.index_entries(idx, "demo")


def test_non_https_url_refused(monkeypatch):
    # The REAL implementation must refuse plain http BEFORE opening any socket. Put the real
    # function back for this one assertion only — the conftest's network stub is the one
    # patch to lift; every other autouse guard stays (undo() would have stripped them all).
    monkeypatch.setattr(bi, "_http_get", _REAL_HTTP_GET)
    with pytest.raises(bi.BinaryInstallError, match="non-HTTPS"):
        bi._http_get("http://example.invalid/index.json", 1024)


def test_newest_entry_accepts_a_covering_entry_at_any_commits(tmp_path):
    e = _entry(_make_tar(tmp_path, {"src/demo/bin/demo": b"X"}))
    assert bi.newest_entry([e], e.target, {"demo-main"}) is e          # U9: no commit equality


def test_newest_entry_refuses_a_missing_covered_component(tmp_path):
    e = _entry(_make_tar(tmp_path, {"src/demo/bin/demo": b"X"}))
    with pytest.raises(bi.BinaryNoneCompatible, match="no published binary covers demo-lib yet"):
        bi.newest_entry([e], e.target, {"demo-main", "demo-lib"})


def test_missing_runtime_deps_listed(tmp_path):
    e = _entry(_make_tar(tmp_path, {"src/demo/bin/demo": b"X"}),
               runtime_deps=("libc6", "liblgpio1"))
    assert bi.missing_runtime_deps(e, lambda p: p == "libc6") == ["liblgpio1"]
    assert bi.missing_runtime_deps(e, lambda p: True) == []


def test_download_verifies_sha_and_size(tmp_path, monkeypatch):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"BINARY"})
    e = _entry(tar)
    _serve_stream(monkeypatch, {e.url: tar.read_bytes()})
    dest = tmp_path / "dl.tar.zst"
    bi.download_artifact(e, dest)
    assert hashlib.sha256(dest.read_bytes()).hexdigest() == e.sha256


def test_download_sha_mismatch_refuses(tmp_path, monkeypatch):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"BINARY"})
    e = _entry(tar, sha256="0" * 64)
    _serve_stream(monkeypatch, {e.url: tar.read_bytes()})
    with pytest.raises(bi.BinaryInstallError, match="sha256 mismatch"):
        bi.download_artifact(e, tmp_path / "dl.tar.zst")
    assert not (tmp_path / "dl.tar.zst").exists()           # nothing written on mismatch


def test_download_size_mismatch_refuses(tmp_path, monkeypatch):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"BINARY"})
    e = _entry(tar, size=7)
    _serve_stream(monkeypatch, {e.url: tar.read_bytes()})
    with pytest.raises(bi.BinaryInstallError, match="size"):
        bi.download_artifact(e, tmp_path / "dl.tar.zst")


ROOTS = ("src/demo/bin", "build/tools/demo")


@pytest.mark.requires_zstd
def test_extract_valid_members(tmp_path):
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"BINARY",
                               "build/tools/demo/asset": b"A"})
    stage = tmp_path / "stage"; stage.mkdir()
    files = bi.validate_and_extract(tar, stage, ROOTS)
    assert files == ["build/tools/demo/asset", "src/demo/bin/demo"]
    assert (stage / "src/demo/bin/demo").read_bytes() == b"BINARY"
    assert os.access(stage / "src/demo/bin/demo", os.X_OK)


@pytest.mark.parametrize("members,match", [
    pytest.param({"src/demo/bin/evil": ("sym", "/etc/passwd")}, "link member",
                 id="test_extract_rejects_symlink_escape"),
    pytest.param({"src/demo/bin/../../../etc/x": b"X"}, "escapes the root|outside this stack",
                 id="test_extract_rejects_parent_traversal"),
    # THE plan's key rule: an artifact may never touch paths the manifest did not declare.
    pytest.param({"src/demo/bin/demo": b"OK", "src/other-stack/thing": b"EVIL"},
                 "outside this stack's declared publish",
                 id="test_extract_rejects_member_outside_publish_roots"),
])
def test_extract_rejects_hostile_archive(tmp_path, members, match):
    tar = _make_tar(tmp_path, members)
    stage = tmp_path / "stage"; stage.mkdir()
    with pytest.raises(bi.BinaryInstallError, match=match):
        bi.validate_and_extract(tar, stage, ROOTS)


@pytest.mark.requires_zstd
def test_extract_rejects_a_duplicate_member(tmp_path):
    """A second member with the same name would overwrite an already-validated file after it
    was checked — refuse the archive instead."""
    # Ordered-sequence form: two members with the SAME name (a dict cannot express this).
    out = _make_tar(tmp_path, [("src/demo/bin/demo", b"first"),
                               ("src/demo/bin/demo", b"second")], name="dup.tar.zst")
    with pytest.raises(bi.BinaryInstallError, match="twice"):
        bi.validate_and_extract(out, str(tmp_path / "st"), ["src/demo/bin"])


@pytest.mark.requires_zstd
def test_extract_refuses_an_oversized_expansion(tmp_path, monkeypatch):
    """The sha256 covers the COMPRESSED bytes; the expansion must be bounded separately or a
    zstd bomb fills the SD card before anything notices."""
    monkeypatch.setattr(bi, "_MAX_TOTAL_BYTES", 8)
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"0123456789"})
    with pytest.raises(bi.BinaryInstallError, match="size limit"):
        bi.validate_and_extract(tar, str(tmp_path / "st2"), ["src/demo/bin"])


@pytest.mark.requires_zstd
def test_extract_refuses_too_many_members(tmp_path, monkeypatch):
    monkeypatch.setattr(bi, "_MAX_MEMBERS", 2)
    tar = _make_tar(tmp_path, {f"src/demo/bin/f{i}": b"x" for i in range(5)})
    with pytest.raises(bi.BinaryInstallError, match="members"):
        bi.validate_and_extract(tar, str(tmp_path / "st3"), ["src/demo/bin"])


@pytest.mark.requires_zstd
def test_extract_rejects_empty_archive(tmp_path):
    tar = _make_tar(tmp_path, {})
    stage = tmp_path / "stage"; stage.mkdir()
    with pytest.raises(bi.BinaryInstallError, match="no files"):
        bi.validate_and_extract(tar, stage, ROOTS)


def _staged(tmp_path, rel="src/demo/bin/demo", data=b"NEW"):
    stage = tmp_path / "stage"
    (stage / os.path.dirname(rel)).mkdir(parents=True, exist_ok=True)
    (stage / rel).write_bytes(data)
    return stage


def _open(paths, txn="txn1", **kw):
    """Open the transaction the way the service does — every mutation below is journaled."""
    bi.open_txn(paths, "demo", txn, **kw)


def _unwind(paths):
    """The file half of recovery (the service layer owns receipt + auth)."""
    j, state = bi.read_journal(paths)
    assert state == "valid"
    ok, why = bi.rollback_files(paths, j)
    if ok:
        bi.drop_txn(paths, j)
    return ok, why


def test_publish_replaces_only_declared_roots(tmp_path):
    paths = _paths(tmp_path)
    # a pre-existing unrelated tree that must survive untouched
    (tmp_path / "src" / "other").mkdir(parents=True)
    (tmp_path / "src" / "other" / "keep").write_bytes(b"KEEP")
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "demo").write_bytes(b"OLD")
    stage = _staged(tmp_path)
    _open(paths)
    bi.publish(paths, "demo", stage, ["src/demo/bin/demo"], "txn1")
    assert (tmp_path / "src/demo/bin/demo").read_bytes() == b"NEW"
    assert (tmp_path / "src/other/keep").read_bytes() == b"KEEP"
    # the transaction stays OPEN until commit() — that is what lets a failed probe restore
    # the PREVIOUS install instead of destroying it
    assert bi.read_journal(paths)[1] == "valid"
    assert bi.commit(paths)
    assert bi.read_journal(paths)[1] == "absent"


def test_publish_without_an_open_transaction_refuses(tmp_path):
    """Nothing may be promoted outside a journaled transaction — a crash would then leave
    published files with no record of what they replaced."""
    paths = _paths(tmp_path)
    with pytest.raises(bi.BinaryInstallError, match="journal"):
        bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnX")


def test_open_txn_records_auth_and_receipt_before_any_mutation(tmp_path):
    # The MeshCom password is switched off before the download even starts, so the journal
    # must already carry the previous value when that happens.
    paths = _paths(tmp_path)
    _open(paths, txn="txnA", old_receipt='{"stack": "demo"}',
          auth={"param": "password_file", "previous": "config/secrets/xr_pw"})
    j, state = bi.read_journal(paths)
    assert state == "valid" and j["state"] == "prepared"
    assert j["auth"]["previous"] == "config/secrets/xr_pw"
    assert j["old_receipt"] == '{"stack": "demo"}'


def test_backups_survive_until_commit_then_go(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "demo").write_bytes(b"OLD")
    _open(paths, txn="txn2")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txn2")
    assert list((tmp_path / "state" / "binary").glob(".backup-*"))   # kept while OPEN
    assert bi.commit(paths)
    assert list((tmp_path / "state" / "binary").glob(".backup-*")) == []


def test_commit_writes_the_new_files_to_disk_before_the_old_ones_go(tmp_path, monkeypatch):
    """A power cut after the commit must not leave empty program files under a valid receipt: the sync runs
    while the journal can still unwind and the backups are there."""
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "demo").write_bytes(b"OLD")
    _open(paths, txn="txnS")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnS")
    seen = []
    monkeypatch.setattr(bi.os, "sync", lambda: seen.append(
        (bi.read_journal(paths)[0]["state"], len(list((tmp_path / "state" / "binary").glob(".backup-*"))))))
    assert bi.commit(paths)
    assert seen == [("publishing", 1)]


def test_rollback_restores_the_previous_binary(tmp_path):
    """THE destructive-update regression: a probe/receipt failure after promotion must put the
    previous artifact back (its backup must still exist at that point)."""
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "demo").write_bytes(b"BINARY-A")
    _open(paths, txn="txnR")
    bi.publish(paths, "demo", _staged(tmp_path, data=b"BINARY-B"), ["src/demo/bin/demo"], "txnR")
    assert (tmp_path / "src/demo/bin/demo").read_bytes() == b"BINARY-B"
    ok, why = _unwind(paths)                           # e.g. B's probe failed
    assert ok and why == ""
    assert (tmp_path / "src/demo/bin/demo").read_bytes() == b"BINARY-A"
    assert bi.read_journal(paths)[1] == "absent"


def test_rollback_removes_a_file_the_run_created(tmp_path):
    # A file that did NOT exist before has no backup — recovery must DELETE it, or an
    # unreceipted partial install survives.
    paths = _paths(tmp_path)
    _open(paths, txn="txnC")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnC")
    assert (tmp_path / "src/demo/bin/demo").exists()
    ok, _why = _unwind(paths)
    assert ok and not (tmp_path / "src/demo/bin/demo").exists()


def test_displaced_old_only_file_comes_back_on_rollback(tmp_path):
    """A file the PREVIOUS artifact owned and the new one no longer ships is displaced INTO
    the transaction, never unlinked — an unwind must restore the old install completely."""
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "gone").write_bytes(b"OLD-ONLY")
    _open(paths, txn="txnD")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnD")
    bi.displace(paths, "txnD", ["src/demo/bin/gone"])
    assert not (tmp_path / "src/demo/bin/gone").exists()
    ok, _why = _unwind(paths)
    assert ok and (tmp_path / "src/demo/bin/gone").read_bytes() == b"OLD-ONLY"


def test_displaced_file_is_gone_after_commit(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "gone").write_bytes(b"OLD-ONLY")
    _open(paths, txn="txnE")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnE")
    bi.displace(paths, "txnE", ["src/demo/bin/gone"])
    assert bi.commit(paths)
    assert not (tmp_path / "src/demo/bin/gone").exists()
    assert list((tmp_path / "state" / "binary").glob(".backup-*")) == []


def test_note_created_dir_is_removed_on_rollback(tmp_path):
    """A provisioned directory (the meshtastic CLI venv) joins the transaction, so a later
    failure cannot leave a half-built venv behind."""
    paths = _paths(tmp_path)
    _open(paths, txn="txnV")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnV")
    venv = tmp_path / "build" / "tools" / "x" / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "cli").write_bytes(b"#!/x")
    bi.note_created_dir(paths, "build/tools/x/.venv")
    ok, _why = _unwind(paths)
    assert ok and not venv.exists()


def test_publish_refuses_when_no_root_populated(tmp_path):
    paths = _paths(tmp_path)
    stage = tmp_path / "stage"; stage.mkdir()
    _open(paths, txn="txn3")
    with pytest.raises(bi.BinaryInstallError, match="populated none"):
        bi.publish(paths, "demo", stage, [], "txn3")


def test_rollback_restores_an_interrupted_publish(tmp_path):
    paths = _paths(tmp_path)
    # simulate a crash between backup and rename: backup exists, live root gone, journal says
    # "publishing"
    (tmp_path / "state" / "binary").mkdir(parents=True)
    bak_rel = "state/binary/.backup-txn9/src__demo__bin__demo"
    (tmp_path / "state" / "binary" / ".backup-txn9").mkdir(parents=True, exist_ok=True)
    (tmp_path / bak_rel).write_bytes(b"OLD")
    assert bi.write_journal(paths, {"state": "publishing", "stack": "demo", "txn": "txn9",
                                    "roots": ["src/demo/bin/demo"],
                                    "backups": {"src/demo/bin/demo": bak_rel}, "at": 1.0})
    ok, why = _unwind(paths)
    assert ok and why == ""
    assert (tmp_path / "src/demo/bin/demo").read_bytes() == b"OLD"   # restored
    assert bi.read_journal(paths)[1] == "absent"


def test_unreadable_journal_reads_unsafe(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "state" / "binary").mkdir(parents=True)
    bi.journal_path(paths).write_text("{broken")
    assert bi.read_journal(paths) == (None, "unsafe")


def test_journal_with_escaping_paths_reads_unsafe(tmp_path):
    # Every journal path is used to MOVE files: a hand-edited journal must never be executed.
    paths = _paths(tmp_path)
    assert bi.write_journal(paths, {"state": "publishing", "stack": "demo", "txn": "t",
                                    "roots": ["../../etc/passwd"], "backups": {}, "at": 1.0})
    assert bi.read_journal(paths) == (None, "unsafe")


def test_commit_failure_keeps_the_backups(tmp_path, monkeypatch):
    """Until `committed` is durable, recovery must still be able to unwind — dropping the
    backups first would make a crash at that instant unrecoverable."""
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src" / "demo" / "bin" / "demo").write_bytes(b"OLD")
    _open(paths, txn="txnF")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnF")
    with monkeypatch.context() as m:                     # only this stub is lifted afterwards
        m.setattr(bi, "write_journal", lambda *a, **k: False)
        assert bi.commit(paths) is False
    assert list((tmp_path / "state" / "binary").glob(".backup-*"))
    ok, _why = _unwind(paths)
    assert ok and (tmp_path / "src/demo/bin/demo").read_bytes() == b"OLD"


def test_no_journal_is_a_noop_for_reads(tmp_path):
    assert bi.read_journal(_paths(tmp_path)) == (None, "absent")


def test_probe_reads_first_line(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    p = tmp_path / "src/demo/bin/demo"
    p.write_text("#!/bin/sh\necho 'demo 1.2.3'\n")
    p.chmod(0o755)
    assert bi.run_probe(paths, ["src/demo/bin/demo", "--version"]) == "demo 1.2.3"


def test_probe_missing_binary(tmp_path):
    with pytest.raises(bi.BinaryInstallError, match="missing or not executable"):
        bi.run_probe(_paths(tmp_path), ["src/demo/bin/demo", "--version"])


def test_probe_nonzero_exit(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    p = tmp_path / "src/demo/bin/demo"
    p.write_text("#!/bin/sh\nexit 3\n")
    p.chmod(0o755)
    with pytest.raises(bi.BinaryInstallError, match="exited 3"):
        bi.run_probe(paths, ["src/demo/bin/demo", "--version"])


def test_probe_classifies_missing_shared_library(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    p = tmp_path / "src/demo/bin/demo"
    p.write_text("#!/bin/sh\n"
                 "echo 'demo: error while loading shared libraries: liblgpio.so.1: "
                 "cannot open shared object file' >&2\nexit 127\n")
    p.chmod(0o755)
    with pytest.raises(bi.BinaryInstallError, match="missing library: liblgpio"):
        bi.run_probe(paths, ["src/demo/bin/demo", "--version"])


def test_build_receipt_hashes_installed_files(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "src" / "demo" / "bin").mkdir(parents=True)
    (tmp_path / "src/demo/bin/demo").write_bytes(b"BINARY")
    e = _entry(_make_tar(tmp_path, {"src/demo/bin/demo": b"BINARY"}))
    rec = bi.build_receipt(paths, "demo", e, ["src/demo/bin/demo"], ["src/demo/bin/demo"],
                           {"src/demo": ""}, "demo 1.0")
    assert rec.file_hashes["src/demo/bin/demo"] == hashlib.sha256(b"BINARY").hexdigest()
    assert rec.components == e.components and rec.artifact_sha256 == e.sha256
    assert rec.registry_baseline == {"src/demo": ""}


def test_require_zstd_refuses_with_apt_command(monkeypatch):
    import shutil as _sh
    monkeypatch.setattr(_sh, "which", lambda _n: None)
    with pytest.raises(bi.BinaryInstallError, match="sudo apt install -y zstd"):
        bi.require_zstd()


@pytest.mark.requires_zstd
def test_extract_allows_ancestor_directory_entries(tmp_path):
    # A real tarball (`tar -C stage -cf . `) carries the intermediate DIRECTORY entries that lead
    # to a publish root. They must be accepted (the root cannot be placed otherwise) — while a
    # FILE at the same level stays refused. Live-found on the Zero's first binary install.
    tar = _make_tar(tmp_path, {"src": ("dir",), "src/demo": ("dir",),
                               "src/demo/bin": ("dir",), "src/demo/bin/demo": b"BINARY"})
    stage = tmp_path / "stage"; stage.mkdir()
    files = bi.validate_and_extract(tar, stage, ROOTS)
    assert files == ["src/demo/bin/demo"]          # dirs are not reported as installed files


@pytest.mark.requires_zstd
def test_extract_still_rejects_file_at_ancestor_level(tmp_path):
    tar = _make_tar(tmp_path, {"src": ("dir",), "src/rogue": b"EVIL",
                               "src/demo/bin/demo": b"OK"})
    stage = tmp_path / "stage"; stage.mkdir()
    with pytest.raises(bi.BinaryInstallError, match="outside this stack's declared publish"):
        bi.validate_and_extract(tar, stage, ROOTS)


def test_publish_never_destroys_sibling_files(tmp_path):
    """THE data-loss regression: a publish root may live INSIDE a git checkout (the daemon
    binary sits next to its tracked sources). Replacing that directory wholesale destroyed
    tracked files on the Zero. Publishing must merge — only the artifact's own paths move."""
    paths = _paths(tmp_path)
    live_dir = tmp_path / "src" / "demo" / "bin"
    live_dir.mkdir(parents=True)
    (live_dir / "demo").write_bytes(b"OLD BINARY")
    (live_dir / "build.sh").write_bytes(b"TRACKED SOURCE")      # must survive
    (live_dir / "README.md").write_bytes(b"TRACKED DOC")        # must survive
    _open(paths, txn="txnX")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnX")
    assert (live_dir / "demo").read_bytes() == b"NEW"
    assert (live_dir / "build.sh").read_bytes() == b"TRACKED SOURCE"
    assert (live_dir / "README.md").read_bytes() == b"TRACKED DOC"


def test_download_is_streamed_not_buffered(tmp_path, monkeypatch):
    """The artifact must never be held whole in RAM: this feature exists for 512 MB boxes.
    A reader that refuses an unbounded read proves chunking."""
    import contextlib
    import io
    tar = _make_tar(tmp_path, {"src/demo/bin/demo": b"B" * 4096})
    e = _entry(tar)
    data = tar.read_bytes()

    class ChunkedOnly(io.BytesIO):
        def read(self, n=-1):
            assert n is not None and n > 0, "download_artifact must read in bounded chunks"
            return super().read(n)

        read1 = read

    monkeypatch.setattr(bi, "_open_stream",
                        lambda url, timeout: contextlib.closing(ChunkedOnly(data)))
    dest = tmp_path / "dl.tar.zst"
    bi.download_artifact(e, dest)
    assert dest.read_bytes() == data


def _venv(tmp_path, rel="build/tools/meshtastic-cli", marker=b"OLD"):
    """A venv-shaped tree: regular files PLUS symlinks pointing outside the runtime root —
    exactly what the per-file path guard refuses to touch."""
    d = tmp_path / rel / ".venv" / "bin"
    d.mkdir(parents=True)
    (d / "pip").write_bytes(marker)
    (d / "meshtastic").write_bytes(marker)
    (d / "python3").symlink_to("/usr/bin/python3")      # ESCAPES the runtime root
    (d / "python").symlink_to("python3")
    return d


def test_displace_dir_moves_a_venv_intact_and_puts_it_back(tmp_path):
    """A provisioned venv is owned and restored as a DIRECTORY. Displacing only its regular
    files left `bin/python3` behind, `python3 -m venv` then treated the environment as existing
    and skipped ensurepip, and the next step failed with "pip install failed" (live-found on
    the Zero)."""
    paths = _paths(tmp_path)
    d = _venv(tmp_path)
    _open(paths, txn="txnS")
    assert bi.displace_dir(paths, "txnS", "build/tools/meshtastic-cli") is True
    assert not (tmp_path / "build" / "tools" / "meshtastic-cli").exists()
    # …the provisioning builds a fresh, BROKEN one in its place, then fails
    d2 = tmp_path / "build" / "tools" / "meshtastic-cli" / ".venv" / "bin"
    d2.mkdir(parents=True)
    (d2 / "half-built").write_bytes(b"NEW")
    ok, why = _unwind(paths)
    assert ok, why
    assert (d / "pip").read_bytes() == b"OLD"                 # the WORKING venv is back
    assert os.path.islink(d / "python3") and os.readlink(d / "python3") == "/usr/bin/python3"
    assert not (d / "half-built").exists()                    # …and the half-built one is gone


def test_displaced_venv_is_dropped_on_commit(tmp_path):
    paths = _paths(tmp_path)
    _venv(tmp_path)
    _open(paths, txn="txnU")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnU")
    assert bi.displace_dir(paths, "txnU", "build/tools/meshtastic-cli")
    assert bi.commit(paths)
    assert list((tmp_path / "state" / "binary").glob(".backup-*")) == []


def test_displace_dir_ignores_an_absent_directory(tmp_path):
    paths = _paths(tmp_path)
    _open(paths, txn="txnV2")
    assert bi.displace_dir(paths, "txnV2", "build/tools/meshtastic-cli") is False


def test_displace_never_moves_a_directory(tmp_path):
    paths = _paths(tmp_path)
    (tmp_path / "build" / "tools" / "x").mkdir(parents=True)
    _open(paths, txn="txnT")
    assert bi.displace(paths, "txnT", ["build/tools/x"]) == {}
    assert (tmp_path / "build" / "tools" / "x").is_dir()


def test_rollback_removes_a_venv_this_run_created(tmp_path):
    """FIRST-TIME provisioning: there is no previous venv to displace, so the directory the run
    is about to create is journaled before the first command. A hard crash mid-provisioning
    otherwise left a half-built venv that no journal, receipt or recovery knew about."""
    paths = _paths(tmp_path)
    _open(paths, txn="txnW")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnW")
    assert bi.displace_dir(paths, "txnW", "build/tools/meshtastic-cli") is False
    bi.note_created_dir(paths, "build/tools/meshtastic-cli")
    half = tmp_path / "build" / "tools" / "meshtastic-cli" / ".venv" / "bin"
    half.mkdir(parents=True)                       # …the crash lands here
    (half / "python3").symlink_to("/usr/bin/python3")
    ok, why = _unwind(paths)                       # the next binary operation recovers
    assert ok, why
    assert not (tmp_path / "build" / "tools" / "meshtastic-cli").exists()


def test_created_dir_survives_a_commit(tmp_path):
    paths = _paths(tmp_path)
    _open(paths, txn="txnW2")
    bi.publish(paths, "demo", _staged(tmp_path), ["src/demo/bin/demo"], "txnW2")
    bi.note_created_dir(paths, "build/tools/meshtastic-cli")
    (tmp_path / "build" / "tools" / "meshtastic-cli").mkdir(parents=True)
    assert bi.commit(paths)
    assert (tmp_path / "build" / "tools" / "meshtastic-cli").is_dir()


def test_journal_with_an_escaping_created_dir_reads_unsafe(tmp_path):
    paths = _paths(tmp_path)
    assert bi.write_journal(paths, {"state": "publishing", "stack": "demo", "txn": "t",
                                    "roots": [], "backups": {},
                                    "created_dirs": ["../../etc"], "at": 1.0})
    assert bi.read_journal(paths) == (None, "unsafe")


def test_rollback_restores_directories_before_the_files_inside_them(tmp_path):
    """ORDER IS THE CONTRACT: a displaced FILE can live inside a displaced DIRECTORY — the
    artifact's binary sits in the source checkout a channel switch sets aside. Restoring files
    first put them back only for the directory restore to wipe them."""
    paths = _paths(tmp_path)
    checkout = tmp_path / "src" / "app"
    (checkout / "bin").mkdir(parents=True)
    (checkout / "tracked.txt").write_text("SOURCE")
    (checkout / "bin" / "artifact").write_bytes(b"ARTIFACT")
    _open(paths, txn="txnO2")
    bi.displace(paths, "txnO2", ["src/app/bin/artifact"])       # the artifact file
    bi.displace_dir(paths, "txnO2", "src/app")                  # …and the checkout around it
    assert not checkout.exists()
    (checkout / "bin").mkdir(parents=True)                      # what the switch built instead
    (checkout / "bin" / "new").write_text("x")
    ok, why = _unwind(paths)
    assert ok, why
    assert (checkout / "tracked.txt").read_text() == "SOURCE"
    assert (checkout / "bin" / "artifact").read_bytes() == b"ARTIFACT"
    assert not (checkout / "bin" / "new").exists()


# ---- switching between the binary and the source channel -----------------------------------------
def _svc(tmp_path, monkeypatch):
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _pins(svc, stack="daemon"):
    return svc._binary_pins(stack)


@pytest.mark.contract
def test_install_binary_channel_dispatches(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    called, done = {}, ActionResult(True, "the binary install's own result")
    monkeypatch.setattr(ControllerService, "binary_install",
                        lambda self, sid, apply=False, **_k: (called.setdefault("args", (sid, apply)), done)[1])
    assert svc.install("daemon", apply=True, source="binary") is done
    assert called["args"] == ("daemon", True)


@pytest.mark.contract
def test_install_binary_channel_refuses_all_stacks(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.install(None, apply=True, source="binary")
    assert not res.ok and "ONE stack at a time" in res.summary


def test_successful_switch_retires_the_binary_for_good(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    stub_adopt(svc)
    res = svc.install("daemon", apply=True, source="pinned")
    assert res.ok, res.summary
    assert brx.receipt_state(svc._paths, "daemon")[0] == "absent"
    assert not (tmp_path / rec.proof_paths[0]).exists()
    assert bi.read_journal(svc._paths)[1] == "absent"                 # transaction committed
    assert list((tmp_path / "state" / "binary").glob(".backup-*")) == []


def test_failed_source_switch_restores_the_binary_without_the_network(tmp_path, monkeypatch, binary_receipt):
    """THE switch regression: the artifact is moved aside locally, so a failed adoption puts
    the EXACT previous install back — no download, no release lookup, no pin re-check. An
    operator switching to source is usually doing it BECAUSE the published binary is behind;
    a restore that re-downloads would hit that same pin gate and refuse."""
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    before = (tmp_path / rec.proof_paths[0]).read_bytes()
    monkeypatch.setattr(ControllerService, "binary_install",
                        lambda *a, **k: pytest.fail("restoring must never reach the network"))
    res = svc.install("daemon", apply=True, source="pinned")          # clone fails in the fake env
    assert not res.ok
    assert any("restored the binary install from disk" in d for d in res.details)
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).read_bytes() == before
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_failed_switch_restores_an_owned_directory_too(tmp_path, monkeypatch, binary_receipt):
    import dataclasses
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    venv = tmp_path / "build" / "tools" / "meshtastic-cli" / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "meshtastic").write_bytes(b"CLI")
    (venv / "python3").symlink_to("/usr/bin/python3")
    assert brx.write_receipt(svc._paths, dataclasses.replace(
        rec, owned_dirs=("build/tools/meshtastic-cli",)))
    svc.invalidate_snapshot()
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok
    assert (venv / "meshtastic").read_bytes() == b"CLI"
    assert os.path.islink(venv / "python3")


def test_switch_refuses_when_the_receipt_cannot_be_read(tmp_path, monkeypatch):
    """"Ownership unknown" must never become a silent switch: the receipt stays as evidence."""
    from lhpc.core import runtime_fs
    svc = _svc(tmp_path, monkeypatch)
    runtime_fs.mkdir(svc._paths, "state", "binary")
    brx.receipt_path(svc._paths, "daemon").write_text("{not json")
    svc.invalidate_snapshot()
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok and "malformed" in res.summary
    assert brx.receipt_path(svc._paths, "daemon").exists()          # evidence retained
    assert bi.read_journal(svc._paths)[1] == "absent"               # …and nothing left open


def test_superseded_receipt_is_retired_on_a_switch(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    """A SUPERSEDED receipt still names files this box owns — `on_binary_channel` (valid only)
    let those bypass retirement entirely."""
    from lhpc.core import source_registry
    import dataclasses
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    # recorded "no source record at install" -> a record appears == the source channel took over
    rec = dataclasses.replace(rec, registry_baseline={"src/loraham-daemon": ""})
    assert brx.write_receipt(svc._paths, rec)
    assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        source_rel="src/loraham-daemon", remote="https://example.invalid/d.git",
        selector="pinned", resolved_commit="d" * 40, adopted_at=1.0, txn_id="later",
        components=("loraham-daemon",)))
    svc.invalidate_snapshot()
    assert brx.receipt_state(svc._paths, "daemon")[0] == "superseded"
    stub_adopt(svc)
    res = svc.install("daemon", apply=True, source="pinned")
    assert res.ok, res.summary
    assert brx.receipt_state(svc._paths, "daemon")[0] == "absent"
    assert not (tmp_path / rec.proof_paths[0]).exists()


def test_source_dry_run_never_retires(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    assert svc.install("daemon", apply=False, source="pinned").ok
    assert (tmp_path / rec.proof_paths[0]).exists()
    assert svc.on_binary_channel("daemon") is True


def test_retire_refuses_when_files_changed(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    (tmp_path / rec.files[0]).write_bytes(b"OPERATOR EDIT")
    res = svc.binary_retire("daemon")
    assert not res.ok and "changed since installation" in res.summary
    assert (tmp_path / rec.files[0]).exists()               # nothing deleted
    # ...and a source install therefore refuses too, instead of clobbering
    res2 = svc.install("daemon", apply=True, source="pinned")
    assert not res2.ok and "changed since installation" in res2.summary


def test_retire_force_ignores_hash_mismatch(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    (tmp_path / rec.files[0]).write_bytes(b"EDIT")
    assert svc.binary_retire("daemon", force=True).ok
    assert brx.receipt_state(svc._paths, "daemon")[0] == "absent"


def test_retire_without_receipt_is_noop(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.binary_retire("daemon")
    assert res.ok and "no binary install" in res.summary


def test_update_binary_to_binary_when_current(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)                                 # components == manifest pins
    seen, done = {}, ActionResult(True, "the binary install's own result")
    monkeypatch.setattr(ControllerService, "binary_install",
                        lambda self, sid, apply=False, **_k: (seen.setdefault("args", (sid, apply)), done)[1])
    # "binary" is what the CLI resolves to for a binary-installed stack with no --source
    assert svc.update("daemon", apply=True, source="binary") is done
    assert seen["args"] == ("daemon", True)                  # fast path, no dialog


def test_update_tries_the_published_binary_even_when_the_receipt_lags(tmp_path, monkeypatch, binary_receipt):
    """An installed receipt behind the manifest pins says nothing about the PUBLISHER: the
    update fetches the index and lets the pin check decide (a lagging artifact is refused there
    with the source offer), instead of steering every binary box into an hours-long build."""
    svc = _svc(tmp_path, monkeypatch)
    stale = {cid: "9" * 40 for cid in _pins(svc)}
    binary_receipt(svc, commits=stale)
    seen, done = {}, ActionResult(True, "the binary install's own result")
    monkeypatch.setattr(ControllerService, "binary_install",
                        lambda self, sid, apply=False, **_k: (seen.setdefault("args", (sid, apply)), done)[1])
    assert svc.update("daemon", apply=True, source="binary") is done
    assert seen["args"] == ("daemon", True)


def test_a_refused_published_binary_offers_the_source(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    stub_pipeline(svc)
    monkeypatch.setattr(bi, "newest_entry", lambda *a: (_ for _ in ()).throw(
        bi.BinaryInstallError("the published binary records a malformed commit")))
    res = svc.update("daemon", apply=True, source="binary")
    assert not res.ok and res.data["offer_source"] is True
    assert any("--source pinned" in c for c in res.next_commands)
    assert any("hours" in d for d in res.details)            # the long-compile warning


@pytest.mark.parametrize("selector", ["dev", "stable", "pinned"])
def test_update_with_explicit_source_selector_points_at_install(tmp_path, monkeypatch, selector, binary_receipt):
    # EVERY source selector is an explicit channel switch — including "pinned" (it must not be
    # silently hijacked into a binary update; audit finding).
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    res = svc.update("daemon", apply=True, source=selector)
    assert not res.ok and "is an install, not an update" in res.summary
    assert any(f"--source {selector}" in c for c in res.next_commands)


def test_update_unaffected_for_source_stacks(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)                                 # daemon on binary
    res = svc.update("kiss", apply=False, source="pinned")   # a source stack
    assert res.ok and res.data["changes"] == 1, res.summary          # its own update plan, no word of an install


def test_freshness_current_and_behind(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    # U9: the binary lane's verdict is the install's target (`newest_entry`), never the pins.
    svc = _svc(tmp_path, monkeypatch)
    stub_pipeline(svc)                                   # the newest entry: "a" * 64, 2026-11-10
    assert svc.binary_freshness("daemon") == {"state": "n/a", "offer": ""}
    binary_receipt(svc, sha="a" * 64)
    assert svc.binary_freshness("daemon")["state"] == "current"
    brx.remove_receipt(svc._paths, "daemon")
    binary_receipt(svc)                                  # another, older artifact
    assert svc.binary_freshness("daemon") == {"state": "behind", "offer": f"daemon-{'a' * 64}.tar.zst"}


def test_clone_required_is_adopted_before_the_overlay(tmp_path, monkeypatch, stub_pipeline):
    # HYBRID stacks (meshcom): the artifact overlays build output, but the run scripts live in
    # the repo — the pinned clone MUST be adopted or the stack installs "fine" and cannot start.
    # (Live-found on the Zero, where a pre-existing clone had masked the gap.)
    svc = _svc(tmp_path, monkeypatch)
    adopted = []

    class _FakeAction:
        status, detail = "done", "cloned"

    class _FakeInstaller:
        # the source-operation guard also asks the installer for its index key + journal state
        def adopt_source(self, comp, *, source="pinned", **kw):
            adopted.append((comp.id, source))
            return _FakeAction()

        def _index_key(self):
            return "source-txn-index"

        def _recover_scan(self):
            return None

        def _pending_journals(self):
            return []

    monkeypatch.setattr(ControllerService, "_installer", lambda self: _FakeInstaller())
    monkeypatch.setattr(bi, "fetch_index",
                        lambda url: (_ for _ in ()).throw(bi.BinaryInstallError("stop here")))
    r = svc.binary_install("meshcom", apply=True)
    assert not r.ok and r.data["binary_failed"] and "rolled_back" not in r.data  # refused at the index
    # the index fetch happens FIRST (gates before mutation), so nothing was adopted yet
    assert adopted == []

    stub_pipeline(svc, download=lambda e, d: (_ for _ in ()).throw(
        bi.BinaryInstallError("stop at the download")))
    r = svc.binary_install("meshcom", apply=True)
    assert not r.ok and r.data["rolled_back"] is True
    assert adopted == []                                # staged FIRST: a failed download moved nothing

    stub_pipeline(svc)                                  # staged; the swap (publish) stops it
    r = svc.binary_install("meshcom", apply=True)
    assert not r.ok and r.data["rolled_back"] is True and "DOWNLOAD-REACHED" in r.summary, r.summary
    assert ("meshcom-qemu", "pinned") in adopted        # adopted inside the transaction, BEFORE the overlay


def test_binary_install_refuses_a_clone_required_checkout_with_local_changes(tmp_path, monkeypatch, stub_pipeline):
    """The ONE place a local file blocks a BINARY install: a component whose artifact only
    overlays build output while the code it runs lives in the repo (`clone_required` — today
    meshcom's QEMU node). There a local file would put operator code under a "pinned" install, so
    the install refuses and names it — even though a source UPDATE carries that same file. Every
    other binary install ships what it runs and never reads a source checkout this way.

    Live-found: `install --source binary` for the daemon succeeded with an untracked file in
    `src/loraham-daemon`, because the daemon declares no `clone_required`.
    """
    from lhpc.core.install import DirtyReport
    svc = _svc(tmp_path, monkeypatch)
    # The installer and the ownership verifier are stubbed as COLLABORATORS: this test is about
    # what the gate does with a dirty verdict, not about how the verdict is computed (that is
    # `dirty_report`'s own tests) nor about proving a real clone's identity. The live run on real
    # hardware exercised the same gate against a genuine git checkout.
    comp = next(c for st in svc.stacks() if st.id == "meshcom"
                for c in st.components if c.id == "meshcom-qemu")
    dest = svc._paths.resolve_source(comp.source.path)
    dest.mkdir(parents=True)

    class _Rec:
        resolved_commit = comp.source.pin_commit

    class _FakeInstaller:
        def dirty_report(self, d, path):
            return DirtyReport(untracked=("notes.txt",))     # an ordinary local addition
        def _index_key(self):
            return "source-txn-index"
        def _recover_scan(self):
            return None
        def _pending_journals(self):
            return []

    monkeypatch.setattr(ControllerService, "_installer", lambda self: _FakeInstaller())
    monkeypatch.setattr(source_registry, "verify_identity",
                        lambda *a, **k: (_Rec(), ""))        # proven ours, at the pin
    stub_pipeline(svc, download=lambda e, d: pytest.fail("must refuse BEFORE downloading anything"))

    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok                                        # refused...
    assert comp.source.path in res.summary                   # ...naming the checkout...
    assert any("notes.txt" in d for d in res.details)        # ...and the file it protects


@pytest.mark.requires_zstd
def test_binary_install_does_not_self_contend_on_its_own_source_guard(tmp_path, monkeypatch):
    """`binary_install` guards every path in `spec.covers`, then adopts the `clone_required`
    checkout inside that same guard. Passing the bare `locked` told adoption the lock was free
    whenever the guard was OURS, so it re-acquired and blocked — reported as "another source
    operation is in progress" naming what is really our own owner record. That made
    `install --source binary` impossible for any stack with `clone_required` (MeshCom, whose
    artifact runs run.sh / gps-relay.py out of the pinned checkout).

    Drives the REAL `binary_install` against a local index. An earlier version of this test only
    asserted the source path appeared in `spec.covers`, which passes with the bug present.
    """
    import json as _json

    from lhpc.core import binary_install as _bi

    # The guard/adoption logic under test is platform-independent; the target only names the
    # index entry, and the module fixture forces the supported one — skipping where the host is
    # not aarch64 meant this never ran on CI's x86_64 runners, the one place the self-contention
    # bug would be noticed if it came back.
    svc = _svc(tmp_path, monkeypatch)
    target = "aarch64-trixie"
    spec = svc.binary_spec("meshcom")

    idx = {"schema": 3, "stacks": {"meshcom": [{
        "filename": "meshcom-" + "0" * 64 + ".tar.zst", "url": "https://example.invalid/meshcom.tar.zst",
        "sha256": "0" * 64, "size": 1024, "built_from": "b" * 40,
        # The index must record a commit for EVERY covered component or the coverage check
        # refuses the entry before adoption is ever reached.
        "components": {c.id: (c.source.pin_commit if c.source else "a" * 40)
                       for c in svc.stack("meshcom").components
                       if c.id in spec.covers},
        "runtime_deps": [], "target": target, "os": target.split("-", 1)[1],
        "smoke": {"mode": "mandatory", "result": "passed"}, "lhpc_commit": "d" * 40,
        "builder_commit": "e" * 40, "container_digest": "debian@sha256:" + "f" * 64,
        "extract_to": "runtime-root", "published_at": "2026-01-01T00:00:00Z",
        "inputs": {}}]}}
    monkeypatch.setattr(_bi, "_http_get",
                        lambda url, max_bytes: _json.dumps(idx).encode())

    class _ReachedAdoption(Exception):
        pass

    seen = {}
    inst_cls = type(svc._installer())
    _real_adopt = inst_cls.adopt_source

    def _spy(self, comp, source="pinned", locked=False, **_kw):
        seen["comp"], seen["locked"] = comp.id, locked
        # Prove the contention is REAL and not hypothetical: at this exact point, an adoption
        # told the lock is free (the old `locked=locked`) is refused by our own guard.
        _blind = _real_adopt(self, comp, source=source, locked=False)
        seen["blind"] = (_blind.status, _blind.detail or "")
        raise _ReachedAdoption()

    monkeypatch.setattr(inst_cls, "adopt_source", _spy)
    # Staging comes first (nothing outside the staging directory changes): the artifact is answered locally.
    monkeypatch.setattr(_bi, "download_artifact", lambda *a, **k: None)
    monkeypatch.setattr(_bi, "validate_and_extract", lambda *a, **k: [])

    dest = svc._paths.resolve_source("src/meshcom-qemu-raspi")
    assert not dest.is_dir(), "the checkout must be absent so adoption is required"
    # The adoption runs inside the binary transaction: the spy's exception is a rolled-back failure.
    r = svc.binary_install("meshcom", apply=True)
    assert not r.ok and r.data.get("unexpected") == "_ReachedAdoption" and r.data.get("rolled_back"), r

    assert seen["comp"] == "meshcom-qemu"
    assert seen["locked"] is True, "adoption must be told the source lock is already held"
    assert seen["blind"][0] == "failed", (
        "an adoption told the lock is free must be refused here — that refusal IS the bug this "
        f"guards against, so if it stops happening the test is no longer proving anything "
        f"(got {seen['blind']})")
    assert "in progress" in seen["blind"][1] or "busy" in seen["blind"][1].lower(), seen["blind"]
    assert "src/meshcom-qemu-raspi" in set(svc._binary_source_paths("meshcom")), (
        "the guard covers the very path adoption needs — that is why it self-contended")
    assert "meshcom-qemu" in spec.clone_required


def test_switch_plan_counts_a_change_even_when_sources_exist(tmp_path, monkeypatch, binary_receipt):
    # The CLI's dry-run short-circuit skips apply when `changes == 0`. With the source dirs
    # already present the adoption plan is empty, so the RETIREMENT must be counted — otherwise
    # `lhpc install <stack> --source pinned --yes` reports "Nothing to do" and silently leaves
    # the stack on the binary channel (live-found on the Zero).
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    res = svc.install("daemon", apply=False, source="pinned")
    assert res.data.get("changes", 0) >= 1
    assert any("retire the binary install" in d for d in res.details)


def test_switch_plan_unchanged_without_receipt(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.install("daemon", apply=False, source="pinned")
    assert not any("retire the binary install" in d for d in res.details)


def test_retire_leaves_sibling_source_files_intact(tmp_path, monkeypatch, binary_receipt):
    """Retirement removes ONLY the receipt's own files and prunes only the directories they
    left empty — a source directory that also holds tracked files must survive untouched."""
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    live_dir = (tmp_path / rec.files[0]).parent
    (live_dir / "build.sh").write_bytes(b"TRACKED")
    assert svc.binary_retire("daemon").ok
    assert not (tmp_path / rec.files[0]).exists()          # artifact gone
    assert (live_dir / "build.sh").read_bytes() == b"TRACKED"   # source intact
    assert live_dir.is_dir()                                # shared dir not pruned


def _running(monkeypatch, comps):
    monkeypatch.setattr(ControllerService, "_binary_running_components", lambda self, sid: comps)


def test_binary_install_refuses_while_running(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """A binary update replaces the very executable/firmware the stack is running from — the
    authoritative recheck happens UNDER the held locks."""
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    _running(monkeypatch, ["loraham-daemon"])
    # the read-only gates (index, pins, target) run first — the RUNNING check guards the
    # mutation, under the held locks
    stub_pipeline(svc, download=lambda e, d: (_ for _ in ()).throw(AssertionError("must not download")))
    res = svc.binary_install("daemon", apply=True)
    assert not res.ok and "running" in res.summary


def test_binary_retire_refuses_while_running(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    _running(monkeypatch, ["loraham-daemon"])
    res = svc.binary_retire("daemon")
    assert not res.ok and "running" in res.summary
    assert (tmp_path / rec.files[0]).exists()          # nothing deleted


def test_retire_keeps_the_receipt_when_a_file_cannot_be_removed(tmp_path, monkeypatch, binary_receipt):
    """A swallowed unlink failure would leave binary files with NO ownership record."""
    import os as _os
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    # Patched process-wide: retirement unlinks through `os` directly (binary_install.py has no
    # FileSystem seam for removal), and a chmod-based refusal does not bind for root.
    monkeypatch.setattr(_os, "unlink",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("EPERM")))
    res = svc.binary_retire("daemon", force=True)
    assert not res.ok and "INCOMPLETE" in res.summary
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"   # still owned


def test_update_source_binary_on_a_source_stack_routes_to_binary_install(tmp_path, monkeypatch):
    """`--source binary` on a source-installed stack must reach the binary channel. The source
    planners only understand pinned/dev/stable, so the selector used to be ignored and a full
    SOURCE update ran instead."""
    svc = _svc(tmp_path, monkeypatch)
    seen = {}

    def _plan(self, sid, apply=False, locked=False, **_k):
        seen["args"] = (sid, apply)
        return ActionResult(True, "binary plan")
    monkeypatch.setattr(ControllerService, "binary_install", _plan)
    res = svc.update("daemon", apply=False, source="binary")
    assert res.ok and seen["args"] == ("daemon", False)


def test_update_source_binary_refuses_where_unavailable(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.update("kiss", apply=False, source="binary")
    assert not res.ok and "no prebuilt binary is published" in res.summary


def test_update_of_a_covered_component_names_its_stack(tmp_path, monkeypatch, binary_receipt):
    """A bare `lhpc update <component>` on a binary-installed stack: the CLI's lane is `binary` (stack_lane), and the
    component ships inside its stack's artifact, so the refusal names the stack's binary update."""
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc, "daemon")
    res = svc.update("loraham-daemon", apply=False, source=svc.stack_lane("loraham-daemon"))
    assert not res.ok and "it ships in the 'daemon' binary" in res.summary
    assert res.next_commands == ["lhpc update daemon --source binary --yes"]


@pytest.mark.parametrize("comp, stack", [("loraham-daemon", "daemon"), ("meshcom-firmware", "meshcom")])
def test_update_source_binary_of_a_covered_component_names_its_stack(tmp_path, monkeypatch, comp, stack):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.update(comp, apply=False, source="binary")
    assert not res.ok and f"it ships in the '{stack}' binary" in res.summary
    assert res.next_commands == [f"lhpc update {stack} --source binary --yes"]


def test_a_covered_component_where_its_stacks_binary_is_unavailable_keeps_the_source_update(tmp_path, monkeypatch):
    # never a pointer to a command that is refused in turn: the stack's own reason, and the target's source update
    svc = _svc(tmp_path, monkeypatch)
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "")
    res = svc.update("loraham-daemon", apply=False, source="binary")
    assert not res.ok and "it ships in the 'daemon' binary" in res.summary
    assert "this platform is not a supported binary target" in res.summary
    assert res.next_commands == ["lhpc update loraham-daemon --source pinned --yes"]


@pytest.mark.parametrize("target, target_os, reason", [
    ("loraham-kiss-tnc", "aarch64-trixie", "no prebuilt binary is published"),   # its stack (kiss) has no binary
    ("meshtastic", "", "this platform is not a supported binary target"),        # a stack whose id is a component's
])
def test_a_stack_or_a_component_of_a_stack_without_a_binary_keeps_its_own_refusal(tmp_path, monkeypatch, target,
                                                                                   target_os, reason):
    """Control (green before the fix too): a stack id, or a component of a stack that declares no binary, keeps its
    own refusal (kills the own-id and binary-stack mutants)."""
    svc = _svc(tmp_path, monkeypatch)
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: target_os)
    res = svc.update(target, apply=False, source="binary")
    assert not res.ok and reason in res.summary and "ships in" not in res.summary
    assert res.next_commands == [f"lhpc update {target} --source pinned --yes"]


def _names_its_stack(summary: str, stack: str) -> bool:
    """The refusal's category (no binary of its own) and its owner, not its whole wording."""
    return "no binary of its own" in summary and f"with the '{stack}' stack" in summary


@pytest.mark.parametrize("comp, stack", [("meshtastic-gps", "meshtastic"), ("meshcom-gps", "meshcom"),
                                         ("meshcom-gps-relay", "meshcom")])
def test_update_of_an_uncovered_component_of_a_binary_stack_names_its_stack(tmp_path, monkeypatch, binary_receipt,
                                                                             comp, stack):
    """A bare `lhpc update <component>` of a component the stack's binary does not ship (lhpc's own GPS
    bridges, a part on the shipped component's checkout): the CLI's lane is `binary` (stack_lane), and nothing of its
    own updates there, so the refusal names the stack's binary update and lhpc's own update."""
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc, stack)
    res = svc.update(comp, apply=False, source=svc.stack_lane(comp))
    assert not res.ok and _names_its_stack(res.summary, stack) and "ships in" not in res.summary
    assert res.next_commands == [f"lhpc update {stack} --source binary --yes", "lhpc self-update"]


def test_an_uncovered_component_where_its_stacks_binary_is_unavailable_names_the_stacks_own_update(tmp_path,
                                                                                                    monkeypatch):
    # never a pointer to a command refused in turn: no `--source pinned` of a component without a source
    svc = _svc(tmp_path, monkeypatch)
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "")
    res = svc.update("meshtastic-gps", apply=False, source="binary")
    assert not res.ok and _names_its_stack(res.summary, "meshtastic")
    assert "this platform is not a supported binary target" in res.summary
    assert res.next_commands == ["lhpc update meshtastic --yes", "lhpc self-update"]


def test_update_source_binary_refuses_the_all_target(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = svc.update("", apply=False, source="binary")
    assert not res.ok and "ONE stack at a time" in res.summary


def _on_binary(svc, binary_receipt, stack):
    """`stack` installed from its binary, the receipt tied to the source records of today."""
    rec = binary_receipt(svc, stack)
    base, _ = bi.registry_baseline(svc._paths, svc._binary_source_paths(stack))
    assert brx.write_receipt(svc._paths, dataclasses.replace(rec, registry_baseline=base))
    svc.invalidate_snapshot()
    assert svc.on_binary_channel(stack)


def _update_everything(svc, monkeypatch):
    """(result, what it built) of a bare `lhpc update --yes`; the gate's network reads and the builds are stubbed."""
    from lhpc.core import stable_lane
    monkeypatch.setattr(stable_lane, "update_gate", lambda run, paths, items, source, remote_of, pin_target: (
        {c.source.path: "pinned" for _, c in items}, {}, [], {}, {}))
    built = []
    monkeypatch.setattr(ControllerService, "build", lambda self, target, **k: (
        built.append(target), ActionResult(True, "built"))[1])
    return svc.update("", apply=True), built


@pytest.mark.parametrize("stack", ["daemon", "meshcom"])       # RadioLib has no checkout; the relay shares the node's
def test_an_update_of_everything_leaves_what_a_binary_covers(tmp_path, monkeypatch, binary_receipt, stub_adopt, stack):
    svc = _svc(tmp_path, monkeypatch)
    _on_binary(svc, binary_receipt, stack)
    seen = stub_adopt(svc)
    res, built = _update_everything(svc, monkeypatch)
    assert res.ok and seen == [] == built, (res, seen)
    assert svc.on_binary_channel(stack)


def test_an_update_of_everything_moves_and_builds_the_part_beside_a_binary(tmp_path, monkeypatch, binary_receipt,
                                                                           stub_adopt):
    svc = _svc(tmp_path, monkeypatch)
    bridge = svc.stack("meshtastic").component("meshtastic-bridge")
    svc._paths.resolve_source(bridge.source.path).mkdir(parents=True)
    _on_binary(svc, binary_receipt, "meshtastic")
    seen = stub_adopt(svc)
    res, built = _update_everything(svc, monkeypatch)
    assert res.ok and [path for path, *_ in seen] == [bridge.source.path], (res, seen)
    assert built == ["meshtastic-bridge"]                      # a build of the app is refused on Binary
    assert svc.on_binary_channel("meshtastic")


def test_failed_set_aside_removes_what_the_switch_already_adopted(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    """A later group's set-aside failing mid-switch must undo the checkouts the switch already
    adopted for earlier groups BEFORE the binary comes back, as every other failed switch does."""
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    seen = stub_adopt(svc)
    # The daemon checkout is absent (adopted first); RadioLib is marked for replacement and its
    # set-aside fails. Both collaborators are stubbed: the plan and the transaction's write.
    monkeypatch.setattr(ControllerService, "switch_source_plan",
                        lambda self, groups, owned_files=(): ({RADIOLIB_PATH}, []))
    monkeypatch.setattr(ControllerService, "_preserve_replaced_source",
                        lambda self, txn, rel: "the switch transaction is not writable")
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok
    assert seen[0][0] == DAEMON_PATH                                   # adopted before the failure
    assert source_registry.read_record(svc._paths, DAEMON_PATH) is None   # the adopted checkout is gone
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).exists()                     # …and the artifact is back


def test_superseded_web_job_puts_the_artifact_back(tmp_path, monkeypatch, binary_receipt):
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    res = svc.install("daemon", apply=True, source="pinned", on_admit=lambda: False)
    assert not res.ok and "superseded" in res.summary
    assert (tmp_path / rec.proof_paths[0]).exists()
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"
    assert bi.read_journal(svc._paths)[1] == "absent"


# ---- the selector a channel switch is asked for ---------------------------------------------------
DAEMON_PATH = "src/loraham-daemon"


RADIOLIB_PATH = "src/RadioLib"
LIBCH341_PATH = "src/libch341-spi-userspace"


def _svc_binary_switch_selector(tmp_path, monkeypatch):
    """A REAL runner: these tests turn on actual git checkouts (HEAD, remote, dirtiness), which
    is exactly what the switch pre-flight reads. No network — every repo is local.

    `RealSystem` also scans the REAL procfs, so `_binary_running_components()` saw whatever the
    developer's box happened to be running: with the daemon up, eight of these failed with
    "Refusing to retire ... component(s) running", and passed again once it was stopped. A suite
    whose colour depends on machine state gets believed when it should not be, or ignored when it
    should not be. The running-probe is therefore stubbed here; the tests that are ABOUT that
    refusal set their own (see `_running`).
    """
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    monkeypatch.setattr(ControllerService, "_binary_running_components", lambda self, sid: [])
    return ControllerService(system=RealSystem(), paths=Paths(runtime_root=tmp_path))


def test_the_binary_switch_fixture_ignores_the_real_machine(tmp_path, monkeypatch):
    """This fixture builds a service on `RealSystem`, whose process probe scans the REAL procfs.
    Eight tests in this file failed whenever the developer's own daemon was running ("Refusing to
    retire ... component(s) running") and passed when it was stopped.

    A suite whose result depends on machine state gets believed when it should not be — so the
    running-probe is stubbed here, and tests ABOUT the refusal set their own.
    """
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    assert svc._binary_running_components("daemon") == [], (
        "the fixture must not consult the real machine")


def _checkout(git, svc, tmp_path, rel, comp_id, *, commits=2, remote=None, dirty=False,
              at_first=False):
    """A REAL managed checkout at `rel` with an ownership record — the state an operator has
    after a source install (or, for meshcom, after a binary install kept its pinned clone).

    Returns the commit the checkout sits at.
    """
    comp = next(c for st in svc.stacks() for c in st.components if c.id == comp_id)
    origin = remote if remote is not None else (comp.source.remote or "https://x.invalid/r.git")
    d = tmp_path / rel
    d.mkdir(parents=True, exist_ok=True)
    git(d, "init", "-q", "-b", "main")
    shas = []
    for i in range(commits):
        (d / f"f{i}").write_text(str(i))
        git(d, "add", "-A")
        git(d, "commit", "-q", "-m", f"c{i}")
        shas.append(git(d, "rev-parse", "HEAD"))
    git(d, "remote", "add", "origin", origin)
    if at_first:
        git(d, "checkout", "-q", shas[0])
    head = git(d, "rev-parse", "HEAD")
    assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        source_rel=rel, remote=origin, selector="pinned", resolved_commit=head,
        adopted_at=1.0, txn_id="txn-" + comp_id, components=(comp_id,)))
    if dirty:
        # a TRACKED modification: an ADDED file no longer blocks a takeover (it is carried
        # across an update), so the refusal this exercises must be a real source change.
        (d / "f0").write_text("operator edited upstream")
    return head


def test_pinned_checkout_switching_to_dev_is_replaced(tmp_path, monkeypatch, binary_receipt, stub_adopt, git):
    """The reported case: meshcom keeps its PINNED clone on the binary channel, the operator
    asks for `dev`, and the pinned tree used to be accepted as "already installed"."""
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    binary_receipt(svc)
    _checkout(git, svc, tmp_path, DAEMON_PATH, "loraham-daemon")
    monkeypatch.setattr(ControllerService, "_frozen_ref",
                        lambda self, comp, sel: (("f" * 40, "dev tip"), ""))
    seen = stub_adopt(svc)
    res = svc.install("daemon", apply=True, source="dev")
    assert res.ok, res.summary
    assert (DAEMON_PATH, "dev", True) in seen, "the pinned tree must be REPLACED, not skipped"


def test_dev_checkout_switching_to_pinned_reaches_the_pin(tmp_path, monkeypatch, binary_receipt, stub_adopt, git):
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    binary_receipt(svc)
    _checkout(git, svc, tmp_path, DAEMON_PATH, "loraham-daemon")   # at some other commit
    seen = stub_adopt(svc)
    res = svc.install("daemon", apply=True, source="pinned")
    assert res.ok, res.summary
    assert (DAEMON_PATH, "pinned", True) in seen


def test_checkout_already_at_the_pin_is_a_no_op(tmp_path, monkeypatch, binary_receipt, git):
    """An already-correct checkout must not be re-cloned."""
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    binary_receipt(svc)
    comp = next(c for st in svc.stacks() for c in st.components if c.id == "loraham-daemon")
    head = _checkout(git, svc, tmp_path, DAEMON_PATH, "loraham-daemon")
    import dataclasses
    pinned_here = dataclasses.replace(comp, source=dataclasses.replace(comp.source, pin_commit=head))
    replace, refusals = svc.switch_source_plan(
        [(DAEMON_PATH, pinned_here, "pinned", (head, ""))], owned_files=())
    assert replace == set() and refusals == []


@pytest.mark.parametrize("kind", ["dirty", "wrong-remote"])
def test_unprovable_checkout_refuses_without_retiring_the_binary(tmp_path, monkeypatch, kind, binary_receipt, git):
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    _checkout(git, svc, tmp_path, DAEMON_PATH, "loraham-daemon",
              dirty=(kind == "dirty"))
    if kind == "wrong-remote":     # re-pointed by hand: origin != the recorded remote (a recorded one is LHPC's clone)
        git(tmp_path / DAEMON_PATH, "remote", "set-url", "origin", "https://elsewhere.invalid/other.git")
    monkeypatch.setattr(ControllerService, "binary_retire",
                        lambda *a, **k: pytest.fail("the binary must not be touched"))
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok and "cannot be taken over" in res.summary
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).exists()
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_second_group_failing_restores_the_binary_and_undoes_what_it_created(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    """One source group succeeds, a later one fails: the previous binary must be back, and the
    checkout this switch created must be gone again (a pre-existing one is never touched)."""
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    seen = stub_adopt(svc, fail_paths=(RADIOLIB_PATH,))
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok and "FAILED" in res.summary
    assert {p for p, _s, _f in seen} == {DAEMON_PATH, RADIOLIB_PATH, LIBCH341_PATH}
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"      # the binary is back
    assert (tmp_path / rec.proof_paths[0]).read_bytes() == b"ELF"
    assert source_registry.record_state(svc._paths, DAEMON_PATH)[0] == "absent"
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_incomplete_ownership_record_rolls_the_switch_back(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    stub_adopt(svc, record=False)          # adoption "succeeds" but records nothing
    res = svc.install("daemon", apply=True, source="pinned")
    assert not res.ok and "ownership record" in res.summary
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).exists()


def test_failed_hmac_enablement_restores_the_binary_and_open_auth(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    """MeshCom source adoption succeeds but the password cannot be enabled: the switch is not
    complete, so the binary (which runs OPEN auth) must be restored unchanged."""
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    rec = binary_receipt(svc, stack="meshcom")
    stub_adopt(svc)
    monkeypatch.setattr(ControllerService, "hmac_set_secret",
                        lambda self, sid, action, **k: ActionResult(False, "keyfile unwritable"))
    res = svc.install("meshcom", apply=True, source="pinned")
    assert not res.ok and "HMAC password" in res.summary
    assert brx.receipt_state(svc._paths, "meshcom")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).exists()
    hc = svc._hmac_component("meshcom")
    assert svc._resolved_param_value("meshcom", "run", hc.id, "password_file") == ""
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_complete_switch_commits_the_retirement(tmp_path, monkeypatch, binary_receipt, stub_adopt):
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    stub_adopt(svc)
    res = svc.install("daemon", apply=True, source="pinned")
    assert res.ok, res.summary
    assert brx.receipt_state(svc._paths, "daemon")[0] == "absent"
    assert not (tmp_path / rec.proof_paths[0]).exists()
    assert bi.read_journal(svc._paths)[1] == "absent"
    assert list((tmp_path / "state" / "binary").glob(".backup-*")) == []


def _baseline_receipt(binary_receipt, svc, stack, paths_):
    """A binary receipt whose registry baseline records the CURRENT txn id of each covered
    source path — the comparison that decides valid vs superseded."""
    rec = binary_receipt(svc, stack=stack)
    import dataclasses
    base = {}
    for rel in paths_:
        state, rrec, _why = source_registry.record_state(svc._paths, rel)
        base[rel] = rrec.txn_id if (state == "valid" and rrec) else ""
    rec = dataclasses.replace(rec, registry_baseline=base)
    assert brx.write_receipt(svc._paths, rec)
    svc.invalidate_snapshot()
    return rec


def test_meshcom_pinned_clone_is_restored_when_hmac_fails(tmp_path, monkeypatch, stub_adopt, git, binary_receipt):
    """THE realistic case: meshcom keeps its PINNED clone on the binary channel, `--source dev`
    replaces it, and the HMAC step then fails. The clone, its ownership record AND the binary
    receipt must all be back — a restored receipt whose baseline no longer matches the registry
    reads SUPERSEDED, which is not a restored install."""
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    qemu_path = next(c.source.path for st in svc.stacks() for c in st.components
                     if c.id == "meshcom-qemu")
    head = _checkout(git, svc, tmp_path, qemu_path, "meshcom-qemu")
    old_txn = source_registry.record_state(svc._paths, qemu_path)[1].txn_id
    rec = _baseline_receipt(binary_receipt, svc, "meshcom", [qemu_path])
    assert brx.receipt_state(svc._paths, "meshcom")[0] == "valid"

    monkeypatch.setattr(ControllerService, "_frozen_ref",
                        lambda self, comp, sel: (("f" * 40, "dev tip"), ""))
    stub_adopt(svc)                       # replaces the clone, writes a NEW record
    monkeypatch.setattr(ControllerService, "hmac_set_secret",
                        lambda self, sid, action, **k: ActionResult(False, "keyfile unwritable"))

    res = svc.install("meshcom", apply=True, source="dev")
    assert not res.ok and "HMAC password" in res.summary
    # the pinned clone is back, at its old commit and under its old ownership record
    assert git(tmp_path / qemu_path, "rev-parse", "HEAD") == head
    state, rrec, _why = source_registry.record_state(svc._paths, qemu_path)
    assert state == "valid" and rrec.txn_id == old_txn
    # …so the restored receipt is VALID, not superseded
    assert brx.receipt_state(svc._paths, "meshcom")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).exists()
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_replaced_first_source_is_restored_when_a_later_group_fails(tmp_path, monkeypatch, stub_adopt, git, binary_receipt):
    """First group: a pre-existing checkout is REPLACED. Second group fails. The first checkout
    and its record must return to their pre-switch state."""
    svc = _svc_binary_switch_selector(tmp_path, monkeypatch)
    head = _checkout(git, svc, tmp_path, DAEMON_PATH, "loraham-daemon")
    old_txn = source_registry.record_state(svc._paths, DAEMON_PATH)[1].txn_id
    rec = _baseline_receipt(binary_receipt, svc, "daemon", [DAEMON_PATH])
    monkeypatch.setattr(ControllerService, "_frozen_ref",
                        lambda self, comp, sel: (("f" * 40, "dev tip"), ""))
    stub_adopt(svc, fail_paths=(RADIOLIB_PATH,))

    res = svc.install("daemon", apply=True, source="dev")
    assert not res.ok and "FAILED" in res.summary
    assert git(tmp_path / DAEMON_PATH, "rev-parse", "HEAD") == head
    state, rrec, _why = source_registry.record_state(svc._paths, DAEMON_PATH)
    assert state == "valid" and rrec.txn_id == old_txn
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"
    assert (tmp_path / rec.proof_paths[0]).read_bytes() == b"ELF"
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_binary_update_probe_verdict_resolves_against_the_receipt_head(tmp_path, monkeypatch, binary_receipt,
                                                                       stub_pipeline):
    """The binary branch of the freshness probe must record the head it judged (the receipt's
    component commit — the same head the status probe reports), or effective_status() shows
    "unchecked" forever and the console can never render the verdict it just computed."""
    from lhpc.core import stackupdates
    svc = _svc(tmp_path, monkeypatch)
    stub_pipeline(svc)
    binary_receipt(svc, sha="a" * 64)                   # valid receipt == the newest published entry
    comp = svc.stack("daemon").main_component
    entry = svc._update_probe(comp)
    head = svc.binary_receipt_state("daemon")[1].components[comp.id]
    assert entry["channel"] == "binary" and entry["local_head_at_check"] == head
    key = stackupdates.lane_key(svc, comp, True, stackupdates.lhpc_heads(svc._paths))   # today's binary key
    assert stackupdates.effective_status(entry, head, key) == stackupdates.UP_TO_DATE


def test_binary_install_journal_failure_is_a_typed_refusal(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """A journal that cannot be written refuses with the source command, never a traceback,
    and leaves no staging directory behind."""
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc)
    stub_pipeline(svc)
    monkeypatch.setattr(bi, "open_txn", lambda *a, **k: (_ for _ in ()).throw(
        bi.BinaryInstallError("journal unwritable")))
    res = svc.binary_install("daemon", apply=True)
    assert not res.ok and "journal unwritable" in res.summary
    assert any("--source pinned" in c for c in res.next_commands)
    assert not list((tmp_path / "state").glob("lhpc-binary-*"))



def _stale_clone_fixture(tmp_path, monkeypatch, dirty):
    """meshcom-qemu's checkout present, proven ours, at an OLDER commit than the pin (the
    0.9.2 -> 0.10.0 upgrade case); `update` and the adoption are stubbed to record the call and to move it
    (`state["fail"]`, when set, is the detail the next adoption fails with AFTER moving it)."""
    from lhpc.core.install import DirtyReport
    svc = _svc(tmp_path, monkeypatch)
    comp = next(c for st in svc.stacks() if st.id == "meshcom"
                for c in st.components if c.id == "meshcom-qemu")
    svc._paths.resolve_source(comp.source.path).mkdir(parents=True)
    state = {"commit": "0" * 40, "updated": [], "adopted": []}

    class _Rec:
        @property
        def resolved_commit(self):
            return state["commit"]

    state["dirty"] = dirty

    class _FakeInstaller:
        def dirty_report(self, d, path):
            return DirtyReport(untracked=("notes.txt",)) if state["dirty"] else DirtyReport()
        def adopt_source(self, c, *, force=False, source="pinned", pinned_expected=None,
                         locked=False):
            state["adopted"].append((c.id, source, force, locked, (pinned_expected or ("",))[0]))
            state["commit"] = (pinned_expected or (c.source.pin_commit,))[0]   # the real adoption moves it

            class _Done:
                status, detail = "done", "moved to the pin"
            if state.get("fail"):
                _Done.status, _Done.detail = "failed", state.pop("fail")
            return _Done()
        def _index_key(self):
            return "source-txn-index"
        def _recover_scan(self):
            return None
        def _pending_journals(self):
            return []

    def _update(self, target="", apply=False, source="pinned", **kw):
        state["updated"].append((target, apply, source))
        state["commit"] = comp.source.pin_commit             # the real update moves it
        from lhpc.core.services import ActionResult
        return ActionResult(True, f"Update applied for '{target}'.")

    monkeypatch.setattr(ControllerService, "_installer", lambda self: _FakeInstaller())
    monkeypatch.setattr(ControllerService, "update", _update)
    monkeypatch.setattr(source_registry, "verify_identity", lambda *a, **k: (_Rec(), ""))
    return svc, comp, state


@pytest.mark.parametrize("detail", ["prior-in-use: the update activated the new source, but its archived prior is kept",
                                    "prior-dirty: the update activated the new source, but the archived prior holds"])
def test_an_adoption_that_activated_the_new_checkout_and_failed_is_moved_back(tmp_path, monkeypatch, stub_pipeline,
                                                                              detail):
    """G2-RELP1b B1: `prior-in-use` / `prior-dirty` fail AFTER the new checkout is active; the journal keeps the
    previous commit, so the rollback moves it back (the old binary never runs the new run scripts)."""
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    stub_pipeline(svc)
    state["fail"] = detail
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and detail in res.summary, res.summary
    assert state["adopted"] == [("meshcom-qemu", "pinned", True, True, comp.source.pin_commit),
                                ("meshcom-qemu", "pinned", True, True, "0" * 40)], res   # RED before: no move back
    assert state["commit"] == "0" * 40


def test_an_adoption_that_failed_and_changed_nothing_is_not_moved_back(tmp_path, monkeypatch, stub_pipeline):
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    stub_pipeline(svc)
    state["fail"] = "clone failed"
    state["commit"] = "0" * 40
    real = ControllerService._installer

    def _unmoved(self):                                        # a failure that changed nothing: still at 0*40
        inst = real(self)
        adopt = inst.adopt_source

        def _adopt(c, **kw):
            failing = bool(state.get("fail"))
            out = adopt(c, **kw)
            if failing:
                state["commit"] = "0" * 40
            return out
        inst.adopt_source = _adopt
        return inst
    monkeypatch.setattr(ControllerService, "_installer", _unmoved)
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and "clone failed" in res.summary, res.summary
    assert state["adopted"] == [("meshcom-qemu", "pinned", True, True, comp.source.pin_commit)], res
    assert state["commit"] == "0" * 40


def test_the_rollback_moves_a_stable_checkout_back_on_the_stable_lane(tmp_path, monkeypatch, stub_pipeline):
    """G2-RELP1b B2: the journal keeps the checkout's selector; the rollback restores the previous commit on it, so a
    failed binary install never turns a stable checkout into a pinned one."""
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        source_rel=comp.source.path, remote=comp.source.remote, selector="stable", resolved_commit="0" * 40,
        adopted_at=1.0, txn_id="t-stable", components=(comp.id,)))
    stub_pipeline(svc)                                         # the swap stops at DOWNLOAD-REACHED
    res = svc.binary_install("meshcom", apply=True)
    assert "DOWNLOAD-REACHED" in res.summary and res.data["rolled_back"], res.summary
    assert state["adopted"] == [("meshcom-qemu", "pinned", True, True, comp.source.pin_commit),
                                ("meshcom-qemu", "stable", True, True, "0" * 40)], res   # RED before: "pinned"


def test_a_clean_clone_at_an_older_pin_is_moved_to_the_pin(tmp_path, monkeypatch, stub_pipeline):
    """Upgrading 0.9.2 -> 0.10.0 left src/meshcom-qemu-raspi at the old pin, and
    `lhpc update meshcom --source binary` refused ("is at 74a3a081f, the pin is 209afe986") until
    the operator ran `lhpc update meshcom-qemu --source pinned` by hand (found on zero2w-ref). A CLEAN
    checkout of ours is now moved under the install's own locks, by the adoption a missing checkout gets."""
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    stub_pipeline(svc)                                         # the swap stops at DOWNLOAD-REACHED
    res = svc.binary_install("meshcom", apply=True)
    # moved to the pin inside the transaction, then moved back by the rollback of the failed swap
    assert state["adopted"] == [("meshcom-qemu", "pinned", True, True, comp.source.pin_commit),
                                ("meshcom-qemu", "pinned", True, True, "0" * 40)], res
    assert state["commit"] == "0" * 40                         # the checkout is exactly as before
    assert state["updated"] == []                              # no source update inside the install
    assert "DOWNLOAD-REACHED" in res.summary and res.data["rolled_back"], res.summary   # past the clone gate


def test_a_checkout_made_dirty_before_the_locks_is_refused_and_nothing_moved_before_them(
        tmp_path, monkeypatch, stub_pipeline):
    """Barrier (no sleeps): the clone is clean when the install starts and a concurrent operation edits it
    between the start and the install's locks. Nothing was moved before the locks, and the locked decision
    (the dirty tree) refuses."""
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    stub_pipeline(svc, download=lambda e, d: pytest.fail("must refuse BEFORE downloading anything"))
    at_lock = []
    real_admit = ControllerService._admit

    def _barrier(self, *a, **k):
        if not at_lock:                                        # the first lock; a nested acquire re-enters it
            at_lock.append((list(state["updated"]), list(state["adopted"])))
            state["dirty"] = True                              # the concurrent edit, before the lock
        return real_admit(self, *a, **k)
    monkeypatch.setattr(ControllerService, "_admit", _barrier)
    res = svc.binary_install("meshcom", apply=True)
    assert at_lock == [([], [])]                               # the lock was reached, nothing moved before it
    assert state["updated"] == [] and state["adopted"] == []
    assert not res.ok and "the binary was built from" in res.summary, res.summary


@pytest.mark.parametrize("fault", [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()], ids=["disk full", "Ctrl-C"])
def test_an_install_that_breaks_off_while_it_takes_its_locks_gives_them_back(tmp_path, monkeypatch, stub_pipeline,
                                                                             fault):
    """The last lock fails for another reason than "busy": the config lock taken before it is free at once, not when Python
    clears up the failed call (`broke` keeps that call's frames)."""
    svc = _svc(tmp_path, monkeypatch)
    stub_pipeline(svc)
    taken = []

    def _breaks(self, *a, **k):
        taken.append(self._holds_config_exclusive())
        raise fault
    monkeypatch.setattr(ControllerService, "_source_operation_guard", _breaks)
    with pytest.raises(type(fault)) as broke:
        svc.binary_install("daemon", apply=True)
    assert taken == [True] and broke.value is fault
    assert not svc._holds_config_exclusive()
    with config_lock(svc.paths, timeout=0):
        pass


def test_a_running_stack_keeps_its_clone(tmp_path, monkeypatch, stub_pipeline):
    """The checkout holds the scripts the running stack runs: refused under the locks, nothing moved."""
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    stub_pipeline(svc, download=lambda e, d: pytest.fail("must refuse BEFORE downloading anything"))
    monkeypatch.setattr(ControllerService, "_binary_running_components", lambda self, sid: ["meshcom-qemu"])
    res = svc.binary_install("meshcom", apply=True)
    assert not res.ok and "component(s) running" in res.summary, res.summary
    assert state["updated"] == [] and state["adopted"] == []


@pytest.mark.parametrize("locked", [False, True])
def test_a_dirty_clone_at_an_older_pin_is_still_refused_not_moved(tmp_path, monkeypatch, stub_pipeline,
                                                                  locked):
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=True)
    stub_pipeline(svc, download=lambda e, d: pytest.fail("must refuse BEFORE downloading anything"))
    res = svc.binary_install("meshcom", apply=True, locked=locked)
    assert state["updated"] == [] and state["adopted"] == []   # never moved
    assert not res.ok and "the binary was built from" in res.summary   # the old refusal, at the binary's commit


def test_inside_an_auto_install_run_a_clean_clone_at_an_older_pin_is_moved_to_the_pin(
        tmp_path, monkeypatch, stub_pipeline):
    """The zero2w-ref field case (0.12.9): an auto-install run (`locked=True`, its own locks held)
    refused MeshCom's binary because src/meshcom-qemu-raspi sat at the previous install's pin, and
    the row sent the operator to a source build. Under the held locks the clean checkout of ours
    is now moved to the manifest pin by the same adoption a missing checkout gets."""
    svc, comp, state = _stale_clone_fixture(tmp_path, monkeypatch, dirty=False)
    stub_pipeline(svc)                                         # the swap stops at DOWNLOAD-REACHED
    res = svc.binary_install("meshcom", apply=True, locked=True)
    assert state["adopted"] == [("meshcom-qemu", "pinned", True, True, comp.source.pin_commit),
                                ("meshcom-qemu", "pinned", True, True, "0" * 40)], res   # moved, then back
    assert state["commit"] == "0" * 40
    assert state["updated"] == []                              # no generic update inside the run
    assert "DOWNLOAD-REACHED" in res.summary and res.data["rolled_back"], res.summary   # past the clone gate


def _older_known_working(svc, commit="7" * 40):
    """A meshcom known-working store an older LHPC left (0.13.x format, written raw): same
    components, paths and remotes as today, every commit an older one. U7: nothing reads it."""
    st = svc.stack("meshcom")
    entries = {c.id: {"commit": commit, "selector": "pinned",
                      "remote": svc._effective_remote(c), "source_rel": c.source.path}
               for c in st.components if c.source is not None}
    store = svc._paths.under("profiles", "known-working", "meshcom.json")
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps({"version": 1, "compositions": [
        {"hash": "f" * 64, "entries": entries, "validated": {"confirmed_at": 1.0}}]}))
    return commit


def _record_adoption_target(monkeypatch, svc, seen, recs=None):
    """The REAL adoption runs up to candidate staging, which records the commit it was told to
    reach (`expected_pin`, after all selector resolution) and stops there. `recs`, when given,
    receives `(dest, staging, clone_rec, the record's payload at staging time)`. The signature
    mirrors the real `_stage_candidate` (no `**kw`), so a change to it still fails here."""
    inst_cls = type(svc._installer())

    def _stage(self, txn, comp, source, dest, staging, spec, local, action, expected_pin="",
               clone_rec=None):
        seen.append((comp.id, expected_pin))
        if recs is not None:
            leaf = self._staged_clone_path(dest, staging)
            recs.append((dest, staging, clone_rec, leaf.read_text() if leaf.exists() else None))
        action.status, action.detail = "failed", "stopped by the test at staging"
        return None, None
    monkeypatch.setattr(inst_cls, "_stage_candidate", _stage)


def test_a_stale_clone_moves_to_the_manifest_pin_not_an_older_known_working(tmp_path, monkeypatch, stub_pipeline):
    """The artifact is checked against the MANIFEST pins, so its clone_required checkout must
    go to `pin_commit` (auditor, b906f3c: an older known-working record was re-adopted and the
    exact-pin check then refused; U7: such a store is no longer read)."""
    from lhpc.core.install import DirtyReport
    svc = _svc(tmp_path, monkeypatch)
    comp = next(c for c in svc.stack("meshcom").components if c.id == "meshcom-qemu")
    old = _older_known_working(svc)
    svc._paths.resolve_source(comp.source.path).mkdir(parents=True)

    class _Rec:
        resolved_commit, selector = old, "pinned"
    monkeypatch.setattr(source_registry, "verify_identity", lambda *a, **k: (_Rec(), ""))
    monkeypatch.setattr(type(svc._installer()), "dirty_report", lambda self, d, p: DirtyReport())
    seen = []
    _record_adoption_target(monkeypatch, svc, seen)
    stub_pipeline(svc)                           # the artifact is staged first; the adoption stop comes next
    r = svc.binary_install("meshcom", apply=True)
    assert not r.ok and r.data["binary_failed"]  # stopped at the checkout's staging by the test
    assert seen == [("meshcom-qemu", comp.source.pin_commit)], seen   # a failed adoption is not moved back


def test_a_missing_clone_is_adopted_at_the_manifest_pin_not_an_older_known_working(tmp_path, monkeypatch, stub_pipeline):
    svc = _svc(tmp_path, monkeypatch)
    comp = next(c for c in svc.stack("meshcom").components if c.id == "meshcom-qemu")
    _older_known_working(svc)
    assert not svc._paths.resolve_source(comp.source.path).exists()
    seen, recs = [], []
    _record_adoption_target(monkeypatch, svc, seen, recs)
    stub_pipeline(svc)                           # the artifact is staged first; the adoption stop comes next
    r = svc.binary_install("meshcom", apply=True)
    assert not r.ok and r.data["binary_failed"]  # stopped at the checkout's staging by the test
    assert seen == [("meshcom-qemu", comp.source.pin_commit)], seen
    # The staging gets the pre-clone record the real path holds for it (CR3-3b): the
    # `<journal stem><candidate>.staging` leaf, written before the candidate exists.
    [(dest, staging, rec, payload)] = recs
    inst = svc._installer()
    assert rec is not None and rec.name == inst._staged_clone_path(dest, staging).name
    assert json.loads(payload) == {"state": "staging", "source_rel": inst._source_rel(dest),
                                   "candidate_rel": inst._source_rel(staging), "ident": None}
    assert not inst._staged_clone_path(dest, staging).exists()      # removed when staging ends


def test_an_ordinary_pinned_update_takes_the_manifest_pin_over_an_old_store(tmp_path, monkeypatch):
    """`lhpc update meshcom-qemu --source pinned` plans no commit: the adoption checks out the
    manifest pin itself (U7), never the old store's."""
    svc = _svc(tmp_path, monkeypatch)
    _older_known_working(svc)
    seen = []
    _record_adoption_target(monkeypatch, svc, seen)
    assert not svc.update("meshcom-qemu", apply=True, source="pinned").ok  # stopped at staging
    assert seen and all(c == "" for _cid, c in seen), seen


def test_cli_venv_provisioning_times_every_step(tmp_path, monkeypatch, capsys):
    """`[venv] <n> s` on stderr per provisioning step of the managed meshtastic CLI venv, each
    run under CLI_VENV_TIMEOUT_S: the slow-target budget's L5 quantity and limit."""
    import re

    from lhpc.core import service_binary_ops as sbo
    from lhpc.core.probes.backends import CommandResult, FakeSystem, System
    from lhpc.core.services import ControllerService

    calls = []
    cli = tmp_path / "build" / "tools" / "meshtastic-cli" / ".venv" / "bin" / "meshtastic"

    class _Runner:
        def run_streaming(self, argv, timeout, log_fh, cwd=None, env=None, **_kw):
            calls.append(timeout)
            cli.parent.mkdir(parents=True, exist_ok=True)
            cli.write_text("")
            return CommandResult(0, "", "")
    fake = FakeSystem()
    svc = ControllerService(system=System(runner=_Runner(), procfs=fake, fs=fake, unix=fake),
                            paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(bi, "displace_dir", lambda *a: True)
    monkeypatch.setattr(bi, "run_probe", lambda *a, **k: "")
    assert svc._binary_provision("meshtastic", None, [], "txnT") == ["build/tools/meshtastic-cli"]
    assert calls and set(calls) == {sbo.CLI_VENV_TIMEOUT_S}
    err = capsys.readouterr().err
    assert len(re.findall(r"^\[venv\] \d+\.\d s$", err, re.M)) == len(calls), err


@pytest.mark.wallclock("a real step sleeps until the interrupted wait ends it")
def test_ctrl_c_ends_the_cli_venv_step_before_its_folder_is_deleted(tmp_path, monkeypatch):
    """Ctrl-C while the managed meshtastic CLI venv is built (the step has its own session, the terminal's signal
    reaches LHPC only): the wait for the step is the streamed one, which ends the step, so nothing writes on into
    the folder that is deleted and put back. The interrupt comes in the runner's wait, as in its own test."""
    import select
    import signal
    from types import SimpleNamespace

    from lhpc.core import commands
    from lhpc.core import service_binary_ops as sbo
    from lhpc.core.probes.backends import FakeSystem, RealCommandRunner, System
    from lhpc.core.services import ControllerService

    steps = []

    def ctrl_c():
        raise KeyboardInterrupt

    def interrupted_wait(progress, stall_s, timeout, sample_s, token, out_size):
        steps.append(token.pid)
        return SimpleNamespace(remaining=ctrl_c)
    monkeypatch.setattr(RealCommandRunner, "_watch", staticmethod(interrupted_wait))
    monkeypatch.setattr(commands, "build_step_argv", lambda *a, **k: ["sleep", "30"])
    monkeypatch.setattr(sbo, "CLI_VENV_TIMEOUT_S", 2.0)       # a wait the interrupt does not reach ends here
    fake = FakeSystem()
    svc = ControllerService(system=System(runner=RealCommandRunner(), procfs=fake, fs=fake, unix=fake),
                            paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(bi, "displace_dir", lambda *a: True)
    try:
        with pytest.raises(KeyboardInterrupt):
            svc._binary_provision("meshtastic", None, [], "txnT")
        assert steps and steps[0] > 0
        try:
            fd = os.pidfd_open(steps[0])
        except ProcessLookupError:
            return                                            # ended and reaped
        try:
            select.select([fd], [], [], 5.0)                  # returns at the exit itself (a zombie counts)
        finally:
            os.close(fd)
        with open(f"/proc/{steps[0]}/stat") as fh:
            st = fh.read()
        assert st[st.rindex(")") + 2] in ("Z", "X", "x"), "the step still runs after Ctrl-C"
    finally:
        for pid in steps:
            if pid > 0:
                try:
                    os.kill(pid, signal.SIGKILL)              # a step left alone must not outlive the test
                except ProcessLookupError:
                    pass


@pytest.mark.parametrize("journal", ["committed, not yet dropped", "another stack's, interrupted"])
def test_an_open_binary_transaction_is_recovered_before_already_installed_is_said(
        tmp_path, monkeypatch, binary_receipt, stub_pipeline, journal):
    """The same artifact is installed and intact, but a binary transaction is still open — this
    stack's own, committed with its bookkeeping not yet dropped, or another stack's, interrupted
    (there is one journal for every stack). "Already installed" is said only after the recovery
    every binary apply runs first under its locks: the journal is gone, nothing is downloaded."""
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc, sha="a" * 64)
    stack = "daemon" if journal.startswith("committed") else "meshcom"
    bi.open_txn(svc._paths, stack, "0123456789abcdef", old_receipt=None)
    if journal.startswith("committed"):
        j, _ = bi.read_journal(svc._paths)
        assert bi.write_journal(svc._paths, {**j, "state": "committed"})
    stub_pipeline(svc)
    res = svc.update("daemon", apply=True, source="binary")
    assert res.ok and "nothing to download" in res.summary, res.summary
    assert bi.read_journal(svc._paths)[1] == "absent"


def test_a_plan_says_nothing_to_download_only_with_no_open_transaction(
        tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc, sha="a" * 64)
    stub_pipeline(svc)
    assert "nothing to download" in svc.update("daemon", apply=False, source="binary").summary
    bi.open_txn(svc._paths, "meshcom", "0123456789abcdef", old_receipt=None)
    res = svc.update("daemon", apply=False, source="binary")
    assert "nothing to download" not in res.summary, res.summary
    assert bi.read_journal(svc._paths)[1] == "valid"               # a plan changes nothing


@pytest.mark.parametrize(("installed", "downloads"), [
    ("the same artifact", False), ("another artifact", True), ("a changed file", True)])
def test_update_to_the_installed_artifact_downloads_nothing(
        tmp_path, monkeypatch, binary_receipt, stub_pipeline, installed, downloads):
    """Updating to the artifact that is already installed, intact, is a no-op: the receipt's
    digest is compared before anything is fetched. Another artifact, or a file changed since
    the install, still downloads (the reinstall is the repair)."""
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc, sha="a" * 64 if installed != "another artifact" else "b" * 64)
    if installed == "a changed file":
        (tmp_path / rec.files[0]).write_bytes(b"EDIT")
    stub_pipeline(svc)
    res = svc.update("daemon", apply=True, source="binary")
    reached = "DOWNLOAD-REACHED" in res.summary
    assert reached is downloads
    if not downloads:
        assert res.ok and res.data["changes"] == 0
        assert bi.read_journal(svc._paths)[1] == "absent"


@pytest.mark.parametrize("missing", ["no asset for the stack", "another target"])
def test_update_without_a_published_binary_names_the_source_channel(
        tmp_path, monkeypatch, binary_receipt, stub_pipeline, missing):
    """The release has no artifact for this stack, or only one for another target: the update
    changes nothing and names the source-channel install (another target: the typed
    `none_compatible` refusal, self-update first)."""
    import dataclasses
    svc = _svc(tmp_path, monkeypatch)
    rec = binary_receipt(svc)
    entry = stub_pipeline(svc)
    if missing == "no asset for the stack":
        monkeypatch.setattr(bi, "index_entries", lambda idx, sid: (_ for _ in ()).throw(
            bi.BinaryInstallError(f"no binary is published for '{sid}'")))
    else:
        monkeypatch.setattr(bi, "index_entries",
                            lambda idx, sid: [dataclasses.replace(entry(sid), target="armv6-other")])
    res = svc.update("daemon", apply=True, source="binary")
    assert not res.ok
    assert res.next_commands == (["lhpc install daemon --source pinned --yes"] if missing == "no asset for the stack"
                                 else ["lhpc self-update --apply", "lhpc install daemon --source pinned --yes"])
    assert brx.receipt_state(svc._paths, "daemon")[0] == "valid"        # nothing changed
    assert (tmp_path / rec.proof_paths[0]).read_bytes() == b"ELF"
    assert bi.read_journal(svc._paths)[1] == "absent"


# --- binary_extras.components: the sources a binary install adopts for the backends (meshtastic's bridge) ---------------------


def _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline, present_at="", fail="", is_built=False,
                    build_fail=""):
    """meshtastic installed from the published binary and intact (the Zero, Z-A2: `lhpc install meshtastic` = the
    "already installed" result); the bridge's checkout absent, or present, proven ours, at `present_at`. The
    adoption is the one seam stubbed (a real clone needs a remote): it records `(id, selector, force, locked,
    expected)` and, unless `fail`, lays the checkout + its record down at the expected commit. The web client's
    follow-up (its own tests) passes the result through. The bridge's build is the other seam (a real one is a pip
    venv): `is_built` answers for the bridge, and `build` (the real signature) records its target, failing with
    `build_fail`. Returns (svc, the bridge, adoptions, builds)."""
    from lhpc.core import source_registry, web_client
    from lhpc.core.install import DirtyReport
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc, "meshtastic", sha="a" * 64)
    stub_pipeline(svc)
    monkeypatch.setattr(web_client, "after_daemon", lambda s, res: res)
    comp = next(c for c in svc.stack("meshtastic").components if c.id == "meshtastic-bridge")
    seen = []

    def _record(commit):
        svc._paths.resolve_source(comp.source.path).mkdir(parents=True, exist_ok=True)
        source_registry.write_record(svc._paths, source_registry.RegistryRecord(
            source_rel=comp.source.path, remote=comp.source.remote, selector="pinned", resolved_commit=commit,
            adopted_at=2.0, txn_id="txn-" + commit[:4], components=(comp.id,)))

    def _adopt(self, inst, c, source, resolved, force, locked, accept_head=""):
        reached = (resolved or ("",))[0] or c.source.pin_commit       # the real adoption's "pinned" target
        seen.append((c.id, source, force, locked, reached))
        if fail:
            return type("_Failed", (), {"status": "failed", "detail": fail, "provenance": ""})()
        _record(reached)
        return type("_Done", (), {"status": "done", "detail": "cloned", "provenance": ""})()
    monkeypatch.setattr(ControllerService, "_adopt_dev_fallback", _adopt)
    built = []
    real_is_built = ControllerService.is_built
    monkeypatch.setattr(ControllerService, "is_built",
                        lambda self, c: is_built if c.id == comp.id else real_is_built(self, c))

    def _build(self, target, apply=False, auto_install_ctx=None, on_component_log=None, log_base_override="",
               redactor=None, should_cancel=None, on_admit=None):
        built.append((target, apply))
        return ActionResult(not build_fail, build_fail or f"Build succeeded for '{target}'.",
                            details=[f"  [log] {target} -> tail -f build-{target}.log"])
    monkeypatch.setattr(ControllerService, "build", _build)
    if present_at:
        _record(present_at)

        class _Rec:
            resolved_commit = present_at
        monkeypatch.setattr(source_registry, "verify_identity", lambda *a, **k: (_Rec(), ""))
        monkeypatch.setattr(type(svc._installer()), "dirty_report", lambda self, d, path: DirtyReport())
    return svc, comp, seen, built


def test_a_binary_install_adopts_the_bridge_at_its_pin(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """Z-A2: on a binary meshtastic the bridge's blocker said "run: lhpc install meshtastic" and that install said
    "Nothing to do" — a loop. The install now adopts the bridge (backend_depends daemon, not covered by the artifact)
    at its manifest pin; the dry run says so first; the blocker then names the bridge's own build."""
    svc, comp, seen, _built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline)
    pin = comp.source.pin_commit
    plan = svc.install("meshtastic", source="binary", apply=False)
    assert plan.ok and f"  adopt meshtastic-bridge (pinned {pin[:9]})" in plan.details, plan.details
    assert seen == []                                                       # a plan adopts nothing
    res = svc.install("meshtastic", source="binary", apply=True)
    assert res.ok and "already" in res.summary, (res.summary, res.details)  # the artifact: as before
    assert seen == [("meshtastic-bridge", "pinned", False, False, pin)]
    assert res.data["changes"] >= 1
    assert svc.build_remedy("meshtastic", "meshtastic-bridge") == "lhpc build meshtastic-bridge"


@pytest.mark.parametrize("at", ["an older pin", "the pin"])
def test_a_binary_update_moves_the_bridge_to_a_new_pin(tmp_path, monkeypatch, binary_receipt, stub_pipeline, at):
    """A later LHPC moves the bridge's pin: `lhpc update meshtastic` on the binary channel (= binary_install) moves
    the adopted checkout to it, by the same forced adoption a source update uses; at the pin it is kept."""
    pin = next(c for c in _svc(tmp_path, monkeypatch).stack("meshtastic").components
               if c.id == "meshtastic-bridge").source.pin_commit
    svc, comp, seen, _built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline,
                                      present_at="1" * 40 if at == "an older pin" else pin)
    res = svc.update("meshtastic", apply=True, source="binary")
    assert res.ok, (res.summary, res.details)
    assert seen == ([("meshtastic-bridge", "pinned", True, False, pin)] if at == "an older pin" else []), res.details


def test_a_failed_bridge_adoption_names_the_install_again(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """The clone fails: the result is not ok, the artifact stays installed, and the way out is the same install —
    never a source install of meshtasticd (hours on a Zero). The auto-install row shows only that command."""
    svc, _comp, seen, built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline,
                                              fail="clone failed")
    res = svc.install("meshtastic", source="binary", apply=True)
    assert not res.ok and res.data["binary_extras_failed"] is True
    assert res.next_commands == ["lhpc install meshtastic --source binary --yes"]
    assert "  meshtastic-bridge: clone failed" in res.details
    assert svc.on_binary_channel("meshtastic")                               # the binary stays installed
    assert built == []                                                       # a failed adoption builds nothing


_BRIDGE = "meshtastic-bridge"
_BRIDGE_BUILT_LINE = f"  build {_BRIDGE}: Build succeeded for '{_BRIDGE}'."


@pytest.mark.parametrize("verb,at,is_built", [("install", "absent", False), ("update", "an older pin", True)])
def test_a_binary_install_or_update_builds_the_bridge(tmp_path, monkeypatch, binary_receipt, stub_pipeline,
                                                      verb, at, is_built):
    """The pc_verify start failure "meshtastic-bridge: not built": the binary install adopted the bridge and nobody
    built it. Install and update now build what they adopt or move, as `lhpc build meshtastic-bridge --yes` does —
    also over an old build marker, which says nothing about the moved checkout."""
    svc, comp, seen, built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline,
                                             present_at="1" * 40 if at == "an older pin" else "", is_built=is_built)
    run = svc.install if verb == "install" else svc.update
    plan = run("meshtastic", source="binary", apply=False)
    assert plan.ok and f"  build {_BRIDGE}" in plan.details, plan.details
    assert built == []                                                       # a plan builds nothing
    res = run("meshtastic", source="binary", apply=True)
    assert res.ok and _BRIDGE_BUILT_LINE in res.details, (res.summary, res.details)
    assert [s[0] for s in seen] == [_BRIDGE] and built == [(_BRIDGE, True)]


@pytest.mark.parametrize("is_built", [True, False], ids=["built", "not built"])
def test_a_bridge_at_its_pin_builds_only_when_not_built(tmp_path, monkeypatch, binary_receipt, stub_pipeline,
                                                        is_built):
    """The 0.15.1 -> 0.15.2 upgrade keeps the bridge's pin: nothing is adopted, and the install builds the bridge
    only when it is not built (a built one, maybe running, is left alone). The pair differs in `is_built` only."""
    pin = next(c for c in _svc(tmp_path, monkeypatch).stack("meshtastic").components
               if c.id == _BRIDGE).source.pin_commit
    svc, _comp, seen, built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline, present_at=pin,
                                              is_built=is_built)
    plan = svc.install("meshtastic", source="binary", apply=False)
    assert plan.ok and (f"  build {_BRIDGE}" in plan.details) is (not is_built), plan.details
    res = svc.install("meshtastic", source="binary", apply=True)
    assert res.ok, (res.summary, res.details)
    assert seen == []                                                        # at its pin: no adoption
    assert built == ([] if is_built else [(_BRIDGE, True)])
    assert (_BRIDGE_BUILT_LINE in res.details) is (not is_built), res.details


@pytest.mark.parametrize("is_built", [True, False], ids=["built", "not built"])
def test_the_cli_update_builds_an_unbuilt_bridge_at_its_pin(tmp_path, monkeypatch, capsys, binary_receipt,
                                                            stub_pipeline, is_built):
    """`lhpc update meshtastic --yes` applies only a plan that counts a change (the CLI's `_apply_flow`). At the pin
    with the binary current, the bridge's build is the one change: it must be counted, or the CLI says "Nothing to
    do." and the bridge stays unbuilt (the 0.15.1 -> 0.15.2 upgrade). A built bridge is still nothing to do."""
    from lhpc.adapters.cli.main import _apply_flow
    pin = next(c for c in _svc(tmp_path, monkeypatch).stack("meshtastic").components
               if c.id == _BRIDGE).source.pin_commit
    svc, _comp, seen, built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline, present_at=pin,
                                              is_built=is_built)
    lane = svc.stack_lane("meshtastic")                                      # what the CLI's bare update takes
    assert lane == svc.BINARY_CHANNEL
    applies = []

    def _run(a):
        applies.append(a)
        return svc.update("meshtastic", apply=a, source=lane)
    rc = _apply_flow(_run, yes=True)
    out = capsys.readouterr().out
    assert rc == 0 and seen == []
    assert applies == ([False] if is_built else [False, True]), out          # the gate: plan only, or plan + apply
    assert built == ([] if is_built else [(_BRIDGE, True)]), out


def test_a_failed_bridge_build_names_its_own_build(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """The bridge's build fails: not ok, the binary and the checkout stay, and the retry is the bridge's own build
    (as auto-install's row says), never a source install of meshtasticd."""
    svc, _comp, seen, built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline,
                                              build_fail="pip failed")
    res = svc.install("meshtastic", source="binary", apply=True)
    assert not res.ok and res.summary.endswith(f"— but {_BRIDGE} did not build"), res.summary
    assert res.next_commands == [f"lhpc build {_BRIDGE} --yes"]
    assert f"  build {_BRIDGE}: pip failed" in res.details
    assert built == [(_BRIDGE, True)] and [s[0] for s in seen] == [_BRIDGE]
    assert svc.on_binary_channel("meshtastic")                               # the binary stays installed


def test_under_the_auto_install_locks_the_bridge_is_adopted_in_place(tmp_path, monkeypatch, binary_receipt,
                                                                     stub_pipeline):
    """Auto-install calls binary_install(locked=True) with its boundary held; its plan locks every sourced path of
    the stack (StackWork.of), the bridge's included. The adoption runs under those locks (locked=True), not
    blocked on them."""
    svc, _comp, seen, built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline)
    srcs = sorted({c.source.path for c in svc.stack("meshtastic").components if c.source})
    with (svc._admission_guard("auto-install"), svc._config_stable(exclusive=True),
          svc._source_operation_guard(srcs, op="auto-install")):
        res = svc.binary_install("meshtastic", apply=True, locked=True)
    assert res.ok, (res.summary, res.details)
    assert [(s[0], s[3]) for s in seen] == [("meshtastic-bridge", True)]
    assert built == []                              # auto-install builds it as its own row (test_auto_install)


def test_a_binary_install_without_extras_is_unchanged(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """The daemon's binary stack names no backend extra: the install's result is exactly the binary install's own
    (summary, details, data, next commands — nothing added), and no adoption."""
    import copy
    svc = _svc(tmp_path, monkeypatch)
    binary_receipt(svc, sha="a" * 64)
    stub_pipeline(svc)
    seen, inner = [], []
    monkeypatch.setattr(ControllerService, "_adopt_dev_fallback", lambda self, *a, **k: seen.append(a))
    real = ControllerService._binary_install

    def _spy(self, *a, **k):
        res = real(self, *a, **k)
        inner.append(copy.deepcopy((res.ok, res.summary, res.details, res.data, res.next_commands)))
        return res
    monkeypatch.setattr(ControllerService, "_binary_install", _spy)
    res = svc.install("daemon", source="binary", apply=True)
    assert res.ok and "already" in res.summary and res.data["changes"] == 0, (res.summary, res.details)
    assert inner == [(res.ok, res.summary, res.details, res.data, res.next_commands)]
    assert seen == []


def test_an_unpinned_backend_source_is_not_adopted(tmp_path, monkeypatch, binary_receipt, stub_pipeline):
    """An extra without a manifest pin has no commit to adopt at: the install leaves it out, rather than re-adopting
    it with force on every install (its wanted commit would be empty)."""
    import dataclasses
    svc, comp, seen, _built = _bridge_fixture(tmp_path, monkeypatch, binary_receipt, stub_pipeline)
    pinned = svc.install("meshtastic", source="binary", apply=False)     # the anchor: pinned, the plan adopts it
    assert f"  adopt meshtastic-bridge (pinned {comp.source.pin_commit[:9]})" in pinned.details, pinned.details
    st, real = svc.stack("meshtastic"), ControllerService.stack
    bare = dataclasses.replace(st, components=type(st.components)(
        dataclasses.replace(c, source=dataclasses.replace(c.source, pin_commit="")) if c.id == "meshtastic-bridge"
        else c for c in st.components))
    monkeypatch.setattr(ControllerService, "stack", lambda self, sid: bare if sid == "meshtastic" else real(self, sid))
    plan = svc.install("meshtastic", source="binary", apply=False)
    assert plan.ok and not any("meshtastic-bridge" in ln for ln in plan.details), plan.details
    # the same response's present siblings (E5): the binary's own result, unchanged but for the bridge's line + change
    assert (plan.summary, plan.details, plan.data, plan.next_commands) == (
        pinned.summary, [ln for ln in pinned.details if "meshtastic-bridge" not in ln],
        {**pinned.data, "changes": pinned.data["changes"] - 2}, pinned.next_commands), plan   # its adopt + build
    assert seen == []


def test_binary_extras_leave_out_what_the_artifact_covers(tmp_path, monkeypatch):
    """A backend_depends entry the artifact covers is the artifact's, never adopted: the covered filter decides."""
    import dataclasses

    from lhpc.core import binary_extras
    svc = _svc(tmp_path, monkeypatch)
    assert [c.id for c in binary_extras.components(svc, "meshtastic")] == ["meshtastic-bridge"]
    spec = svc.binary_spec("meshtastic")
    monkeypatch.setattr(ControllerService, "binary_spec", lambda self, sid: dataclasses.replace(
        spec, covers=(*spec.covers, "meshtastic-bridge")) if sid == "meshtastic" else None)
    assert binary_extras.components(svc, "meshtastic") == ()
