"""A5: the console's backup download (`POST /backup/download`, Apps › LHPC row › Backup): the same whole-box
file as `lhpc backup`, sent after the locks are released; every refusal is a normal page, never a file."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
from htmlq import parse

from lhpc.core import config
from lhpc.core import secrets_backup as sb
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

URL = "/backup/download"


def _box(root: Path) -> None:
    """A bootstrapped box: its PKI, one secret, secrets.toml and graywolf's state."""
    (root / "config/secrets").mkdir(parents=True)
    (root / "state/graywolf").mkdir(parents=True)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))
    assert svc.webserver_init(dns_sans=["box.invalid"], ip_sans=[]).ok
    (root / "config/secrets/xr_pw").write_bytes(b"SECRET-PROBE")
    os.chmod(root / "config/secrets/xr_pw", 0o600)
    (root / "config/secrets.toml").write_text("[x]\n")
    (root / "state/graywolf/graywolf.db").write_bytes(b"db" * 100)


def _names(root: Path) -> set:
    """Every name under the runtime root but the controller's lock files (made once, by any operation)."""
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.parent != root / "state/locks"}


def _archive(body: bytes) -> list:
    """The member names of a valid backup: a tar whose last member is its manifest, naming the others."""
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:") as t:
        members = t.getmembers()
        manifest = json.load(t.extractfile(members[-1]))
    assert members[-1].name == sb.MANIFEST and manifest["format"] == sb.FORMAT
    names = [m.name for m in members[:-1]]
    assert names == [m["name"] for m in manifest["members"]]
    return names


def _refused_on_the_page(client, r, literal: str) -> None:
    """A refusal is a redirect to the block, before any file; the page then shows the literal in it."""
    assert r.status_code == 302 and r.headers["Location"].endswith("#controller-backup-secrets"), r.status_code
    assert "Content-Disposition" not in r.headers
    block = parse(client.get("/stacks").get_data(as_text=True))
    assert literal in block.within(block.by_id("controller-backup-secrets")).text


@pytest.fixture
def box(tmp_path, web, csrf, monkeypatch):
    """(client, token, root) for a bootstrapped box at the client's runtime root."""
    monkeypatch.setattr("socket.gethostname", lambda: "box1")
    _box(tmp_path)
    c = web()
    return c, csrf(c), tmp_path


def test_the_download_needs_the_pages_csrf_token(box, monkeypatch):
    c, _token, root = box
    monkeypatch.setattr(ControllerService, "secrets_backup", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no backup without the page's token")))
    before = _names(root)
    assert c.post(URL, data={"_csrf": "forged"}).status_code == 400
    assert c.post(URL, data={}).status_code == 400
    assert _names(root) == before


def test_a_plain_download_is_the_whole_box_file_sent_after_the_locks_and_leaves_nothing_named(box):
    c, token, root = box
    before = _names(root)
    r = c.post(URL, data={"_csrf": token, "password": "", "password_again": "", "_slot": "slot-backup"})
    assert r.status_code == 200
    with config.config_lock(Paths(runtime_root=root), timeout=0):    # free before the browser reads a byte
        pass
    body = r.get_data()
    names = _archive(body)
    assert "config/tls/server-ca" in names and "config/secrets/xr_pw" in names and "state/graywolf/graywolf.db" in names
    assert r.headers["Content-Length"] == str(len(body))
    assert re.fullmatch(r'attachment; filename=lhpc-backup-box1-\d{8}T\d{6}Z\.tar', r.headers["Content-Disposition"])
    assert r.headers["Cache-Control"] == "no-store" and r.mimetype == "application/octet-stream"
    assert _names(root) == before


def test_two_different_passwords_are_refused_on_the_page(box, monkeypatch):
    c, token, root = box
    monkeypatch.setattr(ControllerService, "secrets_backup", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no backup when the passwords differ")))
    before = _names(root)
    r = c.post(URL, data={"_csrf": token, "password": "one", "password_again": "two", "_slot": "slot-backup"})
    _refused_on_the_page(c, r, "The two passwords differ. No backup file was written.")
    assert _names(root) == before


def test_a_running_stack_refuses_the_download_with_a_page(box, monkeypatch):
    c, token, root = box
    monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"graywolf": ["graywolf@r1"]}.get(sid, []))
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, s: s == "graywolf")
    before = _names(root)
    r = c.post(URL, data={"_csrf": token, "_slot": "slot-backup"})
    _refused_on_the_page(c, r, "A stack is running: graywolf. Stop it first; no backup file was written.")
    assert _names(root) == before


def test_a_member_changed_during_the_write_refuses_the_download_with_a_page(box, monkeypatch):
    c, token, root = box
    real = sb.recheck

    def change(r, members):
        (root / "config/secrets/xr_pw").write_bytes(b"SECRET-PROBX")        # same size, new bytes
        return real(r, members)
    monkeypatch.setattr(sb, "recheck", change)
    before = _names(root)
    r = c.post(URL, data={"_csrf": token, "_slot": "slot-backup"})
    _refused_on_the_page(c, r, "Backup refused: config/secrets/xr_pw changed during the backup")
    assert _names(root) == before


@pytest.mark.needs_gpg
def test_a_download_with_a_password_opens_with_gpg_d(box, tmp_path):
    c, token, root = box
    r = c.post(URL, data={"_csrf": token, "password": "correct horse", "password_again": "correct horse",
                          "_slot": "slot-backup"})
    assert r.status_code == 200
    assert re.fullmatch(r'attachment; filename=lhpc-backup-box1-\d{8}T\d{6}Z\.tar\.gpg',
                        r.headers["Content-Disposition"])
    body = r.get_data()
    assert body[:1] in (b"\x8c", b"\xc3") and b"SECRET-PROBE" not in body
    (tmp_path / "f.gpg").write_bytes(body)
    home = tmp_path / "gnupg-test"
    home.mkdir(mode=0o700)
    out = subprocess.run(["gpg", "--homedir", str(home), "--batch", "--quiet", "--pinentry-mode", "loopback",
                          "--passphrase-fd", "0", "-d", str(tmp_path / "f.gpg")],
                         input=b"correct horse\n", capture_output=True, check=False)
    subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False)
    assert out.returncode == 0, out.stderr
    assert "config/secrets/xr_pw" in _archive(out.stdout)
