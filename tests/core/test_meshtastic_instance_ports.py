"""DEC-W384cs: meshtastic@rN's meshtasticd listens on its own instance's ports, the ones every LHPC part already
expects (endpoints, claims, firewall rows, the proxy upstream, `lhpc meshtastic@rN`: {port:4403}/{port:9443}). The
rendered meshtasticd.yaml carries General.APIPort and Webserver.Port of the instance (meshtasticd v2.7.26 reads them:
PortduinoGlue.cpp :1056-1059 APIPort without -p, :1007 Webserver.Port); both are derived, never operator-settable.
Before, every instance's file said 9443 and no APIPort (4403), so meshtastic@r2 bound r1's ports."""
import re

import pytest
import radios_fixture
import yaml

from lhpc.core import config as cfgmod
from lhpc.core import instances
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path):
    radios_fixture.write(tmp_path)                    # the LoRaHAM list: r1 on 433, r2 on 868
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _rendered(svc, tmp_path, rid):
    inst = instances.copy_of(svc, "meshtastic", rid)[0]
    assert all(w.status == "written" for w in svc.write_config_files("meshtastic", inst.band, inst=inst))
    doc = yaml.safe_load((tmp_path / "config" / "files" / rid / "meshtasticd.yaml").read_text())
    return inst, doc


@pytest.mark.parametrize("rid, api, web", [("r1", 4403, 9443), ("r2", 4536, 9576)])
def test_each_instances_meshtasticd_listens_on_its_own_endpoint_ports(tmp_path, rid, api, web):
    svc = _svc(tmp_path)
    inst, doc = _rendered(svc, tmp_path, rid)
    assert (doc["General"].get("APIPort"), doc["Webserver"].get("Port")) == (api, web)
    comp = svc.stack("meshtastic").main_component
    ports = sorted(int(e.address.rpartition(":")[2]) for e in instances.endpoints_for(comp.endpoints, inst))
    assert ports == sorted((api, web))                  # the readiness endpoint is the port the file makes it bind


def test_the_ports_are_derived_a_save_is_refused_and_a_stored_value_never_read(tmp_path):
    svc = _svc(tmp_path)
    r2 = instances.copy_of(svc, "meshtastic", "r2")[0]
    for name in ("api_port", "web_port"):
        r = svc.save_config_bundle("meshtastic", values={f"file_{name}": "5000"}, inst=r2)
        assert not r.ok and f"{name}: derived: LHPC computes it" in " ".join(r.details), (r.summary, r.details)
    cfgmod.save_stack_config(svc._paths, "meshtastic", {"file_api_port": "5000", "file_web_port": "5001"}, inst=r2)
    svc._invalidate_config()                            # a hand edit of the instance's store
    _inst, doc = _rendered(svc, tmp_path, "r2")
    assert (doc["General"]["APIPort"], doc["Webserver"]["Port"]) == (4536, 9576)


# ---- each radio's own node number (plan MT v6 §3.7, M2d): General.MACAddress from {instance_mac} ------------------

MACHINE_ID = "0123456789abcdef0123456789abcdef\n"
R2_MAC = "02:3D:35:E6:AC:9F"                 # 02: + sha256(MACHINE_ID stripped + "r2")[:5]: pinned, a change renumbers r2
R1_MAC = "02:ED:F8:ED:00:3F"                 # 02: + sha256(MACHINE_ID stripped + "r1")[:5]: r1 without Bluetooth
HCI0 = "/sys/class/bluetooth/hci0"           # meshtasticd's own MAC source when its YAML sets none (a Pi has it)


def _mac_svc(tmp_path, machine_id=MACHINE_ID, rows=None, bluetooth=True):
    radios_fixture.write(tmp_path, rows or radios_fixture.RADIOS)
    files = {"/etc/machine-id": machine_id} if machine_id is not None else {}
    return ControllerService(system=FakeSystem(files=files, paths={HCI0} if bluetooth else set()).system,
                             paths=Paths(runtime_root=tmp_path))


def test_a_further_radio_gets_its_own_stable_locally_administered_mac_and_r1_none(tmp_path):
    # without a MACAddress r2 would share r1's node number
    from lhpc.core import commands
    svc = _mac_svc(tmp_path)
    r1 = _rendered(svc, tmp_path, "r1")[1]["General"]
    assert r1["APIPort"] == 4403 and "MACAddress" not in r1                           # r1: the Bluetooth MAC, as before
    mac = _rendered(svc, tmp_path, "r2")[1]["General"]["MACAddress"]
    assert mac == R2_MAC == _rendered(svc, tmp_path, "r2")[1]["General"]["MACAddress"]   # stable across renders
    assert re.fullmatch(r"02(:[0-9A-F]{2}){5}", mac)                                  # locally administered unicast
    macs = {commands.instance_mac(MACHINE_ID.strip(), f"r{n}") for n in range(2, 65)}
    assert len(macs) == 63 and commands.instance_mac("another-box", "r2") != mac       # per radio, per box
    assert commands.instance_mac(MACHINE_ID.strip(), "") == commands.instance_mac("", "r2") == ""


def test_r1_on_a_host_without_bluetooth_gets_its_own_mac(tmp_path):
    # without Bluetooth meshtasticd finds no MAC and refuses to start ("Blank MAC Address not allowed!"): r1 gets one
    svc = _mac_svc(tmp_path, bluetooth=False)
    mac = _rendered(svc, tmp_path, "r1")[1]["General"]["MACAddress"]
    assert mac == R1_MAC == _rendered(svc, tmp_path, "r1")[1]["General"]["MACAddress"]   # stable across renders
    assert re.fullmatch(r"02(:[0-9A-F]{2}){5}", mac) and mac != R2_MAC                # locally administered, own node
    assert _rendered(svc, tmp_path, "r2")[1]["General"]["MACAddress"] == R2_MAC          # r2 as on any host


def test_r1_keeps_an_active_mac_line_of_its_base_and_r2_gets_its_own(tmp_path):
    # on a Bluetooth host, a base that sets General.MACAddress (the lab's simulated radio does): r1's blank value keeps
    # that line; removing
    # it left meshtasticd without a MAC ("Blank MAC Address not allowed!": it does not start)
    from lhpc.core import manifest
    base = tmp_path / "state" / "meshtasticd-mac.yaml"
    base.parent.mkdir(parents=True)
    shipped = (manifest.default_manifest_path().parent / "bases" / "meshtasticd.yaml").read_text()
    base.write_text(shipped.replace("#  MACAddress: AA:BB:CC:DD:EE:FF\n", "  MACAddress: 02:4C:48:50:00:01\n", 1))
    m = tmp_path / "manifest.toml"
    text = manifest.default_manifest_path().read_text()
    line = 'base = "{asset}/bases/meshtasticd.yaml"'
    assert text.count(line) == 1
    m.write_text(text.replace(line, 'base = "{runtime}/state/meshtasticd-mac.yaml"'))
    radios_fixture.write(tmp_path, radios_fixture.RADIOS)
    system = FakeSystem(files={"/etc/machine-id": MACHINE_ID}, paths={HCI0}).system
    svc = ControllerService(manifest_path=m, system=system,
                            paths=Paths(runtime_root=tmp_path))
    assert _rendered(svc, tmp_path, "r1")[1]["General"].get("MACAddress") == "02:4C:48:50:00:01"
    assert _rendered(svc, tmp_path, "r2")[1]["General"]["MACAddress"] == R2_MAC


def test_without_a_machine_id_the_key_is_left_out(tmp_path):
    general = _rendered(_mac_svc(tmp_path, machine_id=None), tmp_path, "r2")[1]["General"]
    assert general["APIPort"] == 4536 and "MACAddress" not in general


@pytest.mark.parametrize("backend", ["daemon", "spi"])
def test_the_mac_is_written_on_both_backends(tmp_path, backend):
    svc = _mac_svc(tmp_path)
    radios_fixture.reticulum_backend(tmp_path, ["r2"], backend, sid="meshtastic")
    assert _rendered(svc, tmp_path, "r2")[1]["General"]["MACAddress"] == R2_MAC


def test_the_mac_is_derived_a_save_is_refused_and_a_stored_value_never_read(tmp_path):
    svc = _mac_svc(tmp_path)
    r2 = instances.copy_of(svc, "meshtastic", "r2")[0]
    r = svc.save_config_bundle("meshtastic", values={"file_mac_address": "02:00:00:00:00:01"}, inst=r2)
    assert not r.ok and "mac_address: derived: LHPC computes it" in " ".join(r.details), (r.summary, r.details)
    cfgmod.save_stack_config(svc._paths, "meshtastic", {"file_mac_address": "02:00:00:00:00:01"}, inst=r2)
    svc._invalidate_config()
    assert _rendered(svc, tmp_path, "r2")[1]["General"]["MACAddress"] == R2_MAC
