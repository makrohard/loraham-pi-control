"""W17 NA, C9 rule (INTERFACE-NAUX-v3): when the one apply moves the firewall's AP subnet with the setting, it goes
through firewall_configure, so the rendered firewall apply script carries the new subnet; a subnet set apart is
kept and the script keeps it. No privileged command runs: the scripts are rendered, never executed."""
from __future__ import annotations

import errno
import json
import os
import re
from unittest.mock import create_autospec

import pytest

import settings_fixture
from lhpc.core import config as cfgmod
from lhpc.core import runtime_fs
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path, authorized=True):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    no_wifi_on = {("nmcli", *ControllerService._NM_ACTIVE): CommandResult(0, "", ""),
                  ("nmcli", "-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"):
                      CommandResult(0, "U1:lhpc-ap:802-11-wireless:yes:0\n", ""),
                  ("nmcli", "-g", "connection.interface-name,ipv4.method,ipv4.addresses", "connection", "show", ControllerService.AP_PROFILE):
                      CommandResult(0, "wlan0\nshared\n10.42.0.1/24\n", "")}
    svc = ControllerService(system=FakeSystem(files={"/proc/uptime": "100.0 200.0\n"}, commands=no_wifi_on).system,
                            paths=Paths(runtime_root=tmp_path))
    svc._ap_profile = lambda: svc.AP_PROFILE if authorized else ""      # the network gate: an AP box, the operator
    svc._network_authorized = lambda: authorized             # authorized for NetworkManager, unless the case says not
    return svc


def _rendered_ap(tmp_path) -> dict:
    """The AP part of the candidate embedded in the rendered apply script (config/files/firewall)."""
    text = (tmp_path / "config" / "files" / "firewall" / "firewall-apply.sh").read_text(encoding="utf-8")
    aps = [json.loads(m) for m in re.findall(r'"ap": (\{[^{}]*\})', text)]
    assert aps, "no AP section in the rendered apply script"
    assert all(a == aps[0] for a in aps)
    return aps[0]


@pytest.mark.parametrize("saved, follows", [("10.42.0.0/24", True), ("192.168.4.0/24", False)],
                         ids=["following-moves", "set-apart-kept"])
def test_the_apply_re_renders_the_firewall_with_the_subnet_it_moves(tmp_path, saved, follows):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr=saved).ok
    svc._invalidate_config()
    assert _rendered_ap(tmp_path)["cidr"] == saved
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert res.ok, res.summary
    svc._invalidate_config()
    want = "10.43.0.0/24" if follows else saved
    assert cfgmod.load_config(svc._paths).firewall.ap_cidr == want
    assert _rendered_ap(tmp_path) == {"enabled": True, "interface": "wlan0", "cidr": want}


def test_neither_subnet_changes_while_a_table_of_the_settings_does_not_read(tmp_path):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    local = tmp_path / "config" / "local.toml"
    local.write_text('pins = "x"\n' + local.read_text())
    before = local.read_bytes()
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert not res.ok and res.data == {"reason": "config-unreadable"} and local.read_bytes() == before


# ---- the recovery path from a bad stored value (follow-up of W17: a recovery command works from the broken state) ----

@pytest.mark.parametrize("live", [True, False])
def test_the_apply_asks_for_the_firewall_only_while_the_new_subnet_is_not_applied(tmp_path, monkeypatch, live):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    status = svc.firewall_status
    monkeypatch.setattr(svc, "firewall_status", lambda: {**status(), "live_ok": live})      # LHPC applied it itself
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    details = " ".join(res.details)
    assert res.ok, res.summary
    assert "10.42.0.0/24 -> 10.43.0.0/24" in details and ("apply the firewall" in details) is not live
    assert res.next_commands == ([] if live else svc._fw_apply_lines()) and svc._fw_apply_lines()


def _bad_stored(tmp_path):
    p = tmp_path / "config" / "local.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[operator]\ncallsign = "XX0XXA"\n\n[network]\nap_cidr = "8.8.8.0/24"\n', encoding="utf-8")
    p.chmod(0o600)
    return p


def test_the_apply_of_default_clears_a_bad_stored_value(tmp_path):
    p = _bad_stored(tmp_path)
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.load_config(Paths(runtime_root=tmp_path))
    svc = _svc(tmp_path)
    res = svc.network_set_ap_cidr("default", type(svc).AP_CIDR_CONFIRM)
    assert res.ok, res.summary
    cfg = cfgmod.load_config(Paths(runtime_root=tmp_path))
    assert cfg.network.ap_cidr == "10.42.0.0/24" and cfg.operator.callsign == "XX0XXA"
    assert "ap_cidr" not in p.read_text(encoding="utf-8")


def test_the_apply_of_a_value_from_a_bad_stored_value_is_refused_naming_the_way_out(tmp_path):
    p = _bad_stored(tmp_path)
    before = p.read_bytes()
    svc = _svc(tmp_path)
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert not res.ok and "--ap-cidr default" in " ".join([res.summary, *res.details, *res.next_commands])
    assert p.read_bytes() == before


def test_the_cli_recovers_from_a_bad_stored_value(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    _bad_stored(tmp_path)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    rc = main(["network", "--ap-cidr", "default", "--confirm-phrase", "change-ap-subnet"])
    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert cfgmod.load_config(Paths(runtime_root=tmp_path)).network.ap_cidr == "10.42.0.0/24"


# ---- G1-C10: the apply passes the network gate; a firewall that cannot follow rolls the setting back --------------

def test_the_apply_is_refused_without_the_network_authorization_and_writes_nothing(tmp_path):
    svc = _svc(tmp_path, authorized=False)
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert (res.ok, res.summary) == (False, "Not changed: network controls are not available on this box")
    assert not (tmp_path / "config" / "local.toml").exists()


def test_the_recovery_from_a_bad_stored_value_needs_no_gate(tmp_path):
    _bad_stored(tmp_path)
    svc = _svc(tmp_path, authorized=False)
    assert svc.network_set_ap_cidr("default", type(svc).AP_CIDR_CONFIRM).ok


def test_a_firewall_that_cannot_follow_rolls_the_setting_back(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    svc._invalidate_config()
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(ControllerService, "firewall_configure", lambda self, **kw: ActionResult(False, "render failed"))
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert (res.ok, res.summary) == (False, "Not changed: the firewall's AP subnet could not follow (render failed); "
                                            "the AP subnet stays 10.42.0.0/24")
    svc._invalidate_config()
    assert cfgmod.load_config(svc._paths).network.ap_cidr == "10.42.0.0/24"


@pytest.mark.parametrize("bad", range(1, 7))
def test_a_read_that_fails_once_never_parts_the_two_subnets(tmp_path, monkeypatch, bad):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    svc._invalidate_config()
    with monkeypatch.context() as patch:
        reads = settings_fixture.fail_once(patch, bad)
        res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert len(reads) >= bad                                             # it did fail
    cfg = cfgmod.load_config(svc._paths)
    assert cfg.network.ap_cidr == cfg.firewall.ap_cidr == ("10.43.0.0/24" if res.ok else "10.42.0.0/24"), res.summary


@pytest.mark.parametrize("fault", [cfgmod.ConfigError, OSError], ids=["busy", "disk"])
def test_a_rollback_that_fails_says_so_and_names_the_way_back(tmp_path, monkeypatch, fault):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(ap_enabled=True, ap_interface="wlan0", ap_cidr="10.42.0.0/24").ok
    svc._invalidate_config()
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(ControllerService, "firewall_configure", lambda self, **kw: ActionResult(False, "render failed"))
    real = cfgmod.set_network
    calls = []

    def set_network(paths, *, ap_cidr):
        calls.append(ap_cidr)
        if len(calls) > 1:                                  # the rollback write fails
            raise fault("local.toml is busy")
        return real(paths, ap_cidr=ap_cidr)
    monkeypatch.setattr(cfgmod, "set_network", set_network)
    res = svc.network_set_ap_cidr("10.43.0.0/24", type(svc).AP_CIDR_CONFIRM)
    assert (res.ok, res.data["reason"]) == (False, "rollback-failed")
    assert res.summary == ("The firewall's AP subnet could not follow (render failed) and the setting could not be set "
                           "back (local.toml is busy): network.ap_cidr is 10.43.0.0/24, the firewall's AP subnet may "
                           "differ")
    assert res.next_commands == ["lhpc network --ap-cidr 10.42.0.0/24 --confirm-phrase change-ap-subnet"]


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS], ids=["full", "read-only"])
@pytest.mark.parametrize("stored, wanted", [("10.42.0.0/24", "10.43.0.0/24"), ("not a subnet", "default")], ids=["a new range", "a bad stored one"])
def test_a_range_that_the_disk_refuses_says_why_and_changes_nothing(tmp_path, monkeypatch, stored, wanted, code):
    svc = _svc(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.write_text(f'[network]\nap_cidr = "{stored}"\n')
    before = local.read_bytes()
    monkeypatch.setattr(runtime_fs, "atomic_write_bytes", create_autospec(runtime_fs.atomic_write_bytes, side_effect=OSError(code, os.strerror(code))))
    res = svc.network_set_ap_cidr(wanted, svc.AP_CIDR_CONFIRM)
    assert not res.ok and os.strerror(code) in res.summary and local.read_bytes() == before
