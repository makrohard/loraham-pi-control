"""Boot auto-restore on/off switch: the config value, `lhpc autostart [on|off]` and the web toggle.

No real process is started here, so these cases carry no `needs_session` marker and also run where
the test process has sid 0 (`os.getsid(0) == 0`); the cases that start a real process stay in
test_boot_restore.py.
"""

import re

import htmlq
import pytest

from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _web_client(svc):
    from lhpc.adapters.web.app import create_app
    return create_app(service_factory=lambda: svc).test_client()


def _csrf_of(client):
    body = client.get("/stacks").get_data(as_text=True)
    m = re.search(r'name="_csrf" value="([^"]+)"', body)
    assert m, "no CSRF token on /stacks"
    return m.group(1)


# --- config: fail-closed switch ------------------------------------------------------------------

def test_boot_config_default_on(tmp_path):
    assert _svc(tmp_path).boot_restore_enabled() == (True, "")


@pytest.mark.parametrize("toml_text,reason_fragment", [
    pytest.param("[boot]\nrestore = false\n", "disabled", id="explicit-off"),
    pytest.param('[boot]\nrestore = "true"\n', "non-boolean", id="non-bool-fails-closed"),
    # A local.toml that cannot be parsed loses the operator's switch — the autonomous starter
    # must NOT fall back to the default-ON (every other consumer stays fail-soft).
    pytest.param("this is { not toml", "unreadable/malformed", id="malformed-toml-fails-closed"),
])
def test_boot_config_off_or_fails_closed(tmp_path, toml_text, reason_fragment):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(toml_text)
    on, reason = _svc(tmp_path).boot_restore_enabled()
    assert on is False and reason_fragment in reason


def test_set_boot_restore_round_trip(tmp_path):
    svc = _svc(tmp_path)
    assert svc.set_boot_restore(False).ok
    assert svc.boot_restore_enabled()[0] is False
    assert svc.set_boot_restore(True).ok
    assert svc.boot_restore_enabled() == (True, "")


def test_set_boot_restore_rejects_non_bool(tmp_path):
    assert _svc(tmp_path).set_boot_restore("on").ok is False


# --- CLI ----------------------------------------------------------------------------------------

@pytest.mark.contract
def test_cli_autostart_show_and_toggle(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["autostart"]) == 0
    out = capsys.readouterr().out
    assert "Boot auto-restore: ON" in out and "last result: (none)" in out
    assert main(["autostart", "off"]) == 0
    capsys.readouterr()
    assert main(["autostart"]) == 0
    assert "Boot auto-restore: OFF" in capsys.readouterr().out


# --- web ----------------------------------------------------------------------------------------

@pytest.mark.contract
def test_web_toggle_round_trip(tmp_path):
    svc = _svc(tmp_path)
    c = _web_client(svc)
    body = c.get("/").get_data(as_text=True)               # System box on the dashboard
    assert htmlq.parse(body).find("input", name="restore")         # the toggle's form field
    tok = _csrf_of(c)
    r = c.post("/boot-restore", data={"_csrf": tok})       # no value -> off
    assert r.status_code == 302
    assert svc.boot_restore_enabled()[0] is False
    r = c.post("/boot-restore", data={"_csrf": tok, "restore": "on"})
    assert r.status_code == 302
    assert svc.boot_restore_enabled() == (True, "")


@pytest.mark.contract
def test_web_toggle_requires_csrf(tmp_path):
    c = _web_client(_svc(tmp_path))
    assert c.post("/boot-restore", data={"restore": "on"}).status_code == 400
