"""Firewall open ports: the saved rows become the candidate's extra_allow entries, and a box without
rows gets its first rows from the old `[firewall]` keys and sshd's own ports."""

from __future__ import annotations

import json

import pytest

from lhpc.core import config as cfgmod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

SSH = {"name": "SSH", "port": "22", "proto": "tcp", "from": "anywhere", "on": True}


def _svc(tmp_path, *, toml="", etc_root=None):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(toml)
    return ControllerService(system=FakeSystem(etc_root=etc_root).system, paths=Paths(runtime_root=tmp_path))


def _rows_toml(rows):
    return f"[firewall]\nmode = \"secure-default\"\nopen_ports = '{json.dumps(rows)}'\n"


def _entries(svc, port):
    return sorted((e["family"], e["cidr"], e["port"], e["port_end"])
                  for e in svc.firewall_candidate()["extra_allow"] if e["port"] == port)


def test_switched_on_rows_become_one_entry_per_source_and_off_rows_none(tmp_path):
    svc = _svc(tmp_path, toml=_rows_toml([
        SSH,
        {"name": "Waev", "port": "8792", "proto": "tcp", "from": "home", "on": True},
        {"name": "Outpost", "port": "8000-8010", "proto": "tcp", "from": "anywhere", "on": True},
        {"name": "Old", "port": "9000", "proto": "tcp", "from": "anywhere", "on": False}]))
    assert _entries(svc, 22) == [("ipv4", "0.0.0.0/0", 22, 22), ("ipv6", "::/0", 22, 22)]
    assert _entries(svc, 8792) == [("ipv4", "10.0.0.0/8", 8792, 8792), ("ipv4", "172.16.0.0/12", 8792, 8792),
                                   ("ipv4", "192.168.0.0/16", 8792, 8792), ("ipv6", "fc00::/7", 8792, 8792),
                                   ("ipv6", "fe80::/10", 8792, 8792)]
    assert _entries(svc, 8000) == [("ipv4", "0.0.0.0/0", 8000, 8010), ("ipv6", "::/0", 8000, 8010)]
    assert _entries(svc, 9000) == []                     # off: absent, beside the on rows above


def _etc(tmp_path, main="", drop_in=None):
    ssh = tmp_path / "etc-root" / "etc" / "ssh"
    (ssh / "sshd_config.d").mkdir(parents=True)
    (ssh / "sshd_config").write_text(main)
    if drop_in is not None:
        (ssh / "sshd_config.d" / "10-port.conf").write_text(drop_in)
    return str(tmp_path / "etc-root")


def _first_rows(tmp_path, toml, etc_root):
    return [(r["name"], r["port"], r["proto"], r["from"], r["on"])
            for r in _svc(tmp_path, toml=toml, etc_root=etc_root).firewall_settings_view()["open_ports"]]


def test_first_rows_union_the_old_ssh_ports_with_sshd_ports(tmp_path):
    etc = _etc(tmp_path, main="# Port 2000\nPort 2222\n")
    assert _first_rows(tmp_path, '[firewall]\nssh_ports = "22"\n', etc) == [
        ("SSH", "22", "tcp", "anywhere", True), ("SSH 2222", "2222", "tcp", "anywhere", True)]


def test_first_rows_keep_port_22_when_sshd_names_no_port(tmp_path):
    etc = _etc(tmp_path, main="PermitRootLogin no\n")
    assert _first_rows(tmp_path, '[firewall]\nssh_ports = "2222"\n', etc) == [
        ("SSH", "22", "tcp", "anywhere", True), ("SSH 2222", "2222", "tcp", "anywhere", True)]


def test_first_rows_take_the_drop_in_ports_alone(tmp_path):
    etc = _etc(tmp_path, main="Include /etc/ssh/sshd_config.d/*.conf\n", drop_in="Port 2022\n")
    assert _first_rows(tmp_path, "", etc) == [("SSH", "2022", "tcp", "anywhere", True)]


def test_first_rows_default_to_ssh_22(tmp_path):
    assert _first_rows(tmp_path, "", None) == [("SSH", "22", "tcp", "anywhere", True)]


def test_first_rows_group_the_old_extra_allow_per_port(tmp_path):
    extra = [{"proto": "tcp", "family": "ipv4", "addr": "*", "port": 8792, "cidr": "0.0.0.0/0"},
             {"proto": "tcp", "family": "ipv6", "addr": "*", "port": 8792, "cidr": "::/0"}]
    toml = f"[firewall]\nextra_allow = '{json.dumps(extra)}'\n"
    assert _first_rows(tmp_path, toml, None) == [
        ("SSH", "22", "tcp", "anywhere", True), ("port 8792 tcp", "8792", "tcp", "anywhere", True)]


# --- the one SSH rule: a save after which less gets in over SSH than before it asks for one confirm ------------

ON = {"enabled": True, "mode": "secure-default"}
OFF = {"enabled": False, "mode": "secure-default"}
COMPAT = {"enabled": True, "mode": "compatibility"}
HOME = {**SSH, "from": "home"}
SSH_2222 = {**SSH, "name": "SSH 2222", "port": "2222"}


@pytest.mark.parametrize("sshd, start, rows, change, left", [
    # the save that starts to limit: off and compatibility mode let everyone in
    ("2222", OFF, [SSH], {"enabled": True}, "port 2222: nobody"),
    ("2222", OFF, [SSH], {"recommended": True}, "port 2222: nobody"),
    ("2222", COMPAT, [SSH], {"mode": "secure-default"}, "port 2222: nobody"),
    ("2222", COMPAT, [SSH], {"recommended": True}, "port 2222: nobody"),
    ("2222", OFF, [SSH, SSH_2222], {"enabled": True}, ""),
    ("2222", OFF, [{**SSH, "name": "range", "port": "2000-3000"}], {"enabled": True}, ""),
    ("", OFF, [SSH], {"enabled": True}, ""),
    ("", OFF, [HOME], {"enabled": True}, "port 22: home"),
    ("", OFF, [SSH], {"open_ports": [HOME]}, ""),
    ("", COMPAT, [SSH], {"open_ports": []}, ""),
    # a row of a firewall that limits
    ("", ON, [SSH], {"open_ports": [HOME]}, "port 22: home"),
    ("", ON, [SSH], {"open_ports": [{**SSH, "from": "0.0.0.0/0"}]}, "port 22: 0.0.0.0/0"),       # IPv6 dropped
    ("", ON, [SSH], {"open_ports": [{**SSH, "on": False}]}, "port 22: nobody"),
    ("", ON, [{**SSH, "from": "10.0.0.0/24"}], {"open_ports": [{**SSH, "from": "10.0.0.0/25"}]}, "port 22: 10.0.0.0/25"),
    ("", ON, [{**SSH, "from": "10.0.0.0/24"}], {"open_ports": [{**SSH, "from": "10.1.0.0/24"}]}, "port 22: 10.1.0.0/24"),
    ("", ON, [{**SSH, "from": "10.0.0.0/25"}], {"open_ports": [{**SSH, "from": "10.0.0.0/24"}]}, ""),
    ("", ON, [SSH, SSH_2222], {"open_ports": [SSH]}, "port 2222: nobody"),
    ("", ON, [{**SSH, "port": "2221-2223"}], {"open_ports": [{**SSH, "port": "2221"}, {**SSH_2222, "port": "2223"}]},
     "port 2222: nobody"),                                                                        # inside a range
    ("", ON, [{**SSH, "port": "1-1023"}], {"open_ports": []}, "ports 1-1023: nobody"),
    ("", ON, [SSH, SSH_2222], {"open_ports": []}, "port 22: nobody; port 2222: nobody"),
    ("", ON, [{**SSH, "port": "2221-2222"}], {"open_ports": [{**SSH, "port": "2221", "from": "10.1.0.0/24"}]},
     "port 2221: 10.1.0.0/24; port 2222: nobody"),                                                # two answers
    ("", ON, [{**SSH, "name": "door"}], {"recommended": True}, "port 22: nobody"),                # not an SSH row by name
    ("", ON, [SSH], {"open_ports": [HOME, {**SSH, "name": "all", "port": "1-1023"}]}, ""),        # another row covers it
    ("", ON, [HOME], {"open_ports": [SSH]}, ""),
    ("", ON, [HOME], {"recommended": True}, ""),
    ("", ON, [SSH, {**SSH_2222, "on": False}, {**SSH, "name": "Waev", "port": "8792"}], {"recommended": True}, ""),
    ("", ON, [HOME], {"enabled": False}, ""),
    ("", ON, [HOME], {"mode": "compatibility"}, ""),
    ("2222", ON, [SSH], {"ap_enabled": False}, ""),                                               # closed before the save
])
def test_a_save_that_lets_less_in_over_ssh_is_not_saved_until_confirmed(tmp_path, sshd, start, rows, change, left):
    svc = _svc(tmp_path, etc_root=_etc(tmp_path, f"Port {sshd}\n" if sshd else ""))
    assert svc.firewall_configure(open_ports=rows, confirm_close_ssh=True, **start).ok
    before = svc.config().firewall
    r = svc.firewall_configure(**change)
    assert r.ok is not bool(left), r.summary
    if left:
        assert "this limits SSH" in r.summary and f"{left}." in r.summary and "(close-ssh)" in r.summary
        assert svc.config().firewall == before
        assert svc.firewall_configure(confirm_close_ssh=True, **change).ok and svc.config().firewall != before
    want = {"enabled": True, "mode": "secure-default", "open_ports": [
        r for r in rows if r["on"] and r["name"].startswith("SSH")]} if "recommended" in change else change
    got = {k: getattr(svc.config().firewall, k) for k in want}
    assert got == {k: tuple(v) if k == "open_ports" else v for k, v in want.items()}


def test_narrowing_the_ssh_row_on_the_consoles_port_asks_though_the_console_stays_open_to_all(tmp_path):
    """The question looks at the rows: what LHPC opens on the same port for a web page is no row."""
    row = {**SSH, "port": "8443", "from": "0.0.0.0/0"}
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(Paths(runtime_root=tmp_path), bind="0.0.0.0", port=8443, remote_exposed=True,
                                 allowed_cidrs=["0.0.0.0/0"])
    svc._invalidate_config()
    assert svc.firewall_configure(open_ports=[row], confirm_close_ssh=True, **ON).ok
    opened = [e["port"] for e in svc.firewall_candidate()["proxy_ingress"]]
    before = svc.config().firewall
    r = svc.firewall_configure(open_ports=[{**row, "from": "home"}])
    assert 8443 in opened and not r.ok and "port 8443: home." in r.summary, r.summary
    assert svc.config().firewall == before
