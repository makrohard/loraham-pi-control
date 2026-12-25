"""A full or read-only disk, as after an SD card error: each form that saves answers with the system's reason, and no
setting changes. The stacks' own Settings: tests/core/test_config_interruption.py."""
from __future__ import annotations

import errno
import os
import shutil

import pytest

import radios_fixture
from lhpc.core import runtime_fs
from lhpc.core.config import save_webserver_config
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

FORMS = [
    ("/webserver/configure", {"port": "9001"}),
    ("/stacks/graywolf/webserver", {"page": "graywolf@r1", "port": "9460"}),
    ("/webserver/stacks", {"mode": "local", "scheme": "https", "access_mode": "local-open-remote-auth"}),
    ("/webserver/init", {"confirm_phrase": "recreate"}),
    ("/webserver/tls-renew", {}),
    ("/firewall/configure", {"mode": "secure-default"}),
    ("/radio/r1/set/SF", {"dp_SF": "9"}),
    ("/stacks/daemon/daemon-params", {"radio": "r1", "dp_SF": "9"}),
    ("/stacks/daemon/daemon-params/apply", {"radio": "r1", "dp_SF": "9"}),
    ("/backup/download", {}),
    ("/auto-install/ack", {}),
    ("/stacks/meshcom/hmac/renew/recover", {}),
]
FORMS += [("/action", {"op": op, "target": "daemon", "confirmed": "yes", "confirm_text": "daemon"})
          for op in ("install", "update", "build", "test", "clean", "uninstall")]
FORMS += [("/action", {"op": op, "target": "daemon@r1", "confirmed": "yes"}) for op in ("start", "restart")]
CASES = [(url, fields, code) for url, fields in FORMS for code in (errno.ENOSPC, errno.EROFS)]
CASES.append(("/webserver/reset", {"confirm_phrase": "reset"}, errno.ENOSPC))
CASES.append(("/hardware/enabled", {"rid": "r2", "enabled": "off"}, errno.EROFS))      # the list has its own writer


def _service(root):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=root))


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """The runtime folder of a box with two radios, its certificates and one saved web proxy."""
    root = tmp_path_factory.mktemp("seeded")
    radios_fixture.write(root)
    svc = _service(root)
    assert svc.webserver_init().ok and svc.stack_web_configure("graywolf@r1", mode="local", port=9450).ok
    return root


@pytest.fixture
def client(seeded, tmp_path, web):
    """The console of that box, on a copy of its folder."""
    shutil.copytree(seeded, tmp_path, dirs_exist_ok=True)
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
def test_a_form_says_why_nothing_was_saved(tmp_path, client, csrf, monkeypatch, url, fields, code):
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


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS], ids=["full", "read-only"])
def test_a_verify_answers_that_the_nginx_config_is_not_valid(client, csrf, monkeypatch, code):
    token = csrf(client)
    monkeypatch.setattr("lhpc.core.webserver.validate_config", lambda *_a: (True, "ok"))      # valid once it is written

    def verify():
        r = client.post("/webserver/verify", data={"_csrf": token})
        with client.session_transaction() as s:
            return r.status_code, " ".join(str(text) for _level, text in s.pop("_flashes", []))
    status, said = verify()
    assert status == 302 and "nginx_present" in said and "nginx_config_valid" not in said, said
    _broken(monkeypatch, code)
    status, said = verify()
    assert status == 302 and "nginx_config_valid" in said, said


def test_a_reset_on_a_read_only_disk_is_refused_as_under_a_busy_lock(tmp_path, client, csrf, monkeypatch):
    token, before = csrf(client), _settings(tmp_path)
    _broken(monkeypatch, errno.EROFS)
    r = client.post("/webserver/reset", data={"_csrf": token, "confirm_phrase": "reset"})
    assert r.status_code == 409 and os.strerror(errno.EROFS) in r.get_data(as_text=True)
    assert _settings(tmp_path) == before


def test_a_reset_on_a_disk_that_fails_after_its_first_save_leaves_no_page_open(tmp_path, client, csrf, monkeypatch):
    token, svc = csrf(client), _service(tmp_path)
    assert svc.stack_web_configure("graywolf@r1", mode="lan", cidrs=["10.0.0.0/8"], confirm=True).ok
    save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["10.0.0.0/8"])
    opened, real = [], runtime_fs.open_lock

    def once(paths, path):
        if path.name == ".lock":
            if opened:
                raise OSError(errno.EROFS, os.strerror(errno.EROFS))
            opened.append(path)
        return real(paths, path)
    monkeypatch.setattr(runtime_fs, "open_lock", once)
    client.post("/webserver/reset", data={"_csrf": token, "confirm_phrase": "reset"})
    config = _service(tmp_path).config()
    assert opened and config.webserver.allowed_cidrs == () and not config.stackweb["graywolf@r1"].enabled


def _expose(svc):
    return svc.webserver_expose(["10.0.0.0/8"], confirm=True, accept_unverified=True, replace_certificate=True)


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS], ids=["full", "read-only"])
@pytest.mark.parametrize("command, lan_ip", [
    (_expose, ""), (_expose, "192.0.2.7"),                       # with the box's address the certificate is replaced first
    (lambda svc: svc.webserver_disable_remote(), ""),
    (lambda svc: svc.webserver_cert_discard_export("phone"), ""),
], ids=["expose", "expose a new address", "disable remote", "discard an export"])
def test_a_webserver_command_says_why_nothing_was_changed(seeded, tmp_path, monkeypatch, command, lan_ip, code):
    shutil.copytree(seeded, tmp_path, dirs_exist_ok=True)
    svc, before = _service(tmp_path), _settings(tmp_path)
    monkeypatch.setattr("lhpc.core.webserver.local_ip", lambda: lan_ip)
    _broken(monkeypatch, code)
    r = command(svc)
    assert not r.ok and os.strerror(code) in " ".join([r.summary, *r.details]), (r.summary, r.details)
    assert _settings(tmp_path) == before
