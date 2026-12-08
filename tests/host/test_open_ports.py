"""Firewall open ports: the saved rows become the candidate's extra_allow entries, and a box without
rows gets its first rows from the old `[firewall]` keys and sshd's own ports (docs/firewall.md)."""

from __future__ import annotations

import json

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
