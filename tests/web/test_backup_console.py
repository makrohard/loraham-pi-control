"""A5: the console's backup download (`POST /backup/download`, Apps › LHPC row › Backup): the same whole-box
file as `lhpc backup`, sent after the locks are released; every refusal is a normal page, never a file."""
from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import tarfile
import threading
from pathlib import Path

import pytest
from htmlq import parse

from lhpc.adapters.web.oneshot import OneShot
from lhpc.core import config
from lhpc.core import secrets_backup as sb
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

URL = "/backup/download"
MARK = "0123456789abcdef"                  # a click's marker (static/backup.js sends 16 hex)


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
    assert r.status_code == 302 and r.headers["Location"].endswith("#controller-backup"), r.status_code
    assert "Content-Disposition" not in r.headers
    assert not [h for h in r.headers.getlist("Set-Cookie") if "lhpc_backup" in h]    # no "successful"
    block = parse(client.get("/stacks").get_data(as_text=True))
    assert literal in block.within(block.by_id("controller-backup")).text


@pytest.fixture
def box(short_tmp_path, web, csrf, monkeypatch):
    """(client, token, root) for a bootstrapped box at the client's runtime root; a short root, as
    gpg's home (and agent socket) is under it (C9)."""
    monkeypatch.setattr("socket.gethostname", lambda: "box1")
    _box(short_tmp_path)
    c = web(paths=Paths(runtime_root=short_tmp_path))
    return c, csrf(c), short_tmp_path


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
    assert not [h for h in r.headers.getlist("Set-Cookie") if "lhpc_backup" in h]    # no click marker: no cookie
    assert _names(root) == before


@pytest.mark.parametrize("verify, secure", [(None, False), ("NONE", True), ("", False)],
                         ids=["foreground", "nginx-https", "nginx-http"])
def test_a_finished_download_sets_the_done_cookie_of_its_click(box, csrf, verify, secure):
    """The page's "Backup successful" banner (static/backup.js) waits for this cookie: it comes with the written
    file, named after the click's marker (another tab's backup sets another name), readable by the page (no
    HttpOnly), Secure while nginx serves the console over https."""
    c, _token, _root = box
    if verify is not None:                                                   # nginx's $ssl_client_verify, "" over http
        c.application.config["LHPC_BEHIND_NGINX"] = True
        c.environ_base["HTTP_X_LHPC_CLIENT_VERIFY"] = verify
    token = csrf(c)                                                          # http and https have each their session
    r = c.post(URL, data={"_csrf": token, "password": "", "password_again": "", "progress": MARK,
                          "_slot": "slot-backup"})
    assert r.status_code == 200
    (done,) = [h for h in r.headers.getlist("Set-Cookie") if "lhpc_backup" in h]
    parts = [p.strip() for p in done.split(";")]
    assert parts[0] == "lhpc_backup_" + MARK + "=done", done
    assert {"Max-Age=60", "Path=/", "SameSite=Strict"} <= set(parts), done
    assert "HttpOnly" not in parts and ("Secure" in parts) == secure, done


def test_two_different_passwords_are_refused_on_the_page(box, monkeypatch):
    c, token, root = box
    monkeypatch.setattr(ControllerService, "secrets_backup", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("no backup when the passwords differ")))
    before = _names(root)
    r = c.post(URL, data={"_csrf": token, "password": "one", "password_again": "two", "progress": MARK, "_slot": "slot-backup"})
    _refused_on_the_page(c, r, "The two passwords differ. No backup file was written.")
    assert _names(root) == before


def test_a_running_stack_refuses_the_download_with_a_page(box, monkeypatch):
    c, token, root = box
    monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"graywolf": ["graywolf@r1"]}.get(sid, []))
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, s: s == "graywolf")
    before = _names(root)
    r = c.post(URL, data={"_csrf": token, "progress": MARK, "_slot": "slot-backup"})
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
    r = c.post(URL, data={"_csrf": token, "progress": MARK, "_slot": "slot-backup"})
    _refused_on_the_page(c, r, "Backup refused: config/secrets/xr_pw changed during the backup")
    assert _names(root) == before


@pytest.mark.needs_gpg
def test_a_download_with_a_password_opens_with_gpg_d(box):
    c, token, root = box
    r = c.post(URL, data={"_csrf": token, "password": "correct horse", "password_again": "correct horse",
                          "_slot": "slot-backup"})
    assert r.status_code == 200
    assert re.fullmatch(r'attachment; filename=lhpc-backup-box1-\d{8}T\d{6}Z\.tar\.gpg',
                        r.headers["Content-Disposition"])
    body = r.get_data()
    assert body[:1] in (b"\x8c", b"\xc3") and b"SECRET-PROBE" not in body
    (root / "f.gpg").write_bytes(body)
    home = root / "gnupg-test"
    home.mkdir(mode=0o700)
    out = subprocess.run(["gpg", "--homedir", str(home), "--batch", "--quiet", "--pinentry-mode", "loopback",
                          "--passphrase-fd", "0", "-d", str(root / "f.gpg")],
                         input=b"correct horse\n", capture_output=True, check=False)
    subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False)
    assert out.returncode == 0, out.stderr
    assert "config/secrets/xr_pw" in _archive(out.stdout)


def _tree(root: Path) -> dict:
    """Every file under config/ and state/ but the lock files, with its bytes."""
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and p.parent != root / "state/locks"}


def _upload(client, token, body: bytes, password: str = ""):
    """Step 1: the upload form of the Backup panel."""
    return client.post("/backup/upload", data={"_csrf": token, "password": password, "_slot": "slot-restore",
                                               "file": (io.BytesIO(body), "lhpc-backup.tar")},
                       content_type="multipart/form-data")


def _planned(client, token, body: bytes, password: str = ""):
    """Step 1 to the plan page: (its text, the restore token in its form)."""
    r = _upload(client, token, body, password)
    assert r.status_code == 200, r.status_code
    page = parse(r.get_data(as_text=True))
    return page.within(page.by_id("backup-restore")).text, page.find("input", name="token")[0]["value"]


@pytest.fixture
def staged(box):
    """(client, csrf, root, tree of the backup) with a plain backup of the box uploaded and its plan shown;
    the box's secret was changed and secrets.toml removed after the backup."""
    c, token, root = box
    body = c.post(URL, data={"_csrf": token, "_slot": "slot-backup"}).get_data()
    want = _tree(root)
    (root / "config/secrets/xr_pw").write_bytes(b"CHANGED")
    (root / "config/secrets.toml").unlink()
    from lhpc.core import selfupdate
    with selfupdate.controller_runtime_lock(Paths(runtime_root=root), exclusive=False):     # the running console
        plan, restore = _planned(c, token, body)
    return c, token, root, want, plan, restore


def test_an_upload_shows_the_plan_and_overwrite_restores_the_backup_under_the_running_console(staged):
    """T20: step 1 writes nothing but the staged file (0600) and shows the plan; `overwrite` restores
    the backup's tree (config/tls too) while the console holds its lock shared, and leaves no staged file."""
    from lhpc.core import selfupdate
    c, token, root, want, plan, restore = staged
    assert ("OVERWRITTEN (4): pki: config/tls secrets: config/secrets identities: state/graywolf "   # by category
            "settings: config/local.toml CREATED (1): secrets: config/secrets.toml") in plan, plan
    assert "made by LHPC" in plan
    assert "The console must be stopped first" not in plan
    staged_file = root / "state" / sb.UPLOAD
    assert stat.S_IMODE(staged_file.stat().st_mode) == 0o600
    assert (root / "config/secrets/xr_pw").read_bytes() == b"CHANGED"
    with selfupdate.controller_runtime_lock(Paths(runtime_root=root), exclusive=False):     # the running console
        r = c.post("/backup/restore", data={"_csrf": token, "token": restore, "word": "overwrite",
                                            "_slot": "slot-restore"})
    assert r.status_code == 200, r.status_code
    page = parse(r.get_data(as_text=True))
    shown = page.within(page.by_id("backup-restore")).text
    assert "Backup restored." in shown and "systemctl --user restart lhpc-web" in shown, shown
    assert ("the browser needs a client certificate of the restored box (your old one) where the console's access "
            "mode asks for one") in shown
    back = page.within(page.by_id("backup-restore")).find("a", class_="btnlink")
    assert [(a.text, a["href"]) for a in back] == [("Back", "/stacks#controller-backup")]
    assert not staged_file.exists()
    assert _tree(root) == want


@pytest.mark.parametrize("case", ["no word", "wrong word", "cancel", "staged file changed", "box changed",
                                  "stack running", "token used twice"])
def test_a_restore_step_two_that_is_refused_writes_nothing_and_removes_the_staged_file(staged, monkeypatch, case):
    """T20: a missing or wrong word, Cancel, a staged file or a box changed after the plan, a running
    stack and a used token change no target; the staged file is gone afterwards."""
    c, token, root, _want, _plan, restore = staged
    form = {"_csrf": token, "token": restore, "word": "overwrite", "_slot": "slot-restore"}
    said = {"no word": "Type the word overwrite to restore. Nothing was changed.",
            "wrong word": "Type the word overwrite to restore. Nothing was changed.",
            "cancel": "Restore cancelled; nothing was changed.",
            "staged file changed": "The uploaded file changed after the plan was shown: upload it again.",
            "box changed": "state changed; run restore again. No target was changed.",
            "stack running": "A stack is running: graywolf. Stop it first; no target was changed.",
            "token used twice": "This restore plan is gone"}[case]
    if case == "no word":
        del form["word"]
    elif case == "wrong word":
        form["word"] = "yes"
    elif case == "cancel":
        form["cancel"] = "1"
    elif case == "staged file changed":
        with open(root / "state" / sb.UPLOAD, "ab") as f:
            f.write(b"\0" * 512)
    elif case == "box changed":
        (root / "config/secrets.toml").write_text("[y]\n")                       # CREATED -> OVERWRITTEN
    elif case == "stack running":
        monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"graywolf": ["graywolf@r1"]}.get(sid, []))
        monkeypatch.setattr(ControllerService, "stack_running", lambda self, s: s == "graywolf")
    elif case == "token used twice":
        assert c.post("/backup/restore", data={**form, "cancel": "1"}).status_code == 302
    before = _tree(root)
    before.pop("state/" + sb.UPLOAD, None)                                   # staged by step 1 (not after a Cancel)
    r = c.post("/backup/restore", data=form)
    _refused_on_the_page(c, r, said)
    assert _tree(root) == before and not (root / "state" / sb.UPLOAD).exists()


@pytest.mark.parametrize("second", ["restore", "cancel", "upload"])
def test_a_running_restore_keeps_its_file_and_is_not_called_undone(staged, monkeypatch, second):
    """A second press on Restore, Cancel after it, or an upload in another tab."""
    c, token, root, want, _plan, restore = staged
    file = root / "state" / sb.UPLOAD
    body = file.read_bytes()
    form = {"_csrf": token, "token": restore, "word": "overwrite", "_slot": "slot-restore"}
    started, go_on, answer = threading.Event(), threading.Event(), []
    real = ControllerService.secrets_restore

    def held(self, *a, **k):
        started.set()
        assert go_on.wait(60)
        return real(self, *a, **k)
    monkeypatch.setattr(ControllerService, "secrets_restore", held)
    other = c.application.test_client()                                      # the first press, in its own request
    other.set_cookie("session", c.get_cookie("session").value)
    first = threading.Thread(target=lambda: answer.append(other.post("/backup/restore", data=form)))
    first.start()
    try:
        assert started.wait(60)
        r = (_upload(c, token, b"another file") if second == "upload" else
             c.post("/backup/restore", data={**form, "cancel": "1"} if second == "cancel" else form))
        assert file.read_bytes() == body
    finally:
        go_on.set()
        first.join(60)
    _refused_on_the_page(c, r, "Another upload or restore of a backup is still running")
    assert answer[0].status_code == 200 and _tree(root) == want
    _planned(c, token, body)                                                 # done: the next upload is taken,
    r = c.post("/backup/restore", data=form)                                 # and the used plan leaves it alone
    _refused_on_the_page(c, r, "that restore may be done")
    assert file.read_bytes() == body


def test_the_restore_button_is_busy_from_the_first_press(staged):
    c, token, _root, _want, _plan, _restore = staged
    page = parse(_upload(c, token, c.post(URL, data={"_csrf": token, "_slot": "slot-backup"}).get_data()).get_data(as_text=True))
    (form,) = page.find("form", action="/backup/restore")
    assert form.has_attr("data-busy-form")
    assert [b.has_attr("data-busy-label") for b in page.within(form).find("button")] == [True, False]     # not Cancel


def test_the_plan_page_names_the_stop_command_of_a_running_stack(box, monkeypatch):
    c, token, root = box
    body = c.post(URL, data={"_csrf": token, "_slot": "slot-backup"}).get_data()
    monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"graywolf": ["graywolf@r1"]}.get(sid, []))
    monkeypatch.setattr("lhpc.core.instances.stop_keys", lambda svc, sid: ["graywolf@r1"] if sid == "graywolf" else [])
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, s: s == "graywolf")
    plan, _restore = _planned(c, token, body)
    assert "A stack is running; stop every stack before Restore: lhpc stack stop graywolf@r1" in plan, plan


def test_the_upload_needs_the_pages_csrf_token_and_a_file(box):
    c, token, root = box
    before = _names(root)
    assert c.post("/backup/upload", data={"_csrf": "forged", "file": (io.BytesIO(b"x"), "f.tar")},
                  content_type="multipart/form-data").status_code == 400
    assert c.post("/backup/restore", data={"_csrf": "forged"}).status_code == 400
    r = c.post("/backup/upload", data={"_csrf": token, "_slot": "slot-restore"}, content_type="multipart/form-data")
    _refused_on_the_page(c, r, "Choose a backup file. Nothing was changed.")
    assert _names(root) == before


def test_a_file_that_is_no_backup_is_refused_at_the_upload_and_not_kept(box):
    c, token, root = box
    before = _names(root)
    _refused_on_the_page(c, _upload(c, token, b"not a tar" * 100), "Restore refused: ")
    assert _names(root) == before


@pytest.mark.needs_gpg
def test_an_upload_with_a_password_asks_for_it_and_shows_the_plan_with_it(box):
    c, token, root = box
    body = c.post(URL, data={"_csrf": token, "password": "correct horse", "password_again": "correct horse",
                             "_slot": "slot-backup"}).get_data()
    before = _names(root)
    _refused_on_the_page(c, _upload(c, token, body), "This file has a password: choose it again and type its "
                                                      "password. Nothing was changed.")
    assert _names(root) == before
    plan, _restore = _planned(c, token, body, "correct horse")
    assert "LEFT AS IT IS" in plan and "made by LHPC" in plan, plan


def test_a_new_upload_after_a_plan_left_open_replaces_the_staged_file(box):
    """An operator who leaves a plan page and uploads again gets a new plan, not a refusal of the staging."""
    c, token, root = box
    body = c.post(URL, data={"_csrf": token, "_slot": "slot-backup"}).get_data()
    plan, first = _planned(c, token, body)
    again, second = _planned(c, token, body)
    assert again == plan and second != first
    assert (root / "state" / sb.UPLOAD).read_bytes() == body


def test_a_press_on_an_old_plan_removes_the_staged_file_unless_it_is_a_newer_plans(staged, monkeypatch):
    """A staged upload (a plain backup: every secret in clear) goes with its plan, also when that got too old."""
    c, token, root, _want, _plan, first = staged
    body = (root / "state" / sb.UPLOAD).read_bytes()
    _again, second = _planned(c, token, body)
    prune = OneShot._prune
    for old, kept, later in ((first, True, 0), (second, False, 1801)):
        monkeypatch.setattr(OneShot, "_prune", lambda self, now, later=later: prune(self, now + later))
        r = c.post("/backup/restore", data={"_csrf": token, "token": old, "cancel": "1", "_slot": "slot-restore"})
        _refused_on_the_page(c, r, "This restore plan is gone")
        assert (root / "state" / sb.UPLOAD).exists() is kept


def test_a_console_start_removes_an_upload_left_staged(box, web):
    """A staged upload (a plain backup: every secret in clear) does not outlive the console."""
    c, token, root = box
    _planned(c, token, c.post(URL, data={"_csrf": token, "_slot": "slot-backup"}).get_data())
    assert (root / "state" / sb.UPLOAD).is_file()
    web(paths=Paths(runtime_root=root))                       # a console start on the same root
    assert not (root / "state" / sb.UPLOAD).exists()


def test_an_upload_of_several_copy_chunks_is_staged_whole(box):
    """A real backup with radio logs is bigger than one copy chunk; the staged file is the whole upload."""
    c, token, root = box
    (root / "state/graywolf/graywolf.db").write_bytes(bytes(range(256)) * (3 * 4096))      # 3 MiB
    body = c.post(URL, data={"_csrf": token, "_slot": "slot-backup"}).get_data()
    assert len(body) > 3 * 2**20
    _planned(c, token, body)
    assert (root / "state" / sb.UPLOAD).read_bytes() == body
