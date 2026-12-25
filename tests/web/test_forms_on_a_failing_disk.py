"""A full or read-only disk, as after an SD card error: each job of the console answers with the system's reason, and
no setting changes. The stacks' own Settings: tests/core/test_config_interruption.py."""
from __future__ import annotations

import errno
import os

import pytest

import radios_fixture
from lhpc.core import runtime_fs
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

FORMS = [("/auto-install/ack", {}), ("/stacks/meshcom/hmac/renew/recover", {})]
FORMS += [("/action", {"op": op, "target": "daemon", "confirmed": "yes", "confirm_text": "daemon"})
          for op in ("install", "update", "build", "test", "clean", "uninstall")]
FORMS += [("/action", {"op": op, "target": "daemon@r1", "confirmed": "yes"}) for op in ("start", "restart")]
CASES = [(url, fields, code) for url, fields in FORMS for code in (errno.ENOSPC, errno.EROFS)]


def _service(root):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))


@pytest.fixture
def client(tmp_path, web):
    """The console of a box with two radios."""
    radios_fixture.write(tmp_path)
    return web(service_factory=lambda: _service(tmp_path))


def _broken(monkeypatch, code):
    """ENOSPC: every write of a file fails. EROFS: the lock files do not open either."""
    def fails(*_a, **_k):
        raise OSError(code, os.strerror(code))
    writers = [name for name in dir(runtime_fs) if name.startswith("atomic_write")]
    for name in writers + (["open_lock"] if code == errno.EROFS else []):
        monkeypatch.setattr(runtime_fs, name, fails)


def _settings(root):
    return {p: p.read_bytes() for p in (root / "config").rglob("*.toml")}


@pytest.mark.parametrize("url, fields, code", CASES, ids=[f"{url} {f.get('op', '')}-{errno.errorcode[code]}" for url, f, code in CASES])
def test_a_job_that_cannot_start_says_why(tmp_path, client, csrf, monkeypatch, url, fields, code):
    token = csrf(client)
    before = _settings(tmp_path)
    if fields.get("op") == "start":                                  # the daemon can start: only its file cannot be written
        monkeypatch.setattr(ControllerService, "is_installed", lambda *_a, **_k: True)
        monkeypatch.setattr(ControllerService, "start_readiness", lambda *_a, **_k: ([], []))
        monkeypatch.setattr(ControllerService, "install_dep_gate", lambda *_a, **_k: {"block": [], "warn": []})
    _broken(monkeypatch, code)
    r = client.post(url, data={"_csrf": token, **fields})
    with client.session_transaction() as s:
        said = " ".join(str(text) for level, text in s.get("_flashes", []) if not level.startswith("ok"))
    assert r.status_code == 302 and os.strerror(code) in said, (r.status_code, r.headers.get("Location"), said)
    assert _settings(tmp_path) == before
