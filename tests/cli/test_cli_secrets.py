"""`lhpc backup` / `lhpc restore` on the command line: the default file name, the old
`lhpc secrets …` verbs are gone, on a terminal `--overwrite` asks for the typed word (anything
else aborts with nothing written), and a backup with a password (gpg) restores only with it. The
restore itself is owned by tests/core/test_secrets_backup.py."""
from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from lhpc.adapters.cli import main as cli
from lhpc.core import secrets_backup
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _root(tmp_path: Path, name: str) -> Path:
    r = tmp_path / name
    for d in ("config/secrets", "config/stacks", "state"):
        (r / d).mkdir(parents=True, exist_ok=True)
    return r


def _svc(root: Path) -> ControllerService:
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))


def _seed(root: Path) -> ControllerService:
    """A box: a PKI, a secret, secrets.toml and graywolf's state."""
    svc = _svc(root)
    assert svc.webserver_init(dns_sans=["box.invalid"], ip_sans=[]).ok
    (root / "config/secrets/xr_pw").write_bytes(b"SECRET-PROBE")
    os.chmod(root / "config/secrets/xr_pw", 0o600)
    (root / "config/secrets.toml").write_text("[x]\n")
    (root / "state/graywolf").mkdir()
    (root / "state/graywolf/graywolf.db").write_bytes(b"db")
    return svc


def _tree(root: Path) -> dict:
    """{relative name: (kind, mode, bytes)} of everything under the restore targets."""
    out = {}
    for top in ("config/tls", "config/secrets", "config/secrets.toml", "state/graywolf"):
        base = root / top
        if not os.path.lexists(base):
            continue
        for p in [base] + (sorted(base.rglob("*")) if base.is_dir() else []):
            st = p.lstat()
            out[str(p.relative_to(root))] = (
                ("dir", stat.S_IMODE(st.st_mode), b"") if p.is_dir()
                else ("file", stat.S_IMODE(st.st_mode), p.read_bytes()))
    return out


def test_on_a_terminal_overwrite_without_the_typed_word_writes_nothing(tmp_path, monkeypatch, capsys):
    a = _root(tmp_path, "a")
    assert _seed(a).secrets_backup(str(tmp_path / "b.tar")).ok
    b = _root(tmp_path, "b")
    before = _tree(b)
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(b))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    assert cli.main(["restore", str(tmp_path / "b.tar"), "--overwrite"]) == 0
    out = capsys.readouterr().out
    assert "Make a backup of this box first: lhpc backup\n" in out                   # the plan's advice
    assert "Aborted; no target was changed." in out and _tree(b) == before


def test_on_a_terminal_overwrite_with_the_typed_word_applies(tmp_path, monkeypatch):
    a = _root(tmp_path, "a")
    assert _seed(a).secrets_backup(str(tmp_path / "b.tar")).ok
    b = _root(tmp_path, "b")
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(b))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "overwrite")
    assert cli.main(["restore", str(tmp_path / "b.tar"), "--overwrite"]) == 0
    assert _tree(b) == _tree(a)


def test_a_restore_that_ctrl_c_breaks_off_says_how_to_repair_the_box(tmp_path, monkeypatch, capsys):
    a, b = _root(tmp_path, "a"), _root(tmp_path, "b")
    assert _seed(a).secrets_backup(str(tmp_path / "b.tar")).ok
    _seed(b)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(b))
    argv, write, left = ["restore", str(tmp_path / "b.tar"), "--overwrite"], secrets_backup._write_member_checked, [3]

    def ctrl_c(*args):
        if not left[0]:
            raise KeyboardInterrupt
        left[0] -= 1
        return write(*args)
    with monkeypatch.context() as m:
        m.setattr(secrets_backup, "_write_member_checked", ctrl_c)
        assert cli.main(argv) == 130
    said = capsys.readouterr().err
    assert _tree(b).keys() < _tree(a).keys(), "the box's own files are gone and the backup's are not all there"
    assert "MIXED" in said and "again with --overwrite" in said, said
    assert cli.main(argv) == 0 and _tree(b) == _tree(a)


def test_lhpc_backup_writes_the_default_file_and_the_old_secrets_verbs_are_gone(tmp_path, monkeypatch, capsys):
    a = _root(tmp_path, "a")
    _seed(a)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("socket.gethostname", lambda: "box1")
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(a))
    assert cli.main(["backup"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "OK    Backup written."
    made = [p.name for p in home.iterdir()]
    assert len(made) == 1 and re.fullmatch(r"lhpc-backup-box1-\d{8}T\d{6}Z\.tar", made[0]), made
    for verb in ("backup", "restore"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["secrets", verb, str(home / made[0])])
        assert exc.value.code == 2
    assert [p.name for p in home.iterdir()] == made


def _home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _pwfile(tmp_path: Path, name: str, text: str) -> str:
    (tmp_path / name).write_text(text)
    return str(tmp_path / name)


@pytest.mark.needs_gpg
def test_a_backup_with_a_password_is_encrypted_and_restores_with_it(short_tmp_path, monkeypatch, capsys):
    """T11: `lhpc backup --password-file` writes `<default>.tar.gpg`, an OpenPGP file with nothing in
    clear; `lhpc restore --password-file --overwrite` brings the box back."""
    tmp_path = short_tmp_path                      # gpg's home (and agent socket) is under the root (C9)
    a, b = _root(tmp_path, "a"), _root(tmp_path, "b")
    _seed(a)
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr("socket.gethostname", lambda: "box1")
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(a))
    pw = _pwfile(tmp_path, "pw", "correct horse\n")
    assert cli.main(["backup", "--password-file", pw]) == 0
    (made,) = home.iterdir()
    assert re.fullmatch(r"lhpc-backup-box1-\d{8}T\d{6}Z\.tar\.gpg", made.name), made.name
    raw = made.read_bytes()
    assert raw[:1] in (b"\x8c", b"\xc3") and raw[257:262] != b"ustar" and b"SECRET-PROBE" not in raw
    assert stat.S_IMODE(made.stat().st_mode) == 0o600
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(b))
    assert cli.main(["restore", str(made), "--password-file", pw, "--overwrite"]) == 0
    assert "OK    Backup restored.\n" in capsys.readouterr().out and _tree(b) == _tree(a)


@pytest.fixture
def _encrypted(short_tmp_path, monkeypatch):
    tmp_path = short_tmp_path                      # gpg's home (and agent socket) is under the root (C9)
    a = _root(tmp_path, "a")
    _seed(a)
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(a))
    assert cli.main(["backup", str(tmp_path / "f.gpg"), "--password-file", _pwfile(tmp_path, "pw", "right\n")]) == 0
    b = _root(tmp_path, "b")
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(b))
    return tmp_path / "f.gpg", b


@pytest.mark.needs_gpg
def test_a_wrong_password_asked_on_the_terminal_changes_nothing(_encrypted, monkeypatch, capsys):
    """T12: an encrypted file asks once for its password; a wrong one is refused, no target changed."""
    f, b = _encrypted
    before, asked = _tree(b), []
    monkeypatch.setattr("getpass.getpass", lambda prompt="": asked.append(prompt) or "wrong")
    assert cli.main(["restore", str(f), "--overwrite"]) == 1
    assert len(asked) == 1 and "could not be decrypted" in capsys.readouterr().out and _tree(b) == before


@pytest.mark.needs_gpg
@pytest.mark.parametrize("damage", ["cut at half", "one byte changed"])
def test_a_damaged_encrypted_file_changes_nothing(_encrypted, short_tmp_path, damage, capsys):
    """T13: a cut or altered encrypted file is refused (gpg fails) and no target is changed."""
    tmp_path = short_tmp_path
    f, b = _encrypted
    raw = bytearray(f.read_bytes())
    if damage == "cut at half":
        raw = raw[:len(raw) // 2]
    else:
        raw[len(raw) // 2] ^= 0x01
    (tmp_path / "bad.gpg").write_bytes(bytes(raw))
    before = _tree(b)
    pw = _pwfile(tmp_path, "pw2", "right\n")
    assert cli.main(["restore", str(tmp_path / "bad.gpg"), "--password-file", pw, "--overwrite"]) == 1
    assert "could not be decrypted" in capsys.readouterr().out and _tree(b) == before


@pytest.mark.needs_gpg
def test_only_the_first_line_of_a_password_file_is_the_password(_encrypted, short_tmp_path, monkeypatch):
    """T15: the backup was made from a file whose first line is `right`; a file with that line and
    another one after it restores it."""
    tmp_path = short_tmp_path
    f, b = _encrypted
    a = tmp_path / "a"
    pw = _pwfile(tmp_path, "pw3", "right\nsomething else\n")
    assert cli.main(["restore", str(f), "--password-file", pw, "--overwrite"]) == 0
    assert _tree(b) == _tree(a)


@pytest.mark.parametrize("case", ["typed twice differently", "empty file", "empty first line",
                                  "first line over 1024 bytes"])
def test_a_refused_password_writes_no_file_and_runs_no_gpg(tmp_path, monkeypatch, capsys, case):
    """T15: `--password` typed twice differently, a `--password-file` that is empty or whose first line
    is empty (only the first line counts) and a first line over 1024 bytes are refused before gpg
    runs; no file is written."""
    a = _root(tmp_path, "a")
    _seed(a)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(cli, "ControllerService", lambda: _svc(a))
    runs = []
    monkeypatch.setattr(subprocess, "run", lambda argv, *x, **k: runs.append(argv))
    if case == "typed twice differently":
        answers = iter(["one", "two"])
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
        argv, said = ["--password"], "The two passwords differ"
    elif case == "empty file":
        argv, said = ["--password-file", _pwfile(tmp_path, "pw", "")], "The password is empty."
    elif case == "empty first line":
        argv, said = ["--password-file", _pwfile(tmp_path, "pw", "\nsecond line\n")], "The password is empty."
    else:
        argv, said = ["--password-file", _pwfile(tmp_path, "pw", "x" * 1025 + "\n")], "Password too long"
    assert cli.main(["backup", str(out / "f.gpg"), *argv]) == 1
    assert said in capsys.readouterr().out and list(out.iterdir()) == [] and runs == []
