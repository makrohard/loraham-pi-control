"""Test-lab mode: the two-key activation latch, the ControllerService injection seam
(production byte-path when off; explicit injection always wins), the LabRunner's
deny/simulate/passthrough dispatch, scenario-driven simulators, the LabFs overlay, the
spawn guard, and the simulated boot identity."""
from __future__ import annotations

import contextlib
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import lhpc_testlab as testlab
import pytest
from lhpc_testlab import (
    manifest_overlay,
    nm,
    ops,
    provider,
    rules,
    scenarios,
    supervisor,
)
from lhpc_testlab.system import LabFs, LabRunner, build_lab_system
from lhpc_testlab.testing import make_lab_root

from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, FileSystem, RealSystem
from lhpc.core.reslock import ResourceBusy
from lhpc.core.service_base import ActionResult, AdmissionRefused
from lhpc.core.services import ControllerService

pytestmark = pytest.mark.lab_serial         # resets and fake daemons (testlab/tests/conftest.py)

# --- activation latch -------------------------------------------------------------------


def test_latch_needs_both_keys(tmp_path, monkeypatch):
    paths = Paths(runtime_root=tmp_path)
    monkeypatch.delenv("LHPC_TESTLAB", raising=False)
    assert testlab.active(paths) is False
    # marker alone (production process pointed at a lab root) -> off
    (tmp_path / "state" / "testlab").mkdir(parents=True)
    (tmp_path / "state" / "testlab" / "enabled").write_text("lab\n")
    assert testlab.active(paths) is False
    # env alone (operator intent against a production root) -> off
    monkeypatch.setenv("LHPC_TESTLAB", "1")
    other = Paths(runtime_root=tmp_path / "prod")
    assert testlab.active(other) is False
    # both -> on
    assert testlab.active(paths) is True


def test_service_lab_path_and_explicit_injection_wins(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    svc = ControllerService(paths=paths)
    assert type(svc._system.runner) is LabRunner and svc._ext is not None
    # explicit system injection (every existing test) bypasses the probe entirely
    svc2 = ControllerService(system=FakeSystem().system, paths=paths)
    assert type(svc2._system.runner) is FakeSystem and svc2._ext is None


def test_an_active_lab_follows_the_overlay_path_present_or_not(tmp_path, monkeypatch):
    """An active lab never falls back to the packaged manifest (its meshtastic module is the real radio, its graywolf
    iGate the live APRS-IS network): without an overlay the manifest load fails closed on the absent path."""
    paths = make_lab_root(tmp_path, monkeypatch)
    overlay = manifest_overlay.overlay_path(paths)
    svc = ControllerService(paths=paths)
    assert svc._manifest_path == overlay
    with pytest.raises(FileNotFoundError):
        svc.stacks()
    overlay.write_text("# lab overlay\n")
    assert ControllerService(paths=paths)._manifest_path == overlay


# --- rules / runner dispatch --------------------------------------------------------------


def test_classify_deny_simulate_pass():
    assert rules.classify(["sudo", "true"])[0] == "deny"
    assert rules.classify(["/usr/sbin/nft", "-f", "x"])[0] == "deny"
    assert rules.classify(["dpkg", "-i", "x.deb"])[0] == "deny"
    assert rules.classify(["dpkg-query", "-W", "x"])[0] == "pass"
    assert rules.classify(["nmcli", "general"])[0] == "simulate"
    assert rules.classify(["busctl", "call"])[0] == "simulate"
    assert rules.classify(["systemctl", "--user", "show", "u"])[0] == "simulate"
    assert rules.classify(["gcc", "-o", "x", "x.c"])[0] == "pass"


def test_the_lab_system_reads_its_hosts_usb_bus(tmp_path, monkeypatch):
    # The lab's USB probes read the real host, as the product does (its runner and filesystem are wrapped, not its
    # sysfs root, its udev rule root or its group reader).
    lab, real = build_lab_system(make_lab_root(tmp_path, monkeypatch)), RealSystem()
    assert (lab.sys_root, lab.etc_root, lab.usb_groups) == (real.sys_root, real.etc_root, real.usb_groups)
    assert (real.sys_root, real.etc_root) == ("/sys", "/")


def test_the_lab_system_reads_the_daemons_sockets_in_the_lab_root(tmp_path, monkeypatch):
    assert build_lab_system(make_lab_root(tmp_path, monkeypatch)).daemon_dir == str(tmp_path / "state" / "loraham")


def test_runner_denies_and_logs(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    r = runner.run(["sudo", "reboot"], 5.0)
    assert r.returncode == 1 and "refused host-mutating" in r.stderr
    assert "DENIED" in (tmp_path / "state" / "testlab" / "events.log").read_text()


def test_runner_passthrough_runs_and_audits(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    r = runner.run(["echo", "lab"], 5.0)
    assert r.returncode == 0 and r.stdout.strip() == "lab"
    assert "echo lab" in (tmp_path / "state" / "testlab" / "commands.log").read_text()


# --- simulators -----------------------------------------------------------------------


def test_the_labs_access_point_goes_off_and_gives_way_to_a_network(tmp_path, monkeypatch):
    from lhpc.core import ap_fallback, lifecycle
    paths = make_lab_root(tmp_path, monkeypatch)
    svc = ControllerService(system=build_lab_system(paths), paths=paths)
    monkeypatch.setattr(lifecycle.Lifecycle, "_real_spawn", lambda *a, **kw: 4_000_000)          # the test is the helper

    def profiles():
        return {c["name"]: c for c in svc._nm_connections()}
    joined = next(c for c in profiles().values() if c["name"] != "lhpc-ap")
    assert svc._system.runner.run(["nmcli", "connection", "modify", joined["uuid"], "connection.autoconnect", "yes"], 5.0).returncode == 0
    assert [c["name"] for c in ap_fallback.needs_ap_card(svc, svc._nm_connections())] == [joined["name"]]
    assert svc._network_watch_tick()[0] and profiles()["lhpc-ap"]["priority"] == "-999" and profiles()[joined["name"]]["autoconnect"]
    on = svc.network_ap_on(apply=True)
    assert on.ok and profiles()["lhpc-ap"]["priority"] == "-999", on.summary
    assert svc.network_ap_off(apply=True).ok
    rec = json.loads(svc._net_pending_path().read_text())
    svc.network_finalize(uuid=rec["uuid"], op_id=rec["op_id"], delay=0.0)
    assert json.loads(svc._net_outcome_path().read_text())["ok"] and profiles()["lhpc-ap"]["autoconnect"] is False


def test_the_labs_running_access_point_keeps_its_address_until_it_is_started_again(tmp_path, monkeypatch):
    from lhpc.core import lifecycle
    paths = make_lab_root(tmp_path, monkeypatch)
    svc = ControllerService(system=build_lab_system(paths), paths=paths)
    monkeypatch.setattr(lifecycle.Lifecycle, "_real_spawn", lambda *a, **kw: 4_000_000)          # the test is the helper
    joined = next(c for c in svc._nm_connections() if c["name"] != "lhpc-ap")

    def runs_on():
        svc._net_view_invalidate()
        view = svc.network_view()
        return view["mode"], view["active"].get("address"), bool(view["ap_restart"])
    nmcli = lambda *args: svc._system.runner.run(["nmcli", "connection", *args], 5.0).returncode      # noqa: E731
    ap = next(c["uuid"] for c in svc._nm_connections() if c["name"] == "lhpc-ap")
    assert nmcli("up", ap) == 0 and runs_on() == ("ap", "10.42.0.1/24", False)
    assert svc.network_set_ap_cidr("10.43.0.0/24", svc.AP_CIDR_CONFIRM).ok and runs_on() == ("ap", "10.42.0.1/24", True)
    assert nmcli("up", ap) == 0 and runs_on() == ("ap", "10.43.0.1/24", False)
    assert svc.network_set_ap_cidr("10.44.0.0/24", svc.AP_CIDR_CONFIRM).ok and nmcli("up", joined["uuid"]) == 0
    assert nmcli("down", joined["uuid"]) == 0 and runs_on() == ("ap", "10.44.0.1/24", False)       # it comes back by itself


def test_nmcli_sim_describes_the_profiles_before_an_unknown_one(tmp_path, monkeypatch):
    run = build_lab_system(make_lab_root(tmp_path, monkeypatch)).runner.run
    listed = run(["nmcli", "-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"], 5.0).stdout
    a, b = [line.split(":")[0] for line in listed.splitlines()][:2]
    for uuids, rc, told in (([a, b], 0, [a, b]), ([a, b, "no-such"], 10, [a, b]), ([a, "no-such", b], 10, [a]), (["no-such", a], 10, [])):
        got = run(["nmcli", "-t", "-f", "connection.uuid", "connection", "show", *uuids], 5.0)
        assert (got.returncode, "unknown" in got.stderr) == (rc, rc == 10)
        assert got.stdout == "\n".join(f"connection.uuid:{u}\n" for u in told)         # an empty line between two profiles


def test_nmcli_sim_profiles_scan_and_join(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    out = runner.run(["nmcli", "-t", "-f",
                      "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY",
                      "connection", "show"], 5.0)
    assert out.returncode == 0 and "lhpc-ap:802-11-wireless:yes:0" in out.stdout
    # healthy scenario: a client profile is active
    act = runner.run(["nmcli", "-t", "-f", "UUID,NAME,TYPE,DEVICE",
                      "connection", "show", "--active"], 5.0)
    assert "LabNet" in act.stdout
    # join flow: add creates a profile whose UUID rides the reply; up with the secrets
    # file present succeeds and persists the secret (NM keyfile semantics)
    add = runner.run(["nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
                      "con-name", "CoffeeShop", "ssid", "CoffeeShop",
                      "connection.autoconnect", "no",
                      "connection.autoconnect-priority", "0",
                      "802-11-wireless-security.key-mgmt", "wpa-psk"], 5.0)
    assert add.returncode == 0
    uid = add.stdout.split("(")[1].split(")")[0]
    up_nosecret = runner.run(["nmcli", "connection", "up", uid, "ifname", "wlan0"], 5.0)
    assert up_nosecret.returncode == 4 and "Secrets" in up_nosecret.stderr
    pw = tmp_path / "pw"
    pw.write_text("802-11-wireless-security.psk:s3c\n")
    up = runner.run(["nmcli", "connection", "up", uid, "ifname", "wlan0",
                     "passwd-file", str(pw)], 5.0)
    assert up.returncode == 0
    again = runner.run(["nmcli", "connection", "up", uid, "ifname", "wlan0"], 5.0)
    assert again.returncode == 0                       # secret persisted


def test_nmcli_sim_scenarios_wrong_password_and_unreachable(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    scenarios.apply(paths, "wrong-password")
    labnet = nm._uid("LabNet")
    # reseeded for the scenario: no client profile while on AP fallback
    conns = runner.run(["nmcli", "-t", "-f",
                        "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY",
                        "connection", "show"], 5.0)
    assert "LabNet" not in conns.stdout
    add = runner.run(["nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
                      "con-name", "LabNet", "ssid", "LabNet",
                      "connection.autoconnect", "no",
                      "connection.autoconnect-priority", "0",
                      "802-11-wireless-security.key-mgmt", "wpa-psk"], 5.0)
    uid = add.stdout.split("(")[1].split(")")[0]
    pw = tmp_path / "pw"
    pw.write_text("802-11-wireless-security.psk:wrong\n")
    up = runner.run(["nmcli", "connection", "up", uid, "passwd-file", str(pw)], 5.0)
    assert up.returncode == 4 and "Secrets" in up.stderr
    scenarios.apply(paths, "disconnected")
    add2 = runner.run(["nmcli", "connection", "add", "type", "wifi", "ifname", "wlan0",
                       "con-name", "Open", "ssid", "Open",
                       "connection.autoconnect", "no",
                       "connection.autoconnect-priority", "0"], 5.0)
    uid2 = add2.stdout.split("(")[1].split(")")[0]
    up2 = runner.run(["nmcli", "connection", "up", uid2], 5.0)
    assert up2.returncode == 4 and "No suitable" in up2.stderr
    assert labnet not in (uid, uid2)


def test_the_labs_network_page_changes_a_stored_password(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    svc = ControllerService(system=build_lab_system(paths), paths=paths)
    joined, = svc.network_view()["stored"]
    assert (joined["name"], joined["password"], joined["user"]) == ("LabNet", "system", "")
    changed = svc.network_password(joined["uuid"], "a new password")
    assert changed.ok, changed.summary
    assert "a new password" not in "".join(p.read_text() for p in (tmp_path / "state").rglob("*") if p.is_file())


_NM_READS = (["-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"],
             ["-t", "-f", "UUID,NAME,TYPE,DEVICE", "connection", "show", "--active"],
             ["-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list"],
             ["-g", "802-11-wireless.ssid", "connection", "show", "LabNet"],
             ["-g", "DHCP4.OPTION", "device", "show", "wlan0"],
             ["-g", "connection.interface-name", "connection", "show", "lhpc-ap"],
             ["-g", "connection.interface-name,ipv4.method,ipv4.addresses", "connection", "show", "lhpc-ap"],
             ["-t", "-f", "GENERAL.DEVICE,GENERAL.STATE,GENERAL.CONNECTION,WIFI-PROPERTIES.AP", "device", "show"])
_NM_ADD_COFFEESHOP = ["connection", "add", "type", "wifi", "ifname", "wlan0", "con-name", "CoffeeShop",
                      "ssid", "CoffeeShop", "connection.autoconnect", "no", "connection.autoconnect-priority", "0",
                      "802-11-wireless-security.key-mgmt", "wpa-psk"]


def _nm_profile_names(runner) -> list:
    out = runner.run(["nmcli", "-t", "-f", "UUID,NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"], 5.0)
    return [row.split(":")[1] for row in out.stdout.splitlines()]


def test_nmcli_sim_reads_never_write_its_state(tmp_path, monkeypatch):
    # The reads the Network panel makes answer from the scenario's seed and leave the lab state as it was; the first
    # verb that changes something writes the seed with that change.
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    store = paths.under("state", "testlab", "nm.json")
    outs = [runner.run(["nmcli", *argv], 5.0) for argv in _NM_READS]
    address = runner.run(["ip", "-4", "-o", "addr", "show"], 5.0).stdout
    assert [o.returncode for o in outs] == [0] * len(_NM_READS)
    assert "lhpc-ap:802-11-wireless:yes:0" in outs[0].stdout and "LabNet" in outs[1].stdout
    assert outs[2].stdout.splitlines()[0] == "LabNet:87:WPA2" and outs[3].stdout == "LabNet\n"
    assert "inet 192.168.87.42/24 " in address and "domain_name = lab.lan" in outs[4].stdout
    assert outs[5].stdout == "wlan0\n" and outs[6].stdout == "wlan0\nshared\n10.42.0.1/24\n"
    assert outs[7].stdout.splitlines()[2] == "GENERAL.CONNECTION:LabNet"
    assert not store.exists()
    assert runner.run(["nmcli", *_NM_ADD_COFFEESHOP], 5.0).returncode == 0
    saved = json.loads(store.read_text())
    assert [p["name"] for p in saved["profiles"]] == ["lhpc-ap", "LabNet", "CoffeeShop"]


def test_the_labs_network_panel_names_only_the_labs_devices(tmp_path, monkeypatch):
    # Not the cable, Wi-Fi and VPN of the computer the lab runs on.
    paths = make_lab_root(tmp_path, monkeypatch)
    svc = ControllerService(system=build_lab_system(paths), paths=paths)
    view = svc.network_view()
    assert [(d["device"], d["address"], d["link"]) for d in view["devices"]] == [("eth0", "", "0"),
                                                                              ("wlan0", "192.168.87.42/24", "1")]
    assert (view["card"], view["can"], view["home"]) == ("wlan0", "ok", True)


def test_nmcli_sim_a_scenario_switch_back_drops_a_join(tmp_path, monkeypatch):
    # Each scenario apply stamps the record with the boot clock and the simulator keys its seed on that stamp. The
    # test needs two applies of one scenario to be distinct, not real time, and the boot clock has no System seam:
    # a counter stands in for scenarios._boottime (same signature: no arguments, a float).
    ticks = iter(range(1, 1000))
    monkeypatch.setattr(scenarios, "_boottime", lambda: float(next(ticks)))
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    scenarios.apply(paths, "healthy")
    assert runner.run(["nmcli", *_NM_ADD_COFFEESHOP], 5.0).returncode == 0
    assert _nm_profile_names(runner) == ["lhpc-ap", "LabNet", "CoffeeShop"]
    scenarios.apply(paths, "wrong-password")
    assert _nm_profile_names(runner) == ["lhpc-ap"]
    scenarios.apply(paths, "healthy")
    assert _nm_profile_names(runner) == ["lhpc-ap", "LabNet"]


def test_busctl_and_systemctl_sim(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    can = runner.run(["busctl", "--timeout=5", "call", "org.freedesktop.login1",
                      "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
                      "CanReboot"], 8.0)
    assert can.returncode == 0 and can.stdout.strip() == 's "yes"'
    # user-unit state transitions and reads back
    assert runner.run(["systemctl", "--user", "is-active", "lhpc-web.service"],
                      5.0).returncode == 3
    en = runner.run(["systemctl", "--user", "enable", "--now", "lhpc-web.service"], 5.0)
    assert en.returncode == 0
    assert runner.run(["systemctl", "--user", "is-active", "lhpc-web.service"],
                      5.0).returncode == 0
    show = runner.run(["systemctl", "--user", "show", "lhpc-web.service",
                       "--property", "ActiveState,SubState,LoadState,UnitFileState"],
                      5.0)
    assert "ActiveState=active" in show.stdout and "UnitFileState=enabled" in show.stdout
    # system scope: honest "no such unit" + mutations refused
    sys_show = runner.run(["systemctl", "show", "loraham-daemon@433.service",
                           "--property", "ActiveState,SubState,LoadState,UnitFileState"],
                          5.0)
    assert "LoadState=not-found" in sys_show.stdout
    assert runner.run(["systemctl", "start", "sshd"], 5.0).returncode == 1


def test_systemctl_sim_loads_a_user_unit_from_the_user_unit_folder(tmp_path, monkeypatch):
    runner = build_lab_system(make_lab_root(tmp_path, monkeypatch)).runner
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    show = ["systemctl", "--user", "show", "-p", "FragmentPath", "-p", "DropInPaths", "lhpc-web.service"]
    assert runner.run(show, 5.0).stdout == "FragmentPath=\nDropInPaths=\n"
    unit = tmp_path / "home" / ".config" / "systemd" / "user" / "lhpc-web.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n")
    assert runner.run(show, 5.0).stdout == f"FragmentPath={unit}\nDropInPaths=\n"


def test_systemctl_sim_enables_the_nginx_restart_watcher_without_nginx(tmp_path, monkeypatch):
    # No rendered nginx config: starting nginx would fail; the watcher is only a unit state.
    runner = build_lab_system(make_lab_root(tmp_path, monkeypatch)).runner
    en = runner.run(["systemctl", "--user", "enable", "--now", "lhpc-nginx-restart.path"], 5.0)
    assert en.returncode == 0, en.stderr
    assert runner.run(["systemctl", "--user", "is-active", "lhpc-nginx-restart.path"], 5.0).returncode == 0
    assert runner.run(["systemctl", "--user", "start", "lhpc-nginx.service"], 5.0).returncode == 1


def test_power_auth_scenario_flag(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    runner = build_lab_system(paths).runner
    scenarios.apply(paths, "healthy")
    st = json.loads((tmp_path / "state" / "testlab" / "scenario.json").read_text())
    st["flags"]["power_auth"] = "no"
    (tmp_path / "state" / "testlab" / "scenario.json").write_text(json.dumps(st))
    can = runner.run(["busctl", "call", "org.freedesktop.login1",
                      "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
                      "CanPowerOff"], 8.0)
    assert can.stdout.strip() == 's "no"'


# --- scenarios / LabFs ------------------------------------------------------------------


def test_scenarios_apply_load_and_auto_revert(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    with pytest.raises(KeyError):
        scenarios.apply(paths, "bogus")
    scenarios.apply(paths, "degraded")
    assert scenarios.effective_state(paths)["radio_868"] == "FAILED"
    # recovery reverts to healthy once auto_revert_s elapsed
    scenarios.apply(paths, "recovery")
    rec = json.loads((tmp_path / "state" / "testlab" / "scenario.json").read_text())
    rec["applied_boottime"] = 0.0                      # long ago
    (tmp_path / "state" / "testlab" / "scenario.json").write_text(json.dumps(rec))
    eff = scenarios.effective_state(paths)
    assert eff["wifi"] == "connected" and "reverted" in eff["_name"]
    # malformed file falls back healthy, never raises
    (tmp_path / "state" / "testlab" / "scenario.json").write_text("{broken")
    assert scenarios.effective_state(paths)["_name"] == "healthy"


def test_labfs_overlay_missing_present_and_uptime(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    fs = build_lab_system(paths).fs
    scenarios.apply(paths, "hardware-missing")
    assert fs.exists("/usr/include/lgpio.h") is False
    assert fs.exists("/usr/bin/nmcli") is True         # forced-present tool probe
    supervisor.advance_boot(paths, reason="test")
    up = float(fs.read_text("/proc/uptime", 64).split()[0])
    assert 0.0 <= up < 60.0                            # simulated epoch, just reset


def test_labfs_has_every_filesystem_probe_and_the_simulated_groups_exist(tmp_path, monkeypatch):
    # LabFs wraps the product's FileSystem: a probe it lacks fails only in the lab (a binary stack install there
    # once ended on a missing group_exists). The simulated hardware's spi/gpio groups exist even where the host has
    # none; any other group is the host's answer. The completeness check reads LabFs's own methods: a probe it
    # gained by inheritance or a mixin would also fail it (LabFs is a plain wrapper today).
    probes = {n for n in vars(FileSystem) if not n.startswith("_")}     # the protocol's methods, not Python's names
    assert {"exists", "group_exists"} <= probes
    assert probes - set(vars(LabFs)) == set()
    fs = LabFs(FakeSystem(absent_group_names=frozenset({"spi", "gpio", "plugdev"})),
               make_lab_root(tmp_path, monkeypatch))
    assert tuple(fs.group_exists(g) for g in ("spi", "gpio", "dialout", "plugdev")) == (True, True, True, False)


def test_lab_service_start_gate_finds_no_missing_group_for_meshtastic(tmp_path, monkeypatch):
    # The path the testlab run failed on: a lab service's start gate asks the lab filesystem whether the
    # component's groups exist (lifecycle present_groups -> LabFs.group_exists). The sibling differs only in the
    # effective groups: with the lab's spi/gpio not effective, the gate names them. The lab's filesystem wraps an
    # injected FakeSystem without spi/gpio, so the lab alone supplies them, whatever groups the host has.
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    svc = ControllerService(paths=paths)
    comp = next(c for st in svc.stacks() if st.id == "meshtastic" for c in st.components if c.id == "meshtastic")
    lc = svc._lifecycle()
    assert isinstance(lc.system.fs, LabFs)
    monkeypatch.setattr(lc.system, "fs", LabFs(FakeSystem(absent_group_names=frozenset({"spi", "gpio"})), paths))
    assert [r.groups for r in lc.missing_requirements(comp) if r.groups] == []
    monkeypatch.setattr(lc.system.fs, "effective_groups", frozenset)        # the lab's groups not effective
    assert [r.groups for r in lc.missing_requirements(comp) if r.groups] == [("spi", "gpio")]


# --- spawn guard / boot identity ----------------------------------------------------------


@pytest.mark.wallclock("no clock runs: the literal is the production power-trigger argv the guard reads")
def test_spawn_guard_power_deny_and_passthrough(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    seen = []

    def real(argv, log_path, cwd=None, env=None):
        seen.append(list(argv))
        return 4242
    guarded = provider.build(paths).wrap_spawn(real)
    trigger = ["sh", "-c", "sleep 1.5; exec timeout -k 5s 90s systemctl --no-block "
                           "reboot"]
    assert guarded(trigger, tmp_path / "logs" / "t.log") == 4242
    assert seen[-1][-2:] == ["--kind", "reboot"] and "_power" in seen[-1]
    assert guarded(["sudo", "rm", "-rf", "/"], tmp_path / "logs" / "t.log") is None
    assert guarded(["socat", "-V"], tmp_path / "logs" / "t.log") == 4242
    assert seen[-1] == ["socat", "-V"]


def test_advance_boot_changes_identity_and_uptime(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    b1 = supervisor.ensure_boot_identity(paths)
    b2 = supervisor.advance_boot(paths)
    assert b1 and b2 and b1 != b2
    assert supervisor.sim_uptime(paths) < 60.0


# --- web surface ------------------------------------------------------------------------


def _web(tmp_path, monkeypatch, lab=True):
    # The panel + banner are added by the LAB launcher (labweb) onto a real lhpc app —
    # lhpc's own app.py has no testlab code. The /testlab blueprint constructs its own
    # ControllerService, which enters lab mode via the provider env when the root is a
    # lab root.
    from lhpc_testlab.labweb import build_app
    if lab:
        make_lab_root(tmp_path, monkeypatch)
        monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    else:
        monkeypatch.delenv("LHPC_TESTLAB", raising=False)
        (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    return build_app().test_client(), None


def test_web_testlab_404_when_off_and_banner_when_on(short_tmp_path, monkeypatch, lab_banner):
    c, _svc = _web(short_tmp_path, monkeypatch, lab=False)
    assert c.get("/testlab").status_code == 404
    with c.session_transaction() as sess:          # a VALID token, so the request gets past
        sess["_csrf"] = "t"                       # CSRF and actually reaches the lab-off gate
    assert c.post("/testlab/reset", data={"_csrf": "t"}).status_code == 404
    body = c.get("/").get_data(as_text=True)
    assert not lab_banner.search(body)
    c2, _svc2 = _web(short_tmp_path / "lab", monkeypatch, lab=True)
    body2 = c2.get("/").get_data(as_text=True)
    assert lab_banner.search(body2), "the lab overlay's banner is missing from a lab page"
    page = c2.get("/testlab").get_data(as_text=True)
    # The panel's forms post to the two lab ops the round-trip below and the CLI drive.
    assert re.search(r'<form[^>]*action="/testlab/scenario"', page)
    assert re.search(r'<form[^>]*action="/testlab/inject"', page)


def test_web_testlab_actions_csrf_and_scenario_switch(tmp_path, monkeypatch):
    c, _svc = _web(tmp_path, monkeypatch, lab=True)
    # missing CSRF refused
    assert c.post("/testlab/scenario", data={"name": "degraded"}).status_code == 400
    page = c.get("/testlab").get_data(as_text=True)
    tok = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    r = c.post("/testlab/scenario", data={"_csrf": tok, "name": "degraded"},
               follow_redirects=False)
    assert r.status_code == 303 or r.status_code == 302
    assert scenarios.effective_state(Paths(runtime_root=tmp_path))["radio_868"] \
        == "FAILED"
    # unknown op 404s even with the token
    assert c.post("/testlab/bogus", data={"_csrf": tok}).status_code == 404


# --- {multiarch} require token ------------------------------------------------------------


# --- fake daemon protocol conformance ----------------------------------------------------


def _spawn_fake_daemon(tmp_path, sockdir, procs, band="433", radio="READY", air=(), rid="", extra=(), wait_s=5, flags=None):
    sockdir.mkdir(exist_ok=True)
    root = tmp_path / "droot"
    (root / "state" / "testlab" / "rx-queue" / band).mkdir(parents=True, exist_ok=True)
    scenario = {"name": "t", "applied_boottime": 0, "auto_revert_s": None,
                "flags": {f"radio_{band}": radio, **(flags or {})}}
    if air:                                  # absent, not empty: the pre-air scenario format
        scenario["air"] = list(air)
    (root / "state" / "testlab" / "scenario.json").write_text(json.dumps(scenario))
    env = dict(os.environ, LORAHAM_SOCKET_DIR=str(sockdir),
               LORAHAM_RUNTIME_DIR=str(root / "state" / "loraham"))
    from lhpc_testlab import data_path
    script = str(data_path("loraham-daemon-fake", "loraham_daemon", "loraham_daemon"))
    proc = subprocess.Popen([sys.executable, script, "--radio", band, *(["--id", rid] if rid else []), *extra], env=env)
    procs.append(proc)                       # owned by the fake_daemon fixture from here on
    conf = sockdir / (f"loraconf-{rid}.sock" if rid else f"loraconf{band}.sock")    # stage L5: the radio's socket
    # Ready = a connect succeeds (rule C3): the fake binds the socket file before it listens.
    deadline = time.monotonic() + wait_s  # wallclock: a real fake daemon's start, bounded
    while not _accepts(conf) and time.monotonic() < deadline:  # wallclock: a real fake daemon's start, bounded
        time.sleep(0.05)  # wallclock: a real fake daemon's start, bounded
    if not _accepts(conf):
        _stop(proc)
        raise AssertionError("fake daemon did not open its socket")
    return sockdir, root


def _accepts(path) -> bool:
    """A connect to the unix socket at `path` succeeds (the connection is closed at once)."""
    import socket as _s
    c = _s.socket(_s.AF_UNIX)
    try:
        c.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        c.close()


def _stop(proc):
    """Stop and reap a spawned fake daemon: SIGTERM, then SIGKILL when it is still there after 5 s."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.fixture
def fake_daemon(tmp_path, short_tmp_path):
    """`fake_daemon(**kw)` spawns the fake daemon (_spawn_fake_daemon) and owns it: the finalizer stops and reaps
    every one the test started, also when the test or the spawn's own socket wait failed, and fails the teardown
    naming any that survived. Its sockets sit under `short_tmp_path` (rule C9), its state under `tmp_path`."""
    procs = []

    def spawn(**kw):
        return _spawn_fake_daemon(tmp_path, short_tmp_path / "socks", procs, **kw)
    spawn.procs = procs
    yield spawn
    for proc in procs:
        _stop(proc)
    assert [p.pid for p in procs if p.poll() is None] == [], "a fake daemon survived its test"


@pytest.mark.slow
def test_a_fake_daemon_that_never_opens_its_socket_is_stopped_and_reaped(fake_daemon, tmp_path, monkeypatch):
    """The leak of 2026-11-07: a fake that never served its socket (an older fake, without --id) failed the spawn's
    wait before the test held it, and kept running. This one also blocks SIGTERM, so the stop must kill it. It
    inherits that from the test process: a stand-in that set it itself could meet the SIGTERM before it did. A
    SIGTERM meant for the test process itself waits until the block ends."""
    import lhpc_testlab
    silent = tmp_path / "silent"
    silent.write_text("import signal\nsignal.pause()\n")
    monkeypatch.setattr(lhpc_testlab, "data_path", lambda *parts: silent)
    was = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        with pytest.raises(AssertionError, match=r"^fake daemon did not open its socket$"):
            fake_daemon(rid="r1", wait_s=0.5)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, was)
    [proc] = fake_daemon.procs
    assert proc.returncode == -signal.SIGKILL


# A HANG GUARD only, never a pacing: every positive wait below is a blocking read of the fake daemon's own reply or
# frame, so it returns as soon as the fake has written it. The fake runs in its own process (a 0.5 s select loop), and
# under two parallel -n auto suites it can go unscheduled for seconds; the old 5 s / 8 s bounds read that as a failure.
FAKE_HANG_S = 60


def _conf(sockdir, band, cmd: bytes) -> str:
    import socket as _s
    c = _s.socket(_s.AF_UNIX)
    c.settimeout(FAKE_HANG_S)
    c.connect(str(sockdir / f"loraconf{band}.sock"))
    c.sendall(cmd + b"\n")
    try:
        out = c.recv(4096).decode()
    except TimeoutError:
        pytest.fail(f"the fake daemon sent no reply to {cmd!r} within {FAKE_HANG_S} s (hang guard)")
    finally:
        c.close()
    return out


def test_fake_daemon_conf_lines_satisfy_daemon_control(fake_daemon, tmp_path):
    """Every GET reply is one line of non-empty KEY=VALUE tokens (lhpc's _query fails
    closed on bare/duplicate tokens); SET grammar answers OK/ERR per the v112 daemon."""
    sockdir, _root = fake_daemon()
    for cmd, prefix in ((b"GET STATUS", "STATUS"), (b"GET STATS", "STATS"),
                        (b"GET CHANNEL", "CHANNEL"), (b"GET RADIO", "RADIO")):
        line = _conf(sockdir, "433", cmd)
        assert line.endswith("\n") and line.count("\n") == 1
        head, *tokens = line.strip().split(" ")
        assert head == prefix and tokens
        keys = [t.split("=")[0] for t in tokens]
        assert all("=" in t and t.split("=", 1)[1] != "" for t in tokens), tokens
        assert len(keys) == len(set(keys))                 # no duplicates
    assert "RADIO=READY" in _conf(sockdir, "433", b"GET STATUS")
    assert _conf(sockdir, "433", b"SET TXRESULT=1") == "OK\n"
    assert "TXRESULT=1" in _conf(sockdir, "433", b"GET STATUS")
    assert _conf(sockdir, "433", b"SET TXRESULT=9") == "ERR INVALID\n"
    assert _conf(sockdir, "433", b"SET NOPE=1") == "ERR UNKNOWN\n"
    assert _conf(sockdir, "433", b"SET MODE=") == "ERR MALFORMED\n"
    assert _conf(sockdir, "433",
                 b"SET MODE=LORA FREQ=433.775 SF=12 BW=125") == "OK\n"
    assert "MODE=LORA" in _conf(sockdir, "433", b"GET CHANNEL")
    assert _conf(sockdir, "433", b"SET CADRSSI=-90") == "OK\n"
    assert _conf(sockdir, "433", b"SET CADWAIT=10") == "ERR INVALID\n"


# The daemon's GET RADIO for the 868 band before any SET: its boot values (daemon_band.cpp rf_defaults_868), which are
# also the Meshtastic bridge v0.1.3's LongFast EU_868 plan at 10 dBm.
RADIO_868_BOOT = ("RADIO RADIO=READY MODE=LORA FREQ=869.525 SF=11 BW=250.0 CR=5 PREAMBLE=16 SYNC=0x2B CRC=1 LDRO=AUTO "
                  "POWER=10\n")


def test_fake_daemon_get_radio_is_the_daemons_reply(fake_daemon, tmp_path):
    """GET RADIO is the daemon's line (conf-protocol.md): its eleven fields in order (lhpc's own parser's), the band's
    boot values, then what a SET left in the daemon's formats; a MODE token lands on the boot values again; FSK
    reports the LoRa keys as "-". GET STATUS's FREQ/SF/POWER are what a client set, "-" until one does."""
    from lhpc.core.daemon_control import _RADIO_FIELDS, parse_conf_reply
    sockdir, _root = fake_daemon(band="868")
    assert _conf(sockdir, "868", b"GET RADIO") == RADIO_868_BOOT
    assert tuple(parse_conf_reply(RADIO_868_BOOT.encode(), "RADIO")) == _RADIO_FIELDS
    assert _conf(sockdir, "868", b"GET STATUS").endswith(" FREQ=- SF=- POWER=-\n")
    assert _conf(sockdir, "868", b"SET MODE=LORA FREQ=869.525 SF=11 BW=250 CR=5 SYNC=0x2B PREAMBLE=16 CRC=1 LDRO=AUTO "
                                 b"POWER=10") == "OK\n"                       # the bridge's SET
    assert _conf(sockdir, "868", b"GET RADIO") == RADIO_868_BOOT
    assert _conf(sockdir, "868", b"GET STATUS").endswith(" FREQ=869.525 SF=11 POWER=10\n")
    assert _conf(sockdir, "868", b"SET SF=12 BW=125 SYNC=18 LDRO=1 POWER=7") == "OK\n"
    assert _conf(sockdir, "868", b"GET RADIO") == (
        "RADIO RADIO=READY MODE=LORA FREQ=869.525 SF=12 BW=125.0 CR=5 PREAMBLE=16 SYNC=0x12 CRC=1 LDRO=1 POWER=7\n")
    assert _conf(sockdir, "868", b"SET MODE=LORA") == "OK\n"
    assert _conf(sockdir, "868", b"GET RADIO") == RADIO_868_BOOT
    assert _conf(sockdir, "868", b"SET MODE=FSK") == "OK\n"
    assert _conf(sockdir, "868", b"GET RADIO") == (
        "RADIO RADIO=READY MODE=FSK FREQ=869.525 SF=- BW=- CR=- PREAMBLE=- SYNC=- CRC=- LDRO=- POWER=10\n")


def test_fake_daemon_serves_its_radios_sockets_with_an_id(fake_daemon, tmp_path):
    """Stage L5 (0.14.0, REL14-D26): started as lhpc starts a radio's daemon (`--radio 433 --id r1`), the fake
    serves that radio's three sockets and names itself in STATUS (ID=r1 BOUND=-, the real daemon's contract),
    which lhpc's start waits for; without --id it keeps the 0.13.x band names (the other cases here)."""
    import socket as _s
    sockdir, _root = fake_daemon(rid="r1")
    assert sorted(p.name for p in sockdir.iterdir()) == ["lora-r1.sock", "loraconf-r1.sock", "loraf-r1.sock"]
    c = _s.socket(_s.AF_UNIX)
    c.settimeout(FAKE_HANG_S)
    c.connect(str(sockdir / "loraconf-r1.sock"))
    c.sendall(b"GET STATUS\n")
    line = c.recv(4096).decode()
    c.close()
    head, *tokens = line.split()
    assert (head, tokens[:3]) == ("STATUS", ["ID=r1", "BOUND=-", "RADIO=READY"]), line
    assert len({t.split("=")[0] for t in tokens}) == len(tokens)          # no duplicate keys


def test_fake_daemon_exits_when_its_rf_log_cannot_be_opened(tmp_path):
    """LEG-D32: as the real daemon, the fake opens `--rflog-path` at init and exits 1 naming it when it cannot (its
    directory is missing), so the acceptance lane sees a start that did not create logs/<rid>/."""
    from lhpc_testlab import data_path
    script = str(data_path("loraham-daemon-fake", "loraham_daemon", "loraham_daemon"))
    path = tmp_path / "logs" / "r1" / "rf-daemon.log"
    out = subprocess.run([sys.executable, script, "--radio", "433", "--id", "r1", "--rflog-path", str(path)],
                         capture_output=True, text=True, timeout=10, check=False,
                         env=dict(os.environ, LORAHAM_SOCKET_DIR=str(tmp_path)))
    assert out.returncode == 1
    assert out.stderr.strip() == f"cannot open RF log {path}: No such file or directory"


def test_fake_daemon_opens_its_rf_log_and_serves(fake_daemon, tmp_path):
    path = tmp_path / "logs" / "r1" / "rf-daemon.log"
    path.parent.mkdir(parents=True)
    fake_daemon(rid="r1", extra=("--rflog-path", str(path)))
    assert path.is_file()                                  # opened (created) at init, before serving


@pytest.mark.parametrize("rid", ["r0", "r100", "R1", "r01", "x", "r1/..", "", "r\u0661", "r1\u0662", "r1\n"])
def test_fake_daemon_refuses_an_id_that_is_no_radio_id(tmp_path, rid):
    from lhpc_testlab import data_path
    script = str(data_path("loraham-daemon-fake", "loraham_daemon", "loraham_daemon"))
    out = subprocess.run([sys.executable, script, "--radio", "433", "--id", rid], capture_output=True, text=True,
                         timeout=10, check=False, env=dict(os.environ, LORAHAM_SOCKET_DIR=str(tmp_path)))
    assert out.returncode == 2 and "is not r1..r99" in out.stderr and list(tmp_path.iterdir()) == []


def _frame_of(sock, what):
    """A frame the fake daemon must send (a positive wait): `_frame` under the hang guard, with a clear failure."""
    sock.settimeout(FAKE_HANG_S)
    try:
        return _frame(sock)
    except TimeoutError:
        pytest.fail(f"the fake daemon sent no {what} within {FAKE_HANG_S} s (hang guard)")


def _frame(sock):
    """Read exactly ONE length-prefixed frame: kind byte, 2-byte length, then the body.

    A unix SOCK_STREAM may split or coalesce writes, so a bare `recv(n)` can return half a
    frame or two at once. Every assertion below indexes into a whole frame, so read one.
    """
    import struct as _st
    head = b""
    while len(head) < 3:
        chunk = sock.recv(3 - len(head))
        assert chunk, "socket closed mid-frame"
        head += chunk
    body = b""
    want = _st.unpack("<H", head[1:3])[0]
    while len(body) < want:
        chunk = sock.recv(want - len(body))
        assert chunk, "socket closed mid-frame"
        body += chunk
    return head + body


def _queue_rx(root, band, name, rec, paused=None):
    """Queue one RX record for the fake daemon, whole or not at all. The fake polls rx-queue/<band> while a data
    client is connected and unlinks a *.json it cannot parse (exactly once, even a malformed one), so an in-place
    write_text, which creates the leaf empty and fills it after, can be read empty and its frame is lost (the 60 s
    hang guard of 2026-11-09). The record goes to a dot-tmp leaf the fake ignores (not *.json) and is renamed.
    `paused()` runs while the leaf exists and its content is not yet written: the deterministic test's hook."""
    qdir = root / "state" / "testlab" / "rx-queue" / band
    tmp = qdir / f".{name}.tmp"
    with open(tmp, "w") as fh:
        if paused:
            paused()
        fh.write(json.dumps(rec))
    os.replace(tmp, qdir / name)


def test_fake_daemon_framed_tx_result_and_rx_injection(fake_daemon, tmp_path):
    """Framed 0x02 TX -> TX_RESULT 0x04 (status/flags/seq, only after SET TXRESULT=1),
    TXOK visible in GET STATS; queued RX arrives as one 0x01 frame with the 4-byte
    metadata header and the 3C FF 01 TNC2 payload; TX is captured to tx.jsonl."""
    import socket as _s
    import struct as _st
    sockdir, root = fake_daemon()
    f = _s.socket(_s.AF_UNIX)
    f.settimeout(FAKE_HANG_S)
    f.connect(str(sockdir / "lora433f.sock"))
    _conf(sockdir, "433", b"SET TXRESULT=1")
    f.sendall(b"\x02" + _st.pack("<H", 5) + b"hello")
    resp = _frame_of(f, "TX_RESULT frame")
    assert resp[0] == 0x04 and _st.unpack("<H", resp[1:3])[0] == 4
    status, flags, seq = _st.unpack("<BBH", resp[3:7])
    assert status == 0 and flags & 0x01 and seq == 1
    assert "TXOK=1" in _conf(sockdir, "433", b"GET STATS")
    _queue_rx(root, "433", "0001.json", {"preset": "aprs-position"})
    rx = _frame_of(f, "RX frame for the queued file")
    assert rx[0] == 0x01
    ln = _st.unpack("<H", rx[1:3])[0]
    rssi, snr = _st.unpack("<hh", rx[3:7])
    assert rssi == -9500 and snr == 800
    assert rx[7:10] == b"\x3c\xff\x01"
    assert b"DL0LAB-9>APDR16" in rx[10:3 + ln]
    assert not list((root / "state" / "testlab" / "rx-queue" / "433").glob("*"))
    tx = (root / "state" / "testlab" / "tx.jsonl").read_text()
    assert '"result": "OK"' in tx and '"band": "433"' in tx


@pytest.mark.wallclock("the fake daemon re-reads its scenario at most every 0.8 s: the re-arm wait, bounded 5 s")
def test_fake_daemon_txbusy_refuses_before_the_air_and_txcadtimeout_flags_the_ok(fake_daemon, tmp_path):
    """Scenario txbusy_<band> = N: the next N framed TXs answer CHANNEL_BUSY (status 2, captured as such), then OK;
    every result has its own, next sequence (a receiver drops one whose sequence does not advance as late);
    txcadtimeout_<band>: that OK carries 0x05. Another band's count is not this one's. A changed txbusy value arms
    the count again (re-read at most every 0.8 s); txcadtimeout off: 0x01 again."""
    import socket as _s
    import struct as _st
    sockdir, root = fake_daemon(flags={"txbusy_433": 2, "txbusy_868": 5, "txcadtimeout_433": True})
    f = _s.socket(_s.AF_UNIX)
    f.settimeout(FAKE_HANG_S)
    f.connect(str(sockdir / "lora433f.sock"))
    _conf(sockdir, "433", b"SET TXRESULT=1")

    def tx():
        f.sendall(b"\x02" + _st.pack("<H", 5) + b"hello")
        return _st.unpack("<BBH", _frame_of(f, "TX_RESULT frame")[3:7])
    assert [tx() for _ in range(3)] == [(2, 0x01, 1), (2, 0x01, 2), (0, 0x05, 3)]
    scn = root / "state" / "testlab" / "scenario.json"
    rec = json.loads(scn.read_text())
    rec["flags"].update(txbusy_433=1, txcadtimeout_433=False)
    scn.write_text(json.dumps(rec))
    deadline = time.monotonic() + 5          # the fake's scenario re-read (0.8 s), bounded
    while (r := tx())[0] == 0:
        assert time.monotonic() < deadline, "the changed txbusy never armed again"
    assert r[0] == 2 and tx() == (0, 0x01, r[2] + 1)
    results = [json.loads(line)["result"] for line in (root / "state" / "testlab" / "tx.jsonl").read_text().splitlines()]
    assert results[:3] == ["CHANNEL_BUSY", "CHANNEL_BUSY", "OK"] and results[-2:] == ["CHANNEL_BUSY", "OK"]


@pytest.mark.wallclock("waits for the fake's capture of a raw TX (no reply on the raw socket), bounded")
def test_fake_daemon_txbusy_is_per_band_and_framed_only(fake_daemon, tmp_path):
    """txbusy_868 armed: the 433 fake's framed TX stays OK with flags 0x01; on 868 a raw TX does not take the
    count (no TX_RESULT there to say so) and the next framed TX is refused CHANNEL_BUSY, then OK."""
    import socket as _s
    import struct as _st
    flags = {"txbusy_868": 1}
    sockdir, root = fake_daemon(band="433", flags=flags)
    fake_daemon(band="868", flags=flags)

    def framed(band):
        f = _s.socket(_s.AF_UNIX)
        f.settimeout(FAKE_HANG_S)
        f.connect(str(sockdir / f"lora{band}f.sock"))
        _conf(sockdir, band, b"SET TXRESULT=1")
        return f

    def tx(f):
        f.sendall(b"\x02" + _st.pack("<H", 5) + b"hello")
        return _st.unpack("<BBH", _frame_of(f, "TX_RESULT frame")[3:7])
    assert tx(framed("433")) == (0, 0x01, 1)
    raw = _s.socket(_s.AF_UNIX)
    raw.connect(str(sockdir / "lora868.sock"))
    raw.sendall(b"raw-1")
    tx_log = root / "state" / "testlab" / "tx.jsonl"
    deadline = time.monotonic() + FAKE_HANG_S
    while '"text": "raw-1"' not in (tx_log.read_text() if tx_log.exists() else ""):
        assert time.monotonic() < deadline, "the raw TX was never captured"
    f868 = framed("868")
    assert [tx(f868), tx(f868)] == [(2, 0x01, 1), (0, 0x01, 2)]           # the raw TX took no result sequence
    by_text = [(r["band"], r["text"], r["result"]) for r in map(json.loads, tx_log.read_text().splitlines())]
    assert by_text == [("433", "hello", "OK"), ("868", "raw-1", "OK"), ("868", "hello", "CHANNEL_BUSY"),
                       ("868", "hello", "OK")]


@pytest.mark.slow
def test_a_queued_rx_record_is_never_read_half_written(fake_daemon, tmp_path):
    """The writer's unsafe moment, forced: while 0001's write is paused after its leaf exists, a sentinel 0000 is
    queued and its frame read, so the fake has listed the directory with the paused write in it. 0001's frame must
    still arrive, before the frame of 0002 queued after it (in name order, nothing waits on time). An in-place write
    leaves an empty 0001.json at that moment, which the fake unlinks: the next frame is then 0002's."""
    import socket as _s
    sockdir, root = fake_daemon()
    f = _s.socket(_s.AF_UNIX)
    f.settimeout(FAKE_HANG_S)
    f.connect(str(sockdir / "lora433f.sock"))
    f.sendall(b"\x09" + b"\x00\x00")              # its 0x03 reply proves the data client is accepted
    assert _frame_of(f, "0x03 reply")[0] == 0x03
    seen = []

    def paused():
        _queue_rx(root, "433", "0000.json", {"tnc2": "DL0LAB>APRS:sentinel-0000"})
        seen.append(_frame_of(f, "RX frame of the sentinel"))

    _queue_rx(root, "433", "0001.json", {"tnc2": "DL0LAB>APRS:record-0001"}, paused=paused)
    _queue_rx(root, "433", "0002.json", {"tnc2": "DL0LAB>APRS:record-0002"})
    seen.append(_frame_of(f, "the next RX frame"))
    assert [fr[10:] for fr in seen] == [b"DL0LAB>APRS:sentinel-0000", b"DL0LAB>APRS:record-0001"]


@pytest.mark.slow
@pytest.mark.parametrize("air", [("433",), ()])
def test_fake_daemon_air_carries_a_transmission_to_the_other_clients_only(fake_daemon, tmp_path, air):
    """The virtual air for two radio clients on one band: a TX from one arrives once, as
    RX, at the other — never back at the sender. Without "air" nothing is forwarded."""
    import socket as _s
    import struct as _st
    sockdir, _root = fake_daemon(air=air)
    a, b = _s.socket(_s.AF_UNIX), _s.socket(_s.AF_UNIX)
    for s in (a, b):
        s.settimeout(FAKE_HANG_S)
        s.connect(str(sockdir / "lora433f.sock"))
    b.sendall(b"\x09" + _st.pack("<H", 0))         # its 0x03 reply proves b is accepted
    assert _frame_of(b, "0x03 reply")[0] == 0x03
    a.sendall(b"\x02" + _st.pack("<H", 5) + b"hello")
    if air:
        rx = _frame_of(b, "forwarded RX frame")
        assert rx[0] == 0x01 and rx[7:] == b"hello"
    else:
        b.settimeout(2)                              # a NEGATIVE wait: its window is the assertion
        with pytest.raises(_s.timeout):
            _frame(b)
    a.settimeout(1)
    with pytest.raises(_s.timeout):                  # the sender hears nothing
        _frame(a)


def test_fake_daemon_radio_failed_refuses_tx(fake_daemon, tmp_path):
    import socket as _s
    import struct as _st
    sockdir, _root = fake_daemon(radio="FAILED")
    assert "RADIO=FAILED" in _conf(sockdir, "433", b"GET STATUS")
    assert _conf(sockdir, "433", b"GET RADIO") == (                          # answered in every health state
        "RADIO RADIO=FAILED MODE=LORA FREQ=433.9 SF=12 BW=125.0 CR=5 PREAMBLE=8 SYNC=0x12 CRC=1 LDRO=1 POWER=10\n")
    assert _conf(sockdir, "433", b"SET FREQ=433.775") == "ERR RADIO_NOT_READY\n"
    f = _s.socket(_s.AF_UNIX)
    f.settimeout(FAKE_HANG_S)
    f.connect(str(sockdir / "lora433f.sock"))
    _conf(sockdir, "433", b"SET TXRESULT=1")
    f.sendall(b"\x02" + _st.pack("<H", 2) + b"hi")
    resp = _frame_of(f, "TX_RESULT frame")
    assert resp[0] == 0x04 and resp[3] == 3                # RADIO_NOT_READY


# --- stale-process refusal, injection exclusivity, the power guard -----------------------


def test_stale_process_refuses_lab_surfaces(tmp_path, monkeypatch):
    """A service built BEFORE `testlab init` (lab context not latched) must
    refuse every lab surface even after the marker appears — its mutators would run
    against the real host while the UI claimed simulation."""
    monkeypatch.setenv("LHPC_TESTLAB", "1")
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    svc = ControllerService(paths=Paths(runtime_root=tmp_path))   # marker absent
    assert svc._ext is None
    (tmp_path / "state" / "testlab").mkdir(parents=True)
    (tmp_path / "state" / "testlab" / "enabled").write_text("lab\n")
    assert ops.is_active(svc) is False
    r = ops.reset(svc)
    assert not r.ok
    # A fresh process over the same root IS active, so the refusal above can only have been
    # the stale-process one, not "lab not active".
    fresh = ControllerService(paths=Paths(runtime_root=tmp_path))
    assert fresh._ext is not None and ops.is_active(fresh) is True


def test_explicit_injection_never_gets_the_overlay(tmp_path, monkeypatch):
    """system= OR manifest_path= injected -> NO lab defaults at all (a
    half-lab service — overlay manifest with a non-lab system — must be impossible)."""
    paths = make_lab_root(tmp_path, monkeypatch)
    overlay = manifest_overlay.overlay_path(paths)
    overlay.write_text("# lab overlay\n")
    svc = ControllerService(system=FakeSystem().system, paths=paths)
    assert svc._ext is None and svc._manifest_path is None
    other = tmp_path / "other-manifest.toml"
    other.write_text("# explicit\n")
    svc2 = ControllerService(manifest_path=other, paths=paths)
    assert svc2._ext is None and svc2._manifest_path == other


@pytest.mark.wallclock("no clock runs: the literals are power-trigger argvs the guard reads")
def test_power_trigger_guard_locked_to_production_argv():
    """The guard matches EXACTLY the argv lhpc.core.power composes —
    locked together via power_trigger_argv, no substring heuristics."""
    from lhpc.core.power import power_trigger_argv
    for kind in ("reboot", "poweroff"):
        assert rules.power_kind_in(power_trigger_argv(kind)) == kind
    assert rules.power_kind_in(["sh", "-c", "echo systemctl reboot manual"]) == ""
    assert rules.power_kind_in(["bash", "-c", "sleep 1.5; exec timeout -k 5s 90s "
                                              "systemctl --no-block reboot"]) == ""


# --- check honesty, reset cleanliness, reboot without a tombstone -------------------------


@pytest.fixture
def unrelated_pid():
    """A live process of this user that is NOT the lab's — what a stale pid file names after
    the pid was reused."""
    proc = subprocess.Popen(["sleep", "60"])  # wallclock: a real live process that is not the lab's
    yield proc
    proc.kill()
    proc.wait()


def test_nginx_ctl_never_signals_a_reused_pid(tmp_path, unrelated_pid):
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state" / "run").mkdir(parents=True)
    (tmp_path / "state" / "run" / "nginx.pid").write_text(f"{unrelated_pid.pid}\n")
    assert supervisor.nginx_ctl(paths, "stop") == (True, "stopped")
    assert unrelated_pid.poll() is None                  # not SIGQUIT/SIGTERM/SIGKILLed


def _spawned(proc, needle):
    """`proc`, an exec'd foreign binary (the nginx fakes: `sleep` under the name nginx), once its /proc cmdline
    carries `needle`, as the lab's matchers read it. Popen returns while the exec is still setting the argument
    area, and such a binary runs no code of ours to say it is done, so this polls the /proc state; the 10 s bound
    only guards a hang, and a child that never shows is killed. A Python child uses `_sleeper` instead."""
    deadline = time.monotonic() + 10  # wallclock: an exec'd foreign binary gives no exec-done notification; the poll ends on /proc state
    while not supervisor.pid_alive(proc.pid, needle) and time.monotonic() < deadline:  # wallclock: an exec'd foreign binary gives no exec-done notification; the poll ends on /proc state
        time.sleep(0.01)  # wallclock: an exec'd foreign binary gives no exec-done notification; the poll ends on /proc state
    if not supervisor.pid_alive(proc.pid, needle):
        proc.kill()
        proc.wait()
        pytest.fail(f"{needle!r} never showed in /proc (exit {proc.returncode})")
    return proc


def _sleeper(*argv_tail):
    """A Python sleeper carrying `argv_tail`, returned once it runs its own code: it writes one byte first, so its
    exec is done and /proc shows its argv (Popen returns while the exec is still setting the argument area). The
    byte ends the wait; the 10 s bound only guards a sleeper that hangs before it, which is killed and reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "import os, time; os.write(1, b'r'); time.sleep(60)",
                             *argv_tail], stdout=subprocess.PIPE)
    readable, _, _ = select.select([proc.stdout], [], [], 10)  # wallclock: hang guard only; the sleeper's byte ends the wait
    ran = proc.stdout.read(1) if readable else b""
    proc.stdout.close()
    if ran != b"r":
        proc.kill()
        proc.wait()
        pytest.fail(f"the sleeper did not run within 10 s (exit {proc.returncode})" if not readable
                    else f"the sleeper exited before it ran (exit {proc.returncode})")
    return proc


def _lab_nginx_pidfile(tmp_path, pid):
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state" / "run").mkdir(parents=True)
    (tmp_path / "state" / "run" / "nginx.pid").write_text(f"{pid}\n")
    return paths, str(paths.under("config", "nginx", "lhpc.conf"))


def test_a_reused_pid_naming_the_config_is_not_the_lab_nginx(tmp_path):
    """A reused pid whose command line merely contains the config path (an editor open on the
    file) is neither alive as the lab's nginx nor ever signalled by a stop or a reload."""
    conf = str(Paths(runtime_root=tmp_path).under("config", "nginx", "lhpc.conf"))
    proc = _sleeper(conf)
    try:
        paths, _ = _lab_nginx_pidfile(tmp_path, proc.pid)
        assert conf in Path(f"/proc/{proc.pid}/cmdline").read_text().replace("\0", " ")
        assert supervisor._nginx_alive(paths) is False
        assert supervisor.nginx_ctl(paths, "stop") == (True, "stopped")
        assert proc.poll() is None                       # never SIGQUIT/SIGTERM/SIGKILLed
    finally:
        proc.kill()
        proc.wait()


def test_an_unverifiable_lab_nginx_is_refused_not_reported_stopped(tmp_path):
    """A live nginx at the pid whose config path holds whitespace cannot be verified as the lab's
    master (the title is space-joined): it is never signalled, and a stop says so instead of
    "stopped"."""
    import shutil
    root = tmp_path / "lab root"
    fake = tmp_path / "bin" / "nginx"
    fake.parent.mkdir()
    fake.symlink_to(shutil.which("sleep"))
    conf = str(Paths(runtime_root=root).under("config", "nginx", "lhpc.conf"))
    proc = _spawned(subprocess.Popen([f"nginx: master process nginx -c {conf}", "60"],
                                     executable=str(fake)), conf)
    try:
        paths, _ = _lab_nginx_pidfile(root, proc.pid)
        ok, why = supervisor.nginx_ctl(paths, "stop")
        assert not ok and str(proc.pid) in why, why
        assert proc.poll() is None                       # never signalled
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("proc_stat", ["unreadable", "malformed"])
def test_an_unreadable_lab_nginx_proc_entry_is_refused_not_reported_stopped(tmp_path, monkeypatch,
                                                                           proc_stat):
    """A /proc stat that cannot be read (not ENOENT) or has no ')' proves nothing about the pid:
    the stop refuses it as unverified and never signals it, instead of "stopped"."""
    import builtins
    import io
    import shutil
    root = tmp_path / "lab root"
    fake = tmp_path / "bin" / "nginx"
    fake.parent.mkdir()
    fake.symlink_to(shutil.which("sleep"))
    conf = str(Paths(runtime_root=root).under("config", "nginx", "lhpc.conf"))
    proc = _spawned(subprocess.Popen([f"nginx: master process nginx -c {conf}", "60"],
                                     executable=str(fake)), conf)
    stat = f"/proc/{proc.pid}/stat"

    def reading(path, *a, **k):
        if str(path) == stat:
            if proc_stat == "unreadable":
                raise PermissionError(13, "Permission denied", stat)
            return io.BytesIO(f"{proc.pid} nginx S 1".encode())   # no ')'
        return builtins.open(path, *a, **k)
    # Stubs the collaborator, /proc: the supervisor's read of this pid's stat entry.
    monkeypatch.setattr(supervisor, "open", reading, raising=False)
    try:
        paths, _ = _lab_nginx_pidfile(root, proc.pid)
        ok, why = supervisor.nginx_ctl(paths, "stop")
        assert not ok and str(proc.pid) in why, why
        assert proc.poll() is None                       # never signalled
    finally:
        proc.kill()
        proc.wait()


def test_the_lab_nginx_master_is_verified_and_signalled(tmp_path):
    """A process named `nginx` with the master's title and the exact `-c <config>` pair is the
    lab's master: alive, and a stop signals exactly that pid (SIGQUIT first)."""
    import shutil
    fake = tmp_path / "bin" / "nginx"                   # comm is the name exec'd: "nginx"
    fake.parent.mkdir()
    fake.symlink_to(shutil.which("sleep"))
    conf = str(Paths(runtime_root=tmp_path).under("config", "nginx", "lhpc.conf"))
    proc = _spawned(subprocess.Popen([f"nginx: master process nginx -c {conf}", "60"],
                                     executable=str(fake)), conf)
    try:
        paths, _ = _lab_nginx_pidfile(tmp_path, proc.pid)
        assert Path(f"/proc/{proc.pid}/comm").read_text().strip() == "nginx"
        assert supervisor._nginx_alive(paths) is True
        assert supervisor.nginx_ctl(paths, "stop") == (True, "stopped")
        assert proc.wait(timeout=5) == -signal.SIGQUIT
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _fake_running(pid_file, *argv_tail):
    """A sleeper carrying the argv tail the lab spawns a fake with, its pid in `pid_file`: what
    `check` recognises as that fake alive. The caller kills it.

    Returns once it runs (`_sleeper`), so `check`'s own matcher sees it."""
    proc = _sleeper(*argv_tail)
    assert supervisor.pid_alive(proc.pid, " ".join(argv_tail))
    pid_file.write_text(f"{proc.pid}\n")
    return proc


def test_check_fails_when_installed_stack_not_ready(tmp_path, monkeypatch):
    """A reported missing requirement must not coexist with 'passed'. An
    uninstalled stack is 'not installed' (fine); a dead fake fails the check."""
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "state" / "testlab" / "gpsd.pid").write_text("2147480000")  # dead
    sink = _fake_running(tmp_path / "state" / "testlab" / "aprs-sink.pid", "aprs_sink.py")
    try:                                            # the sink is up: the dead gpsd is the cause
        svc = ControllerService(paths=paths)
        r = ops.check(svc)
        assert r.data["aprs_sink"] is True and r.data["not_ready"] == []
        assert not r.ok and r.data["gpsd"] is False  # the dead fake is the found problem
        # uninstalled stacks are reported as such, never as ready or as a problem
        ids = {s.id for s in svc.stacks()}
        assert r.data["not_installed"] and set(r.data["not_installed"]) <= ids
        assert not set(r.data["not_installed"]) & set(r.data["not_ready"])
    finally:
        sink.kill()
        sink.wait()


def test_check_does_not_take_a_reused_pid_for_the_fake_gpsd(tmp_path, monkeypatch, unrelated_pid):
    paths = make_lab_root(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    (tmp_path / "state" / "testlab" / "gpsd.pid").write_text(f"{unrelated_pid.pid}\n")
    svc = ControllerService(paths=paths)
    r = ops.check(svc)
    assert r.data["gpsd"] is False                       # a live pid, but not the fake gpsd
    # ... and the hint names the verb that starts it without a reset (a reset rebuilds every stack)
    assert "  PROBLEM: fake gpsd is not running (run `lhpc-testlab fakes`)" in r.details, r.details
    # ... while a process spawned the way reset spawns the fake (`<python> -m lhpc_testlab _gpsd`;
    # here a sleeper carrying that argv tail) is recognised
    fake = _fake_running(tmp_path / "state" / "testlab" / "gpsd.pid", "-m", "lhpc_testlab", "_gpsd")
    try:
        assert ops.check(svc).data["gpsd"] is True
    finally:
        fake.kill()
        fake.wait()


def test_check_fails_when_the_aprs_is_sink_is_down(tmp_path, monkeypatch, unrelated_pid):
    """Graywolf's forced iGate needs the fake APRS-IS sink; a check that ignored it passed with
    the sink dead (a Codespace start runs `lhpc-testlab fakes` for that)."""
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    svc = ControllerService(paths=paths)
    gpsd = _fake_running(tmp_path / "state" / "testlab" / "gpsd.pid", "-m", "lhpc_testlab", "_gpsd")
    try:                                    # otherwise healthy: the fake gpsd is up, no stack unready
        r = ops.check(svc)
        assert r.data["gpsd"] is True and r.data["not_ready"] == []
        assert not r.ok and r.data["aprs_sink"] is False                # never started
        assert "  PROBLEM: fake APRS-IS sink is not running (run `lhpc-testlab fakes`)" in r.details, r.details
        pid_file = tmp_path / "state" / "testlab" / "aprs-sink.pid"
        pid_file.write_text(f"{unrelated_pid.pid}\n")
        r = ops.check(svc)
        assert not r.ok and r.data["aprs_sink"] is False                # a reused pid
        sink = _fake_running(pid_file, "aprs_sink.py")                  # spawned as reset does
        try:
            r = ops.check(svc)
            assert r.ok and r.data["aprs_sink"] is True                 # the sink alone decided
        finally:
            sink.kill()
            sink.wait()
    finally:
        gpsd.kill()
        gpsd.wait()


# --- `lhpc-testlab fakes`: a Codespace start brings the fakes up, keeping the built stacks ----------------------

@pytest.mark.parametrize("gpsd_up,sink_up", [(False, False), (True, False), (False, True), (True, True)])
def test_fakes_starts_only_the_fakes_that_are_down_and_keeps_the_built_stacks(tmp_path, monkeypatch, gpsd_up,
                                                                                sink_up):
    """A Codespace start ends the fakes while the prebuilt stacks stay: `lhpc-testlab fakes` starts each fake that is
    down and only that one (a re-attach must not restart a fake under its clients), and never touches the populate
    marker or progress (a reset clears both and rebuilds every stack)."""
    from lhpc_testlab import cli
    make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    lab = tmp_path / "state" / "testlab"
    (lab / "populated").write_text("done\n")
    (lab / "populate.json").write_text('{"ready": ["kiss"]}\n')
    before = {f: (lab / f).read_bytes() for f in ("populated", "populate.json")}
    started: list[str] = []                    # spawn = a real process: recorded (and a success) in a unit test
    monkeypatch.setattr(ops, "_respawn_gpsd", lambda svc, details: started.append("gpsd") or True)
    monkeypatch.setattr(ops, "_prepare_aprs_sink", lambda svc, details: started.append("sink") or True)
    monkeypatch.setattr(ControllerService, "stop", lambda *a, **k: pytest.fail("fakes stopped a stack"))
    running = []
    if gpsd_up:
        running.append(_fake_running(lab / "gpsd.pid", "-m", "lhpc_testlab", "_gpsd"))
    if sink_up:
        running.append(_fake_running(lab / "aprs-sink.pid", "aprs_sink.py"))
    try:
        rc = cli.main(["fakes"])
    finally:
        for proc in running:
            proc.kill()
            proc.wait()
    assert rc == 0
    assert started == [name for name, up in (("gpsd", gpsd_up), ("sink", sink_up)) if not up]
    assert {f: (lab / f).read_bytes() for f in before} == before


def test_fakes_refuses_an_inactive_lab_and_starts_nothing(tmp_path, monkeypatch, capsys):
    """Like every lab verb, `fakes` refuses without an active lab: it must never start a fake on a real host."""
    from lhpc_testlab import cli
    monkeypatch.delenv("LHPC_TESTLAB", raising=False)
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    started: list[str] = []
    monkeypatch.setattr(ops, "_respawn_gpsd", lambda svc, details: started.append("gpsd"))
    monkeypatch.setattr(ops, "_prepare_aprs_sink", lambda svc, details: started.append("sink"))
    assert cli.main(["fakes"]) == 1
    assert capsys.readouterr().out.splitlines()[0] == (
        "Test lab is not active: it needs LHPC_TESTLAB=1 AND a lab root (create one with `lhpc-testlab init`)")
    assert started == []


@pytest.mark.parametrize("down,fails", [("gpsd", "gpsd"), ("sink", "sink"), ("gpsd sink", "gpsd")])
def test_fakes_fails_when_a_fake_does_not_spawn_and_still_starts_the_other(tmp_path, monkeypatch, capsys, down, fails):
    """A fake whose spawn fails makes `lhpc-testlab fakes` fail (start.sh reports a failed start on a non-zero exit),
    and a failed gpsd spawn neither keeps the sink from starting nor is hidden by the sink's success."""
    from lhpc_testlab import cli

    from lhpc.core.lifecycle import Lifecycle
    make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    lab = tmp_path / "state" / "testlab"
    tried: list[str] = []

    def spawn(self, argv, log_path, cwd=None, env=None):     # the collaborator, the process spawn: no real fake
        name = "gpsd" if "_gpsd" in argv else "sink"
        tried.append(name)
        return None if name == fails else os.getpid()      # a live pid stands for a spawned fake
    monkeypatch.setattr(Lifecycle, "_real_spawn", spawn)
    running = []
    if "gpsd" not in down:
        running.append(_fake_running(lab / "gpsd.pid", "-m", "lhpc_testlab", "_gpsd"))
    if "sink" not in down:
        running.append(_fake_running(lab / "aprs-sink.pid", "aprs_sink.py"))
    try:
        rc = cli.main(["fakes"])
    finally:
        for proc in running:
            proc.kill()
            proc.wait()
    out = capsys.readouterr().out
    assert rc == 1
    assert tried == down.split()
    assert out.count("SPAWN FAILED") == 1, out


# --- an active lab without a manifest overlay fails closed ----------------------------------

_NO_OVERLAY = "no manifest overlay (run `lhpc-testlab reset`)"


def test_check_without_an_overlay_is_a_problem_not_a_traceback(tmp_path, monkeypatch):
    paths = make_lab_root(tmp_path, monkeypatch)
    r = ops.check(ControllerService(paths=paths))
    assert not r.ok and f"  PROBLEM: {_NO_OVERLAY}" in r.details, r.details


def test_power_and_populate_without_an_overlay_refuse_before_any_work(tmp_path, monkeypatch, capsys):
    paths = make_lab_root(tmp_path, monkeypatch)
    svc = ControllerService(paths=paths)
    killed, installed = [], []
    monkeypatch.setattr(ops, "_kill_owned_groups", lambda s: killed.append(s) or (0, []))   # a reboot's first work
    monkeypatch.setattr(ops, "_respawn_gpsd", lambda *a, **k: None)        # spawns a fake process: none in a unit test
    monkeypatch.setattr(svc, "install", lambda *a, **k: installed.append(a) or ActionResult(True, "installed"))
    for kind in ("reboot", "poweroff"):
        assert ops.power(svc, kind) == 1
        assert f"lhpc-testlab _power: {_NO_OVERLAY}" in capsys.readouterr().err
    assert killed == []
    r = ops.populate(svc)
    assert not r.ok and r.summary == "No manifest overlay (run `lhpc-testlab reset`)." and installed == []


def _no_stack_runs(monkeypatch):
    """No stack runs in a unit test: the reset's stop sweep asks each stack, which reads the HOST's process table (a
    lab leg of another run made these tests fail)."""
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, sid: False)


def _reset_harness(monkeypatch, svc) -> list:
    """Drive the public ops.reset up to its overlay step with no daemon, port or network; returns the install
    recorder (every install fails: a reset that passed its overlay step must stop there, before adopt/clone)."""
    _no_stack_runs(monkeypatch)
    for name in ("_respawn_gpsd", "_prepare_aprs_sink"):         # spawn a fake process: no daemons in a unit test
        monkeypatch.setattr(ops, name, lambda *a, **k: None)
    monkeypatch.setattr(ops, "_prepare_pyshims", lambda *a, **k: None)      # builds the shim tree (slow, unused)
    monkeypatch.setattr(ops, "_foreign_live_sockets", list)           # probes the HOST's daemon sockets
    monkeypatch.setattr(ops, "_materialize_sources",                        # builds git repos: fixed fake commits
                        lambda s: dict.fromkeys(manifest_overlay.RETARGETS.values(), "0" * 40))
    installs: list = []
    monkeypatch.setattr(svc, "install", lambda *a, **k: installs.append(a) or ActionResult(False, "install stubbed"))
    return installs


def test_the_first_reset_stops_a_stack_started_before_any_overlay(tmp_path, monkeypatch):
    """A stack started between init and the first reset is stopped by the reset's sweep (on the packaged manifest,
    for that run only); after the reset, failed here before its overlay, the same svc is back on the fail-closed
    overlay path."""
    from lhpc.core.manifest import default_manifest_path
    paths = make_lab_root(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    svc = ControllerService(paths=paths)
    _reset_harness(monkeypatch, svc)
    stops = []
    monkeypatch.setattr(svc, "stack_running", lambda sid: sid == "graywolf")
    monkeypatch.setattr(svc, "stop", lambda sid, **k: stops.append((sid, svc._manifest_path))
                        or ActionResult(True, "stopped"))

    def no_sources(s):
        raise RuntimeError("no sources")
    monkeypatch.setattr(ops, "_materialize_sources", no_sources)
    r = ops.reset(svc)
    assert not r.ok and "materializing fake sources" in r.summary, r.summary
    assert stops == [("graywolf", default_manifest_path())]
    assert svc._manifest_path == manifest_overlay.overlay_path(paths)
    with pytest.raises(FileNotFoundError):
        svc.stacks()


def test_reset_clears_accumulated_state(tmp_path, monkeypatch):
    """The wipe list of a reset: simulated NM profiles, unit state and the TX log do not
    survive it."""
    paths = make_lab_root(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    sd = tmp_path / "state" / "testlab"
    (sd / "nm.json").write_text('{"profiles":[{"name":"MyHomeWifi"}]}')
    (sd / "units.json").write_text('{"lhpc-web.service":{"active":true}}')
    (sd / "tx.jsonl").write_text("stale\n")
    # The full `reset` (bootstrap, hardware setup, fake sources, overlay, fake daemon) is
    # driven end-to-end by the acceptance lane; this pins only the wipe it performs.
    ops._clear_runtime_state(ControllerService(paths=paths))
    assert not (sd / "nm.json").exists()
    assert not (sd / "units.json").exists()
    assert not (sd / "tx.jsonl").exists()


def test_reset_puts_the_hardware_list_back(tmp_path, monkeypatch):
    """A test that removes a radio (test_hardware_remove) leaves a one-radio list; the reset's wipe drops the list, so
    the reset's hardware setup writes the baseline again (it keeps an existing list)."""
    from lhpc.core import radios
    paths = make_lab_root(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    svc = ControllerService(paths=paths)
    assert svc.set_hardware_setup("loraham").ok
    base = [(r.id, r.band) for r in radios.load(paths).radios]
    assert base == [("r1", "433"), ("r2", "868")]
    assert radios.save(paths, radios.load(paths).radios[:1]) == []             # a radio removed
    ops._clear_runtime_state(svc)                                               # the reset: its wipe,
    assert svc.set_hardware_setup("loraham").ok                                 # then its hardware setup
    assert [(r.id, r.band) for r in radios.load(paths).radios] == base


def test_power_reboot_does_not_tombstone(tmp_path, monkeypatch):
    """A simulated reboot terminates running stacks WITHOUT the operator-stop
    tombstone (which would make boot-restore skip them), and advances the boot id. No
    stop-intent is written. (The restore-running-stacks path is verified end-to-end in
    the acceptance chain.)"""
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    supervisor.ensure_boot_identity(paths)
    boot1 = supervisor.boot_file(paths).read_text().strip()
    svc = ControllerService(paths=paths)
    assert ops.power(svc, "reboot") == 0            # no running stacks -> just reboots
    assert supervisor.boot_file(paths).read_text().strip() != boot1
    assert not (tmp_path / "state" / "stop-intent").exists()


@pytest.mark.slow
@pytest.mark.parametrize("admission", ["free", "held-by-the-console"])
@pytest.mark.wallclock("real process groups die, the descendant 0.3 s late; another process holds the admission")
def test_simulated_reboot_kills_owned_groups_and_runs_boot_restore(short_tmp_path, monkeypatch,
                                                                    admission):
    """A reboot is a power cut, then a boot: the owned process group dies of SIGKILL with its
    ownership record kept, and the PRODUCTION boot restore consumes that record into its journal
    under the new boot id. (It stopped and restarted the stacks by hand, so boot restore never ran
    in the lab.) The console request that triggered the reboot may still hold its admission for a
    moment; the restore then runs once it is released, as the unit does after a real boot: another
    process holds it here until the reboot has been refused three times (one retry is no wait). It is
    a fresh interpreter, not `os.fork()`: an xdist worker has threads, and a fork can deadlock there. The
    group holds a descendant too, and the kill reaches it 0.3 s after the leader (members of a
    group end at different moments): the leader AND the descendant are proven gone before the new
    boot id is written — a reboot that waits for the leader only (the code before this fix)
    writes it while the descendant still runs. What starts after the new boot id is a NEW process in a
    group of its own: here the lab's fake gpsd. The restore's own start is refused in this bare lab,
    so its item may end `failed`; that it ran and used the ownership record is what is asserted."""
    import signal

    paths = make_lab_root(short_tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(short_tmp_path))
    monkeypatch.setenv("LHPC_BOOT_ID_FILE", str(supervisor.boot_file(paths)))   # as lab_env sets it
    boot1 = supervisor.ensure_boot_identity(paths)
    import threading

    from lhpc.core.lifecycle import Lifecycle
    proc, child, launch_id = _owned_group_with_descendant(short_tmp_path, boot1)
    events = []
    real_advance, real_killpg, real_spawn = supervisor.advance_boot, os.killpg, Lifecycle._real_spawn

    def advance(p, reason="reboot"):
        events.append(("advance", _gone(proc.pid), _gone(child)))
        return real_advance(p, reason=reason)

    def staggered_killpg(pgid, sig):              # ops.os IS os: never call the patched name
        if sig != signal.SIGKILL or pgid != proc.pid:
            return real_killpg(pgid, sig)
        os.kill(pgid, signal.SIGKILL)                     # the leader now, the descendant later

        def late():
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass                                      # already reaped by the cleanup
        threading.Timer(0.3, late).start()

    def spawn(self, argv, log_path, cwd=None, env=None):
        pid = real_spawn(self, argv, log_path, cwd=cwd, env=env)
        events.append(("spawn", pid, os.getpgid(pid)))
        return pid
    monkeypatch.setattr(supervisor, "advance_boot", advance)
    monkeypatch.setattr(ops.os, "killpg", staggered_killpg)
    # Observes the collaborator, the process spawn: each spawned pid and its process group.
    monkeypatch.setattr(Lifecycle, "_real_spawn", spawn)
    holder, refused, real_guard = None, [], ControllerService._admission_guard

    @contextlib.contextmanager
    def guard(self, op, target=""):               # the real one; its 3rd refusal ends the console request
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(real_guard(self, op, target))
            except (ResourceBusy, AdmissionRefused):
                refused.append(op)
                if len(refused) == 3:
                    holder.stdin.close()
                raise
            yield
    try:
        if admission != "free":                   # the console request, still admitted
            holder = subprocess.Popen([sys.executable, "-c", _HOLDS_ADMISSION, str(short_tmp_path)], text=True,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      env=dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path))))
            readable, _, _ = select.select([holder.stdout], [], [], 30)   # wallclock: hang guard only; the holder's byte ends the wait
            assert readable and holder.stdout.read(1) == "h", "the console request never held the admission"
            monkeypatch.setattr(ControllerService, "_admission_guard", guard)
        assert ops.power(ControllerService(paths=paths), "reboot") == 0
        assert events[0] == ("advance", True, True), events     # the old group gone first
        spawned = [(pid, pgid) for kind, pid, pgid in events[1:] if kind == "spawn"]
        assert spawned and all(pid not in (proc.pid, child) and pgid == pid
                               for pid, pgid in spawned), events   # the gpsd: new, own group
        assert proc.wait(timeout=10) == -signal.SIGKILL
        if holder:
            assert refused == ["boot-restore"] * len(refused) and len(refused) >= 3, refused   # it met it, and waited
            assert holder.wait(timeout=10) == 0
    finally:
        if holder:
            holder.kill()
            holder.wait()
            holder.stdin.close()
            holder.stdout.close()
        _reap_group(proc)
    journal = json.loads((short_tmp_path / "state" / "boot-restore.json").read_text())
    assert journal["boot_id"] == supervisor.boot_file(paths).read_text().strip() != boot1
    item = next(i for i in journal["items"] if i.get("target") == "kiss@r1")       # K4b: the instance's key
    assert item["state"] in ("succeeded", "failed") and item["evidence_ids"] == [launch_id]


_HOLDS_ADMISSION = """
import os, sys
from pathlib import Path
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService
with ControllerService(paths=Paths(runtime_root=Path(sys.argv[1])))._admission_guard("power", "reboot"):
    os.write(1, b"h")
    sys.stdin.read()
"""


def _owned_group_with_descendant(tmp_path, boot1):
    """A group leader (`sh`, setsid) with a descendant (`sleep`) in its group, recorded as a stack
    start records it at stage L5 (0.14.0): the TNC as radio r1's instance, r1 the lab's 433 radio in its hardware
    list, so boot restore keeps the item (a band record without a radio id is pre-0.14.0 evidence, D14). The band is
    r1's, as the start records it (S2: no setup supplies a fixed band for a record without one).
    Returns (leader Popen, descendant pid, launch id)."""
    from lhpc.core import procident, radios
    cfg = tmp_path / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    if not (cfg / "radios.toml").exists():
        (cfg / "radios.toml").write_text(radios.render((radios.Radio("r1", "low", "loraham", "433"),)))
    proc = subprocess.Popen(["sh", "-c", "sleep 300 & echo $!; wait"], start_new_session=True,  # wallclock: a real group leader with a descendant
                            stdout=subprocess.PIPE, text=True)
    child = int(proc.stdout.readline())
    assert os.getpgid(child) == proc.pid
    ident = procident.proc_identity(proc.pid)
    launch_id = f"loraham-kiss-tnc__x__{proc.pid}__{'0' * 32}"
    owned = tmp_path / "state" / "owned"
    owned.mkdir(parents=True)
    (owned / f"{launch_id}.json").write_text(json.dumps({   # what a stack start records
        **ident, "version": 1, "launch_id": launch_id, "stack": "kiss",
        "component": "loraham-kiss-tnc", "requested_target": "kiss", "start_scope": "stack",
        "band": "433", "rid": "r1", "pid": proc.pid, "role": "", "launched_at": 1, "boot_id": boot1}))
    return proc, child, launch_id


def _gone(pid: int) -> bool:
    """The process no longer runs: ESRCH, or a zombie its parent has not reaped yet."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return stat[stat.rfind(")") + 2] in "ZXx"


def _reap_group(proc) -> None:
    import signal
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()
    proc.stdout.close()


@pytest.mark.parametrize("fault", ["leader-only", "eperm", "malformed-record"])
def test_a_simulated_reboot_refuses_while_the_old_group_is_not_proven_gone(tmp_path, monkeypatch,
                                                                           capsys, fault):
    """A kill that misses part of the group (only the leader dies), a failing signal, or a record
    the inventory cannot read: the old group's end is unproven, so the reboot is refused, the boot
    id stays and each error is reported — never a new boot with the old processes still running."""
    import signal
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("LHPC_BOOT_ID_FILE", str(supervisor.boot_file(paths)))
    boot1 = supervisor.ensure_boot_identity(paths)
    proc, child, _launch_id = _owned_group_with_descendant(tmp_path, boot1)
    real_killpg = os.killpg                  # ops.os IS os: the fakes must not call themselves
    try:
        with monkeypatch.context() as faults:
            if fault == "leader-only":
                faults.setattr(ops.os, "killpg", lambda pgid, sig: os.kill(pgid, sig)
                               if sig else real_killpg(pgid, sig))
            elif fault == "eperm":
                def eperm(pgid, sig):
                    if sig:
                        raise PermissionError(1, "Operation not permitted")
                    return real_killpg(pgid, sig)
                faults.setattr(ops.os, "killpg", eperm)
            else:
                (tmp_path / "state" / "owned" / "broken.json").write_text("{not json")
            from lhpc.core.lifecycle import Lifecycle
            faults.setattr(Lifecycle, "STOP_WAIT_S", 0.5)
            assert ops.power(ControllerService(paths=paths), "reboot") != 0
            assert supervisor.boot_file(paths).read_text().strip() == boot1
            err = capsys.readouterr().err
            want = "broken.json" if fault == "malformed-record" else f"pgid {proc.pid}"
            assert want in err, err
            if fault == "leader-only":
                assert not _gone(child)
    finally:
        _reap_group(proc)
    if fault == "malformed-record":
        assert proc.returncode == -signal.SIGKILL      # the provable group was still killed


def test_a_dead_leader_with_a_live_descendant_keeps_the_boot_id(tmp_path, monkeypatch, capsys):
    """The leader of an owned group has died (killed and reaped) before the reboot, its
    descendant still runs: the record no longer proves the leader, so nothing is signalled — and
    the group must still be proven gone by its recorded PGID before the boot id may advance."""
    import signal
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("LHPC_BOOT_ID_FILE", str(supervisor.boot_file(paths)))
    boot1 = supervisor.ensure_boot_identity(paths)
    proc, child, _launch_id = _owned_group_with_descendant(tmp_path, boot1)
    try:
        os.kill(proc.pid, signal.SIGKILL)               # only the leader
        proc.wait()
        assert not _gone(child)
        from lhpc.core.lifecycle import Lifecycle
        monkeypatch.setattr(Lifecycle, "STOP_WAIT_S", 0.5)
        assert ops.power(ControllerService(paths=paths), "reboot") != 0
        assert supervisor.boot_file(paths).read_text().strip() == boot1
        assert f"pgid {proc.pid}" in capsys.readouterr().err
        assert not _gone(child)                         # nothing signalled the descendant
    finally:
        _reap_group(proc)


def _populate_stub(paths, *, installed=(), binary=(), fail_install=()):
    """A ControllerService stand-in for populate(): records install/build calls and lets a
    test choose which stacks are pre-installed, binary-backed, or fail to install. A real
    service over FakeSystem would run the real install/build recipes here, so the stub mirrors
    exactly the methods populate() calls and records the calls instead."""
    from types import SimpleNamespace
    seen = {"install": [], "build": []}
    done = set(installed)
    stub_paths = paths                # the class body below binds `paths` itself

    class Stub:
        _paths = stub_paths
        BINARY_CHANNEL = "binary"

        @property
        def paths(self):
            return self._paths

        def stack(self, sid):
            return object()

        def is_installed(self, sid):
            return sid in done

        def binary_available(self, sid):
            return (sid in binary, "")

        def install(self, sid, apply=False, source="pinned"):
            seen["install"].append((sid, source))
            if sid in fail_install:
                return SimpleNamespace(ok=False, summary="install boom", details=[])
            done.add(sid)
            return SimpleNamespace(ok=True, summary="", details=[])

        def build(self, sid, apply=False):
            seen["build"].append(sid)
            return SimpleNamespace(ok=True, summary="", details=[])

    return Stub(), seen


def test_populate_names_only_stacks_of_the_packaged_manifest(tmp_path, monkeypatch):
    """populate skips an id that is no stack without a word, so a component listed as a stack (sideband is
    reticulum's) was a dead entry nobody saw: every id it names is a stack of the manifest."""
    svc = ControllerService(paths=make_lab_root(tmp_path, monkeypatch, overlay=True))
    assert [sid for sid in ops._POPULATE_STACKS if svc.stack(sid) is None] == []


def test_populate_installs_headless_stacks(tmp_path, monkeypatch):
    """populate(): pre-installed source stack is still BUILT (readiness needs a build);
    binary-backed stack is installed from binary and NOT built (lhpc refuses that); a
    failed install yields no build and no readiness; the completion marker is withheld
    while a stack is still missing."""
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setattr(ops, "is_active", lambda svc: True)
    svc, seen = _populate_stub(paths, installed=("kiss",), binary=("graywolf",),
                               fail_install=("reticulum",))
    r = ops.populate(svc)
    assert r.ok
    installed = dict(seen["install"])
    assert "kiss" not in installed                # already installed -> no install call
    assert "kiss" in seen["build"]                # ...but still built to be READY
    assert installed["graywolf"] == "binary"      # binary channel where available
    assert "graywolf" not in seen["build"]        # binary install is NOT built (would refuse)
    assert installed["meshcore"] == "pinned"      # source otherwise
    assert "meshcore" in seen["build"]
    assert "reticulum" not in seen["build"]       # failed install -> no build, non-fatal
    # reticulum still missing -> no completion marker; progress records the ready set
    assert not ops.populate_marker_path(paths).exists()
    prog = json.loads(ops.populate_progress_path(paths).read_text())
    assert "reticulum" not in prog["ready"]
    assert {"kiss", "graywolf", "meshcore"} <= set(prog["ready"])


def test_populate_withholds_marker_on_durable_failure(tmp_path, monkeypatch):
    """A durably-failing stack NEVER writes the completion marker — so start.sh keeps
    re-running populate on later boots and the stack self-heals once its cause is fixed.
    Ready stacks are not re-installed across passes."""
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setattr(ops, "is_active", lambda svc: True)
    svc, seen = _populate_stub(paths, fail_install=("reticulum",))
    for _ in range(4):                                # several passes (mimics several boots)
        ops.populate(svc)
        # while reticulum keeps failing the box is never marked "done" (no baked give-up marker)
        assert not ops.populate_marker_path(paths).exists()
    # the healthy stacks are installed exactly once, not re-attempted every pass
    assert sum(1 for sid, _ in seen["install"] if sid == "meshcore") == 1
    assert "reticulum" not in json.loads(ops.populate_progress_path(paths).read_text())["ready"]


_SINK_RUN = ["--igate-server", "127.0.0.1", "--igate-port", "14580"]     # literal: the lab's local APRS-IS sink


def _provision_argv(text: str) -> list:
    """The graywolf provision argv of a written overlay."""
    import tomllib
    graywolf = [c for s in tomllib.loads(text)["stack"] if s["id"] == "graywolf" for c in s["component"]
                if c["id"] == "graywolf"]
    assert len(graywolf) == 1
    steps = [step for step in graywolf[0]["post_steps"] if step.get("label") == "provision"]
    assert len(steps) == 1
    return steps[0]["argv"]


def test_graywolf_upstream_forced_to_sink_in_overlay(tmp_path, monkeypatch):
    """SAFETY: the manifest overlay drops the operator-controlled {param:igate_server}/{param:igate_port} tokens
    from graywolf-provision.py's argv and makes the LITERAL `--igate-server 127.0.0.1 --igate-port 14580` its LAST
    run, so graywolf can NEVER be pointed at the live APRS-IS network: the script takes the last occurrence of each
    flag (pinned in tests/stacks/test_graywolf_provision.py). Tested against the REAL packaged manifest, so a
    manifest line drift breaks this test (and reset fails closed)."""
    from lhpc_testlab import manifest_overlay
    paths = make_lab_root(tmp_path, monkeypatch)
    overlay = manifest_overlay.generate(
        paths, {"loraham-daemon-fake": "abc123", "radiolib-fake": "def456"})
    text = overlay.read_text()
    assert _provision_argv(text)[-4:] == _SINK_RUN
    assert "{param:igate_server}" not in text and "{param:igate_port}" not in text


def test_the_overlays_meshtastic_on_backend_spi_runs_the_simulated_radio(tmp_path, monkeypatch):
    """SAFETY: the lab's meshtasticd never drives SPI or GPIO. Its base is the sim yaml (`Module: sim`) and the
    backend's module param renders `sim` for backend spi (`RF95` on a box), so the param no longer overwrites the
    simulated radio; backend daemon stays `transparent` (the fake-daemon leg). Against the REAL packaged manifest,
    so a manifest line drift breaks this test."""
    from lhpc_testlab import manifest_overlay

    from lhpc.core.manifest import load_manifest
    paths = make_lab_root(tmp_path, monkeypatch)
    overlay = manifest_overlay.generate(
        paths, {"loraham-daemon-fake": "abc123", "radiolib-fake": "def456"})
    comp = next(s for s in load_manifest(overlay) if s.id == "meshtastic").component("meshtastic")
    assert comp.config_file.base == manifest_overlay.SIM_YAML_RUNTIME
    module = [p for p in comp.config_file.params if p.key == "Module"]
    assert [dict(p.from_backend) for p in module] == [{"daemon": "transparent", "spi": "sim"}]



# --- the overlay is checked on its parsed tree before it is written ---------------------------

_FAKE_COMMITS = dict.fromkeys(manifest_overlay.RETARGETS.values(), "0" * 40)


def _faulted_manifest(fault: str) -> str:
    """The packaged manifest's text with ONE described fault. Every text anchor must hit exactly once (a missed
    anchor errors the case, never returns the control text); positions are found from anchors, never line numbers."""
    from lhpc.core.manifest import default_manifest_path
    S = default_manifest_path().read_text().splitlines(keepends=True)

    def at(needle, whole=False):
        hits = [i for i, line in enumerate(S) if (line == needle if whole else needle in line)]
        assert len(hits) == 1, (needle, len(hits))
        return hits[0]

    def before(i, header):                  # the nearest line above i that is `header`
        return max(k for k in range(i) if S[k].strip() == header)

    def sub(lines, i, new):
        return [*lines[:i], new, *lines[i + 1:]]

    def ins(lines, i, new):
        return [*lines[:i], *new, *lines[i:]]
    base_from, mo = manifest_overlay.BASE_FROM, manifest_overlay
    i_mod, i_gw, i_base = at(mo.MODULE_FROM), at(mo.GRAYWOLF_SINK_FROM), at(base_from)
    i_td = at('from_backend = { daemon = "127.0.0.1:{port:24380}"')
    i_meshcore_base = at('base = "{asset}/bases/meshcore.toml"')
    i_announce = at('"{asset}/scripts/meshchat-announce.py"')
    i_mt = at('  id = "meshtastic"\n', whole=True)                      # the meshtastic component
    i_gps = at('id = "meshtastic-gps"')
    i_daemon = at('id = "daemon"\n', whole=True)
    i_dpath = at('path = "src/loraham-daemon"')
    i_dbin = next(k for k in range(i_daemon, len(S)) if S[k].strip() == "[stack.binary]")
    i_dbin_end = next(k for k in range(i_dbin + 1, len(S)) if not S[k].strip() or S[k].strip().startswith("["))
    module_drift = S[i_mod].replace('"RF95"', '"RF96"')
    gw_drift = S[i_gw].replace('", "{param:igate_port}"', '",  "{param:igate_port}"')        # whitespace only
    gw_renamed = S[i_gw].replace("{param:igate_server}", "{param:igate_host}").replace("{param:igate_port}",
                                                                                        "{param:igate_tcp}")
    base_drift = S[i_base].replace("meshtasticd.yaml", "meshtasticd-x.yaml")
    module_reformatted = '      from_backend = {daemon="transparent", spi="RF95"}\n'
    i_gw_close = next(k for k in range(i_gw, len(S)) if S[k].strip().startswith("]"))       # the argv's close
    i_igate_filter = before(at('name = "igate_filter"'), "[[stack.component.param]]")
    i_after_module = next(k for k in range(i_mod, len(S)) if S[k].strip() == "[[stack.component.config_file.param]]")
    assert S[i_gw_close].strip() == "] }," and i_gw < i_igate_filter

    def after_run(token, param=()):        # a token after the source run (+ its param table, inserted first)
        lines = ins(S, i_igate_filter, ["    [[stack.component.param]]\n", *(f"    {k}\n" for k in param)])
        return ins(lines if param else S, i_gw + 1, [f"        {token}\n"])

    def module_writer(*keys):               # one more config_file param right after the module param
        return ins(S, i_after_module, ["      [[stack.component.config_file.param]]\n", *(f"      {k}\n" for k in keys)])
    build = {
        "control": lambda: S,
        "meshtastic-component-id-unindented": lambda: sub(S, i_mt, S[i_mt].lstrip()),
        "a-step-before-graywolf-provision": lambda: ins(
            S, next(k for k in range(i_gw, 0, -1) if "post_steps = [" in S[k]) + 1,
            ['    { kind = "mkdir", path = "{runtime}/x", mode = "700" },\n']),
        "another-component-id-renamed-daemon": lambda: sub(S, at('id = "rns-lora-interface"'), 'id = "daemon"\n'),
        "module-drift-plus-the-sim-value-in-a-comment": lambda: ins(sub(S, i_mod, module_drift), i_mod + 1,
                                                                   ["      # " + mo.MODULE_TO + "\n"]),
        "module-source-line-copied-into-transparent-device": lambda: sub(S, i_td, S[i_mod]),
        "graywolf-run-drift-plus-the-source-run-in-another-argv": lambda: ins(sub(S, i_gw, gw_drift),
                                                                             i_announce + 1, [S[i_gw]]),
        "base-drift-plus-the-base-source-in-meshcore": lambda: sub(sub(S, i_base, base_drift), i_meshcore_base,
                                                                   S[i_base]),
        "module-drift-plus-a-copy-in-transparent-device": lambda: sub(sub(S, i_mod, module_drift), i_td, S[i_mod]),
        "graywolf-run-drift-plus-a-new-stack-with-a-graywolf-component": lambda: ins(
            sub(S, i_gw, gw_drift), before(at('id = "meshtastic"\n', whole=True), "[[stack]]"),
            ["[[stack]]\n", '  id = "graywolf-two"\n', "  [[stack.component]]\n", '  id = "graywolf"\n',
             '  post_steps = [ { kind = "exec", label = "provision", argv = [\n', S[i_gw], "    ] } ]\n", "\n"]),
        "module-reformatted-in-its-owner": lambda: sub(S, i_mod, module_reformatted),
        "module-source-value-reformatted-into-transparent-device": lambda: sub(S, i_td, module_reformatted),
        "duplicate-meshtastic-component-id": lambda: sub(S, i_gps, S[i_gps].replace("meshtastic-gps", "meshtastic")),
        "duplicate-meshtastic-stack-id": lambda: sub(S, at('id = "meshcom"\n', whole=True), 'id = "meshtastic"\n'),
        "daemon-stack-id-indented": lambda: sub(S, i_daemon, "  " + S[i_daemon]),
        "daemon-source-header-with-a-trailing-comment": lambda: sub(
            S, before(i_dpath, "[stack.component.source]"),
            S[before(i_dpath, "[stack.component.source]")].rstrip("\n") + "  # note\n"),
        "blank-line-inside-the-daemon-binary-table": lambda: ins(S, i_dbin + 2, ["\n"]),
        "blank-line-plus-a-leaked-duplicate-key": lambda: ins(S, i_dbin + 2, ["\n", 'main = "x"\n']),
        "graywolf-run-renamed-plus-the-source-run-in-another-argv": lambda: ins(sub(S, i_gw, gw_renamed),
                                                                               i_announce + 1, [S[i_gw]]),
        "meshtastic-base-line-removed": lambda: S[:i_base] + S[i_base + 1:],
        "daemon-binary-table-removed": lambda: S[:i_dbin] + S[i_dbin_end:],
        "daemon-source-path-renamed": lambda: sub(S, i_dpath, S[i_dpath].replace("src/loraham-daemon",
                                                                                 "src/loraham-daemon-x")),
        "base-drift-plus-a-base-in-another-component": lambda: ins(
            sub(S, i_base, base_drift), before(i_mt, "[[stack.component]]"),
            ["  [stack.component.config_file]\n", S[i_base].lstrip()]),
        "module-drift-plus-a-module-param-in-another-component": lambda: ins(
            sub(S, i_mod, module_drift), before(i_mt, "[[stack.component]]"),
            ["  [[stack.component.config_file.param]]\n", '  name = "module"\n', S[i_mod].lstrip()]),
        "daemon-source-path-as-a-literal-string": lambda: sub(
            S, i_dpath, S[i_dpath].replace('"src/loraham-daemon"', "'src/loraham-daemon'")),
        "an-embedded-igate-server-token-after-the-run": lambda: after_run('"--igate-server={param:igate_server}",'),
        "a-literal-igate-server-pair-after-the-run": lambda: after_run('"--igate-server", "x.example",'),
        "an-abbreviated-igate-server-after-the-run": lambda: after_run('"--igate-s", "x.example",'),
        "an-embedded-igate-port-after-the-run": lambda: after_run('"--igate-port=1",'),
        "a-new-param-emitting-igate-server-after-the-run": lambda: after_run(
            '"{param:igate_backup}",', ['name = "igate_backup"', 'kind = "str"', 'arg = "--igate-server"', 'label = "x"']),
        "a-new-positional-param-after-the-run": lambda: after_run(
            '"{param:igate_pos}",', ['name = "igate_pos"', 'kind = "str"', 'validator = "host"', 'label = "x"']),
        "graywolf-argv-closed-on-its-last-token-line": lambda: [
            *S[:i_gw_close - 1], S[i_gw_close - 1].rstrip("\n") + " ] },\n", *S[i_gw_close + 1:]],
        "a-module-key-in-another-section": lambda: module_writer(
            'name = "module_web"', 'key = "Module"', 'section = "Webserver"', 'kind = "str"', 'default = "x"'),
        "a-second-module-writer-under-another-name": lambda: module_writer(
            'name = "module_two"', 'key = "Module"', 'section = "Lora"', 'kind = "str"', 'default = "RF95"'),
        "an-omit-if-empty-module-writer": lambda: module_writer(
            'name = "module_omit"', 'key = "Module"', 'section = "Lora"', 'kind = "str"', 'omit_if_empty = true',
            'default = ""'),
        "a-module-writer-keyed-by-its-name": lambda: module_writer(
            'name = "Module"', 'section = "Lora"', 'kind = "str"', 'default = "RF95"'),
        "an-only-backend-spi-module-writer": lambda: module_writer(
            'name = "module_spi"', 'key = "Module"', 'section = "Lora"', 'kind = "str"', 'only_backend = "spi"',
            'default = "RF95"'),
    }
    return "".join(build[fault]())


_MT = "stack[meshtastic].component[meshtastic].config_file"
_GW_ARGV = "stack[graywolf].component[graywolf].post_steps[provision].argv"
_OVERLAY_FAULTS = [      # (fault, None = the overlay is written, else the pinned leading rows)
    ("control", None),
    ("meshtastic-component-id-unindented", None),
    ("a-step-before-graywolf-provision", None),
    ("another-component-id-renamed-daemon", None),
    ("module-drift-plus-the-sim-value-in-a-comment", ["meshtastic module: source not as declared"]),
    ("module-source-line-copied-into-transparent-device",
     [f"differs at {_MT}.param[transparent_device].from_backend"]),
    ("graywolf-run-drift-plus-the-source-run-in-another-argv", [f"differs at {_GW_ARGV}"]),
    ("base-drift-plus-the-base-source-in-meshcore", ["meshtastic base: source not as declared"]),
    ("module-drift-plus-a-copy-in-transparent-device", ["meshtastic module: source not as declared"]),
    ("graywolf-run-drift-plus-a-new-stack-with-a-graywolf-component", [f"differs at {_GW_ARGV}"]),
    ("module-reformatted-in-its-owner", [f"differs at {_MT}.param[module].from_backend",
                                         f"source value left at {_MT}.param[module].from_backend"]),
    ("module-source-value-reformatted-into-transparent-device",
     [f"source value left at {_MT}.param[transparent_device].from_backend"]),
    ("duplicate-meshtastic-component-id", ["meshtastic base: component id='meshtastic': 2 matches"]),
    ("duplicate-meshtastic-stack-id", ["meshtastic base: stack id='meshtastic': 2 matches"]),
    ("daemon-stack-id-indented", ["differs at stack[daemon].binary"]),
    ("daemon-source-header-with-a-trailing-comment", ["differs at stack[daemon].component[loraham-daemon].source"]),
    ("blank-line-inside-the-daemon-binary-table", ["differs at stack[daemon]"]),
    ("blank-line-plus-a-leaked-duplicate-key", ["overlay: not valid TOML"]),
    ("graywolf-run-renamed-plus-the-source-run-in-another-argv", ["graywolf sink: source not as declared"]),
    ("meshtastic-base-line-removed", [f"meshtastic base: {_MT}.base missing"]),
    ("daemon-binary-table-removed", ["daemon binary: not in the packaged stack"]),
    ("daemon-source-path-renamed",
     ["retarget loraham-daemon-fake: component source path='src/loraham-daemon': 0 matches"]),
    ("base-drift-plus-a-base-in-another-component", ["meshtastic base: source not as declared"]),
    ("module-drift-plus-a-module-param-in-another-component", ["meshtastic module: source not as declared"]),
    ("daemon-source-path-as-a-literal-string", ["overlay: render or check failed (IndexError"]),
    # earlier igate setters stand: the sink run is the argv's last run and the consumer takes the last occurrence
    ("an-embedded-igate-server-token-after-the-run", None),
    ("a-literal-igate-server-pair-after-the-run", None),
    ("an-abbreviated-igate-server-after-the-run", None),
    ("an-embedded-igate-port-after-the-run", None),
    ("a-new-param-emitting-igate-server-after-the-run", None),
    ("a-new-positional-param-after-the-run", None),
    ("graywolf-argv-closed-on-its-last-token-line", ["differs at stack[graywolf].component[graywolf].post_steps"]),
    ("a-module-key-in-another-section", None),
    ("a-second-module-writer-under-another-name",
     ["meshtastic module: 2 writers of (Lora, Module) (module, module_two)"]),
    ("an-omit-if-empty-module-writer", ["meshtastic module: 2 writers of (Lora, Module) (module, module_omit)"]),
    ("a-module-writer-keyed-by-its-name", ["meshtastic module: 2 writers of (Lora, Module) (module, Module)"]),
    ("an-only-backend-spi-module-writer", ["meshtastic module: 2 writers of (Lora, Module) (module, module_spi)"]),
]


@pytest.mark.parametrize(("fault", "rows"), _OVERLAY_FAULTS, ids=[f for f, _ in _OVERLAY_FAULTS])
def test_the_overlay_check_judges_the_parsed_tree(tmp_path, monkeypatch, fault, rows):
    """SAFETY: generate writes the overlay only when its parsed tree is the packaged tree with exactly the declared
    edits, each at the place found by identity, and no source value is left anywhere; any other render raises
    OverlayCheckFailed with the rows that name each miss, and nothing is written."""
    import tomllib

    from lhpc.core import runtime_fs
    paths = make_lab_root(tmp_path, monkeypatch)
    packaged = tmp_path / "packaged-manifest.toml"
    packaged.write_text(_faulted_manifest(fault))
    monkeypatch.setattr(manifest_overlay, "default_manifest_path", lambda: packaged)
    writes, real_write = [], runtime_fs.atomic_write
    monkeypatch.setattr(runtime_fs, "atomic_write", lambda p, path, text, mode: writes.append(text)
                        or real_write(p, path, text, mode))
    if rows is None:
        assert manifest_overlay.generate(paths, _FAKE_COMMITS) == manifest_overlay.overlay_path(paths)
        assert len(writes) == 1
        tomllib.loads(writes[0])
        assert _provision_argv(writes[0])[-4:] == _SINK_RUN      # whatever stands before it, the sink run is last
        if fault == "control":
            out = writes[0].splitlines()
            for source, target in manifest_overlay.LINE_SWAPS.items():
                assert [line.strip() for line in out].count(target) == 1
                assert all(line.strip() != source for line in out)
            assert [line.strip() for line in out].count(manifest_overlay.GRAYWOLF_SINK_TAIL) == 1
        return
    with pytest.raises(manifest_overlay.OverlayCheckFailed) as failed:
        manifest_overlay.generate(paths, _FAKE_COMMITS)
    got = failed.value.rows
    assert writes == [] and got[0].startswith(rows[0]), got  # rule-10: a row's tail is a library message or a sub-path; the verdict is the raise + no write
    assert all(any(row.startswith(want) for row in got) for want in rows), got  # rule-10: a row's tail is a library message or a sub-path; the verdict is the raise + no write


def test_the_overlay_check_sees_a_reordered_keyed_list():
    """The line render cannot reorder; the check compares the identity order of a keyed list (TOML arrays are
    ordered): graywolf's igate_server and igate_port param tables swapped in a rendered overlay is a row."""
    from lhpc.core.manifest import default_manifest_path
    packaged = default_manifest_path().read_text()
    L = manifest_overlay._render(packaged, _FAKE_COMMITS).splitlines(keepends=True)

    def block(name):
        i = [k for k, line in enumerate(L) if line.strip() == f'name = "{name}"']
        assert len(i) == 1, name
        head = max(k for k in range(i[0]) if L[k].strip() == "[[stack.component.param]]")
        return head, next(k for k in range(i[0], len(L)) if L[k].strip() == "[[stack.component.param]]")
    (h1, e1), (h2, e2) = block("igate_server"), block("igate_port")
    assert e1 == h2
    swapped = "".join(L[:h1] + L[h2:e2] + L[h1:e1] + L[e2:])
    assert manifest_overlay.check(packaged, swapped, _FAKE_COMMITS) == [
        "differs at stack[graywolf].component[graywolf].param (order)"]


def _drifted_packaged(tmp_path) -> Path:
    """A copy of the packaged manifest with its meshtastic module line drifted (`spi = "RF96"`): loadable, swap-less."""
    from lhpc.core.manifest import default_manifest_path
    drift = tmp_path / "drifted-manifest.toml"
    text = default_manifest_path().read_text()
    assert text.count(manifest_overlay.MODULE_FROM) == 1
    drift.write_text(text.replace(manifest_overlay.MODULE_FROM, manifest_overlay.MODULE_FROM.replace("RF95", "RF96")))
    return drift


def test_a_drifted_swap_aborts_the_reset_and_leaves_no_overlay(tmp_path, monkeypatch):
    """SAFETY: a reset whose overlay fails its check aborts at the overlay step, names the miss, and removes the
    previous overlay: no lab process loads a manifest until a reset writes one."""
    paths = make_lab_root(tmp_path, monkeypatch, overlay=True)          # the previous, passing overlay
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    drift = _drifted_packaged(tmp_path)
    monkeypatch.setattr(manifest_overlay, "default_manifest_path", lambda: drift)
    svc = ControllerService(paths=paths)
    installs = _reset_harness(monkeypatch, svc)
    r = ops.reset(svc)
    assert not r.ok and "  overlay check: meshtastic module: source not as declared" in r.details, r.details
    assert installs == [] and not manifest_overlay.overlay_path(paths).exists()
    with pytest.raises(FileNotFoundError):
        ControllerService(paths=paths).stacks()


def test_an_unchecked_overlay_of_an_older_root_is_never_loaded(tmp_path, monkeypatch):
    """An overlay an older lab wrote by the unchecked generator (`state/testlab/manifest.toml`) is never loaded,
    and the first reset whose stop sweep passed removes it."""
    paths = make_lab_root(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    legacy = tmp_path / "state" / "testlab" / "manifest.toml"
    legacy.write_text(_drifted_packaged(tmp_path).read_text())
    svc = ControllerService(paths=paths)
    assert svc._manifest_path == manifest_overlay.overlay_path(paths)
    with pytest.raises(FileNotFoundError):
        svc.stacks()
    _reset_harness(monkeypatch, svc)

    def no_sources(s):
        raise RuntimeError("no sources")
    monkeypatch.setattr(ops, "_materialize_sources", no_sources)
    r = ops.reset(svc)
    assert not r.ok and "materializing fake sources" in r.summary, r.summary
    assert not legacy.exists() and not manifest_overlay.overlay_path(paths).exists()
    with pytest.raises(FileNotFoundError):
        ControllerService(paths=paths).stacks()


def test_provider_fails_closed_when_active_but_broken(tmp_path, monkeypatch):
    """SAFETY: an ACTIVE lab whose backend construction fails must PROPAGATE (fail closed),
    never return None -> RealSystem under a 'SIMULATED HARDWARE' banner."""
    paths = make_lab_root(tmp_path, monkeypatch)    # engages the two-key latch
    assert testlab.active(paths) is True
    import lhpc_testlab.system as _sys

    def _boom(_paths):
        raise RuntimeError("lab backend broke")
    monkeypatch.setattr(_sys, "build_lab_system", _boom)
    with pytest.raises(RuntimeError):
        provider.build(paths)
    # latch NOT engaged -> None (real system, byte-for-byte), never raises
    monkeypatch.delenv("LHPC_TESTLAB", raising=False)
    assert provider.build(paths) is None


@pytest.mark.parametrize("codespace, hostname", [("demo-cs", "  Hostname: demo-cs-9080.app.github.dev\n"), ("", "")])
def test_a_codespace_start_tells_meshtasticd_the_forwarded_name_of_its_page(tmp_path, monkeypatch, codespace, hostname):
    """meshtasticd 2.8.4 answers 403 to a page whose host name it does not know. The lab image was made outside the
    Codespace, so the name comes with the step of each start, `lhpc-testlab fakes`; everything else stays as shipped."""
    from lhpc_testlab import cli, data_path
    make_lab_root(tmp_path, monkeypatch, overlay=True)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("CODESPACE_NAME", codespace)
    monkeypatch.delenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", raising=False)
    monkeypatch.setattr(ops, "_respawn_gpsd", lambda svc, details: True)
    monkeypatch.setattr(ops, "_prepare_aprs_sink", lambda svc, details: True)
    assert cli.main(["fakes"]) == 0
    above, below = data_path("meshtasticd-sim.yaml").read_text().split("\nWebserver:\n")
    assert (tmp_path / "state" / "testlab" / "meshtasticd-sim.yaml").read_text() == f"{above}\nWebserver:\n{hostname}{below}"


def test_meshtastic_dashboard_link_forwards_to_bridge(monkeypatch):
    """SAFETY/UX: the lab link-rewriter must point meshtastic's self-signed-HTTPS :9443 link
    at the plain-HTTP :9080 socat bridge in the Codespace URL — else the console's Meshtastic
    link 502s. Other lab ports rewrite to their own forwarded URL unchanged."""
    from flask import Flask
    from lhpc_testlab import web as labweb
    monkeypatch.setenv("CODESPACE_NAME", "demo-cs")
    monkeypatch.setenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    app = Flask(__name__)

    @app.get("/x")
    def _x():
        return ('<a href="https://127.0.0.1:9443/">mesh</a>'
                '<a href="https://127.0.0.1:8080/">gw</a>'), 200, {"Content-Type": "text/html"}
    labweb.install(app)
    body = app.test_client().get("/x").get_data(as_text=True)
    # 9443 -> the 9080 bridge (never the broken self-signed URL); other lab ports to their own URL
    assert body == ('<a href="https://demo-cs-9080.app.github.dev/">mesh</a>'
                    '<a href="https://demo-cs-8080.app.github.dev/">gw</a>'), body


def _lab_page(monkeypatch, html):
    """`html` as a console page in the Codespace demo-cs, through the lab layer's response hook."""
    from flask import Flask
    from lhpc_testlab import web as labweb
    monkeypatch.setenv("CODESPACE_NAME", "demo-cs")
    monkeypatch.setenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    app = Flask(__name__)

    @app.get("/x")
    def _x():
        return html, 200, {"Content-Type": "text/html"}
    labweb.install(app)
    return app.test_client().get("/x").get_data(as_text=True)


def _forwarded_ports():
    """The ports the Codespace forwards (.devcontainer/devcontainer.json); tests/repo/test_devcontainer_ports.py ties
    the product's lab ports (MeshCore at r2, every stack proxy page) to this list."""
    import lhpc
    repo = Path(lhpc.__file__).resolve().parent.parent
    return sorted(json.loads((repo / ".devcontainer" / "devcontainer.json").read_text())["forwardPorts"])


@pytest.mark.parametrize("port", _forwarded_ports())
def test_every_forwarded_port_link_goes_to_its_forwarded_url(monkeypatch, port):
    """In a Codespace a loopback link names the visitor's own machine: each link to a lab port the Codespace forwards
    goes to its forwarded URL (meshtastic's self-signed :9443 to the :9080 bridge)."""
    from lhpc_testlab import web as labweb
    body = _lab_page(monkeypatch, f'<a href="http://127.0.0.1:{port}/">ui</a>')
    want = labweb._PORT_FORWARD.get(port, port)
    assert body == f'<a href="https://demo-cs-{want}.app.github.dev/">ui</a>', body


def test_a_link_to_this_codespaces_own_host_goes_to_its_forwarded_url(monkeypatch):
    """The console's direct links name the request's own host and a port (in a Codespace the forwarded host of the
    console's port): such a link goes to the forwarded URL of the port it names."""
    body = _lab_page(monkeypatch, '<a href="http://demo-cs-8770.app.github.dev:8921">m</a>')
    assert body == '<a href="https://demo-cs-8921.app.github.dev">m</a>', body


def test_a_link_off_the_box_or_without_a_port_stays(monkeypatch):
    """Only the box's own links that name a port are rewritten: another host (also one that only starts like this
    Codespace's name, or one on the forwarding domain without this Codespace's name), a loopback URL without a port
    and an already forwarded URL stay byte for byte."""
    html = ('<a href="http://example.org:8921/">a</a><a href="http://demo-cs-other.example.org:8921/">b</a>'
            '<a href="http://127.0.0.1/">c</a><a href="https://demo-cs-8770.app.github.dev/">d</a>'
            '<a href="http://other-cs-8770.app.github.dev:8921/">e</a>')
    assert _lab_page(monkeypatch, html) == html


# --- the reset's binary stacks: a failed download is the reset's failure, never hidden --------

def _binary_svc(*, available, outcomes, why=""):
    """A service whose binary channel is (un)available (with the reason `why`) and whose installs
    answer `outcomes` in order (the last repeats). Returns (svc, calls)."""
    from types import SimpleNamespace
    calls = []

    class Svc:
        BINARY_CHANNEL = "binary"

        def binary_available(self, sid):
            return (available, why)

        def install(self, sid, apply=False, source="pinned"):
            calls.append(sid)
            ok, summary = outcomes[min(len(calls), len(outcomes)) - 1]
            return SimpleNamespace(ok=ok, summary=summary, details=[])
    return Svc(), calls


_DL_FAILED = ("Binary install of 'meshcom' refused: download failed: "
              "<urlopen error [Errno -3] Temporary failure in name resolution>")


def test_a_failed_binary_download_fails_the_reset_at_once_the_lab_retries_nothing():
    # L1: the lane reads the mirror and the product retries a transfer failure itself (P1); the lab's own
    # whole-install retry is gone, so one failed install is the reset's failure.
    svc, calls = _binary_svc(available=True, outcomes=[(False, _DL_FAILED)])
    assert ops._install_binary_stacks(svc, []) == f"install meshcom (binary): {_DL_FAILED}"
    assert calls == ["meshcom"]


def test_a_binary_install_that_fails_otherwise_fails_the_reset_at_once(monkeypatch):
    refused = ("Binary install of 'meshcom' refused: the published binary was built from "
               "different commits")
    svc, calls = _binary_svc(available=True, outcomes=[(False, refused)])
    assert ops._install_binary_stacks(svc, []) == f"install meshcom (binary): {refused}"
    assert calls == ["meshcom"]


def test_without_a_binary_channel_the_reset_skips_the_binary_stacks_with_the_channels_reason():
    why = "no binary is published for amd64-trixie"
    svc, calls = _binary_svc(available=False, outcomes=[(True, "")], why=why)
    details = []
    assert ops._install_binary_stacks(svc, details) == "" and calls == []
    assert details == [f"  {sid}: binary channel unavailable ({why}) — skipped" for sid in ("meshcom", "meshtastic")]


def test_a_binary_channel_check_that_raises_skips_the_stack_with_its_error():
    svc, calls = _binary_svc(available=True, outcomes=[(True, "")])

    def raising(sid):
        raise OSError(f"no index for {sid}")
    svc.binary_available = raising
    details = []
    assert ops._install_binary_stacks(svc, details) == "" and calls == []
    assert details == [f"  {sid}: binary channel unavailable (its check failed: no index for {sid}) — skipped"
                       for sid in ("meshcom", "meshtastic")]


def test_a_failed_binary_install_shows_its_own_details_in_the_reset_output(tmp_path, monkeypatch, capsys):
    """F3: the reset's output carries the failed binary install's own details, as the daemon install's failure does
    (only its summary reached the reset before, so a failed reset showed nothing of why). Through `lhpc-testlab
    reset` in-process on a lab root; only the binary channel and its install are faked."""
    from lhpc_testlab import cli
    from lhpc_testlab.testing import stop_lab_fakes

    from lhpc.core.service_base import ActionResult
    make_lab_root(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    _no_stack_runs(monkeypatch)
    real_install = ControllerService.install

    def install(self, sid, *a, **k):
        if sid == "meshcom":
            return ActionResult(False, "Binary install of 'meshcom' failed.",
                                details=["  BINARY-STEP: the downloaded image failed its check"])
        return real_install(self, sid, *a, **k)
    monkeypatch.setattr(ControllerService, "install", install)
    monkeypatch.setattr(ControllerService, "binary_available", lambda self, sid: (True, ""))
    try:
        rc = cli.main(["reset"])
    finally:
        stop_lab_fakes(tmp_path)
    out = capsys.readouterr().out.splitlines()
    assert rc == 1 and out[0] == ("Reset failed installing a binary stack: install meshcom (binary): "
                                  "Binary install of 'meshcom' failed."), out
    assert "  BINARY-STEP: the downloaded image failed its check" in out, out
