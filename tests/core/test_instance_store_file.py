"""K6 (K6-SCOPE-v2, G1-K4B 1): an instance's settings are its own file, config/stacks/<sid>@<rid>.toml, whatever
other radios the hardware list holds: adding, disabling or removing another radio never moves an existing
instance to another store."""
import dataclasses

import pytest
import radios_fixture

from lhpc.core import radios
from lhpc.core.commands import Instance
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

R1, R3 = radios.Radio("r1", "a", "uputronics", "433", ce="ce0"), radios.Radio("r3", "b", "uputronics", "433", ce="ce1")


def _svc(tmp_path, rows):
    radios_fixture.write(tmp_path, rows)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _port(svc, rid):
    return svc.stack_config("loraham-kiss-tnc", "433", Instance(rid, band="433")).get("kiss_port")


@pytest.mark.parametrize("change", ["remove-r1", "disable-r1", "add-r1"])
def test_another_radios_change_never_moves_an_instances_store(tmp_path, change):
    before = (R3,) if change == "add-r1" else (R1, R3)
    svc = _svc(tmp_path, before)
    assert svc.save_config_bundle("kiss", values={"kiss_port": "8061"}, inst=Instance("r3", band="433")).ok
    assert (tmp_path / "config" / "stacks" / "kiss@r3.toml").is_file()
    assert _port(svc, "r3") == "8061"
    after = {"remove-r1": (R3,), "disable-r1": (dataclasses.replace(R1, enabled=False), R3), "add-r1": (R1, R3)}[change]
    svc = _svc(tmp_path, after)
    assert _port(svc, "r3") == "8061", change


def _graywolf_tnc(svc, inst):
    from lhpc.core import commands
    gw = svc.stack("graywolf").component("graywolf")
    step = next(st["argv"] for st in gw.post_steps if st.get("kind") == "exec")       # the provisioning: its TNC
    return commands.expand_argv([t for t in step if t in ("{param:tnc_host}", "{param:tnc_port}")], gw,
                                svc.stack_config("graywolf", inst.band, inst), svc.config().operator, "/rt", "/src",
                                inst.band, inst=inst)


def _kiss_port(svc, inst):
    from lhpc.core import commands
    kiss = svc.stack("kiss").component("loraham-kiss-tnc")
    argv = commands.expand_argv(kiss.run_argv, kiss, svc.stack_config("loraham-kiss-tnc", inst.band, inst),
                                svc.config().operator, "/rt", "/src", inst.band, inst=inst)
    return argv[argv.index("--kiss-port") + 1]


@pytest.mark.parametrize("saved,want", [(None, "8134"), ("9000", "9133")])
def test_k6s2_graywolfs_default_tnc_port_is_kiss_at_its_radios_effective_port(tmp_path, saved, want):
    # K6S-2 / G1-K7G (576c2f80): {port_of:kiss:8001} is the port kiss@r2 LISTENS on: its saved base + 133 (r2), else
    # the manifest's 8001 + 133.
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    r2 = Instance("r2", band="868")
    if saved:
        assert svc.save_config_bundle("kiss", values={"kiss_port": saved}, inst=r2).ok
    assert _kiss_port(svc, r2) == want
    assert _graywolf_tnc(svc, r2) == ["--tnc-host", "127.0.0.1", "--tnc-port", want]


@pytest.mark.parametrize("saved,want", [(None, "8134"), ("9000", "9133")])
def test_graywolfs_settings_show_the_tnc_port_its_start_uses(tmp_path, saved, want):
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    r2 = Instance("r2", band="868")
    if saved:
        assert svc.save_config_bundle("kiss", values={"kiss_port": saved}, inst=r2).ok
    [row] = [r for g in svc.config_param_groups("graywolf", inst=r2) for r in g["rows"] if r["name"] == "tnc_port"]
    assert (row["value"], row["default"]) == (want, want)
    # Saved as shown it stays unsaved, so it goes on following the TNC.
    assert svc.save_config_bundle("graywolf", values={"tnc_port": row["value"]}, inst=r2).ok
    assert svc.save_config_bundle("kiss", values={"kiss_port": "9001"}, inst=r2).ok
    assert _graywolf_tnc(svc, r2)[-1] == "9134"


def test_a_graywolf_tnc_port_typed_as_the_manifests_own_is_kept(tmp_path):
    # 8001 is the manifest's port, not the one the TNC on the second radio listens on: typed there, it is a choice.
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    r2 = Instance("r2", band="868")
    assert svc.save_config_bundle("graywolf", values={"tnc_port": "8001"}, inst=r2).ok
    assert _graywolf_tnc(svc, r2)[-1] == "8001"


def test_k6s2_an_explicit_graywolf_tnc_port_wins(tmp_path):
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    r2 = Instance("r2", band="868")
    assert svc.save_config_bundle("kiss", values={"kiss_port": "9000"}, inst=r2).ok
    assert svc.save_config_bundle("graywolf", values={"tnc_port": "9555"}, inst=r2).ok
    assert _graywolf_tnc(svc, r2)[-1] == "9555"


DERIVED = ("data_socket", "config_socket", "companion_port", "db", "repeater_dashboard_port", "repeater_state_dir",
           "gps_file", "cli_lock", "restart_cmd", "rf_log_path", "radio_board", "radio_usb_device")
SECRET = (("meshcore", "privatekey"), ("meshcore", "repeater_key"), ("meshcore", "dashboard_password"),
          ("reticulum", "ifac_netkey"), ("reticulum", "internet_ifac_netkey"))


def test_w384q_the_derived_rows_are_exactly_the_hidden_ones_computed_from_the_instance(tmp_path):
    from lhpc.core.service_params import _derived
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    got = {p.name for s in svc.stacks() for c in s.components
           for p in (*c.run_params, *(c.config_file.params if c.config_file else ())) if _derived(p)}
    own = {"web_port", "api_port", "mac_address",             # meshtastic's ports and MAC: own tests
           "internet_announces_new", "internet_announces_held"}      # they follow a shown row of Reticulum's: own tests
    # the hidden rows that hold a daemon panel's value: KISS's, MeshCore's and Reticulum's
    panel = {p.name for s in svc.stacks() for c in s.components if c.config_file for p in c.config_file.params if p.hidden and p.from_panel}
    assert {"power", "sf", "bw", "spreading_factor", "bandwidth"} <= panel
    assert got == set(DERIVED) | own | panel
    assert not got & {n for _s, n in SECRET}


@pytest.mark.parametrize("name", DERIVED)
def test_w384q_a_derived_row_is_refused_at_save_and_a_stored_one_is_never_read(tmp_path, name):
    import tomllib
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    r2 = Instance("r2", band="868")
    r = svc.save_config_bundle("meshcore", values={f"file_{name}": "/x/9999"}, inst=r2)
    assert not r.ok and f"{name}: derived: LHPC computes it" in " ".join(r.details), (r.summary, r.details)
    want = svc.file_config_values("meshcore", "868", r2)[name]
    cfgmod.save_stack_config(svc._paths, "meshcore", {f"file_{name}": "/x/9999"}, inst=r2)    # a hand edit
    svc._invalidate_config()
    assert svc.file_config_values("meshcore", "868", r2)[name] == want != "/x/9999"
    if name == "repeater_dashboard_port":                     # the port mismatch the review found: 8133 rendered
        assert all(w.status == "written" for w in svc.write_config_files("meshcore", "868", inst=r2))
        doc = tomllib.loads((tmp_path / "config" / "files" / "r2" / "meshcore.toml").read_text())
        assert doc["repeater"]["dashboard_port"] == 8133


@pytest.mark.parametrize("sid,name", SECRET)
def test_w384q_a_secret_hidden_row_keeps_todays_behaviour(tmp_path, sid, name):
    # DEC-W384q (2): no change in 0.14.0, OPEN to the maintainer: a saved value is stored and read as before
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    inst = Instance("r2", band="868") if sid == "meshcore" else Instance("r1", band="433")
    assert svc.save_config_bundle(sid, values={f"file_{name}": "Operator-Set-123"}, inst=inst).ok
    assert svc.file_config_values(sid, inst.band, inst)[name] == "Operator-Set-123"


@pytest.mark.parametrize("inst", [Instance("r2", band="868"), Instance("r2")], ids=["with-band", "bare"])
def test_g1_k6c_n5_an_instances_save_is_compared_with_its_own_bands_defaults(tmp_path, inst):
    # kiss@r2 (868): saving tx_freq = 868's default (869.525) stores nothing; before, it was compared with the
    # stack default band's (433.775) and stored as an override
    svc = _svc(tmp_path, radios_fixture.RADIOS)
    assert svc.save_config_bundle("kiss", values={"tx_freq": "869.525"}, inst=inst).ok
    assert "tx_freq" not in svc._stack_config_cached("kiss", "", Instance("r2"))
    assert svc.stack_config("loraham-kiss-tnc", "868", Instance("r2", band="868"))["tx_freq"] == "869.525"


def _no_radio_box(tmp_path, rows):
    if rows is not None:
        radios_fixture.write(tmp_path, rows)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


NO_RADIO = [pytest.param(None, "choose the radio hardware first", id="no-list"),
            pytest.param((R1,), "meshcore can run on no enabled radio", id="no-868"),
            pytest.param((dataclasses.replace(radios_fixture.RADIOS[1], enabled=False),),
                         "meshcore can run on no enabled radio", id="disabled"),
            pytest.param((dataclasses.replace(R1, model="nosuch"),), "the hardware list is not valid: r1", id="broken")]


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("rows,why", NO_RADIO)
def test_settings_no_radio_would_ever_read_are_refused_not_saved(tmp_path, rows, why):
    svc = _no_radio_box(tmp_path, rows)
    r = svc.save_config_bundle("meshcore", values={"file_node_name": "ABC1"})
    assert not r.ok and why in r.summary and r.data["reason"] == "no-radio" and r.next_commands == ["lhpc hardware"]
    assert not (tmp_path / "config" / "stacks" / "meshcore.toml").exists()


@pytest.mark.no_default_hardware
def test_a_disabled_radios_own_settings_and_a_source_address_still_save(tmp_path):
    svc = _no_radio_box(tmp_path, (dataclasses.replace(radios_fixture.RADIOS[1], enabled=False),))
    r = svc.save_config_bundle("meshcore", values={"file_node_name": "ABC1"}, inst=Instance("r2", band="868"))
    assert r.ok, r.details
    assert "ABC1" in (tmp_path / "config" / "stacks" / "meshcore@r2.toml").read_text()
    (tmp_path / "config" / "radios.toml").unlink()                         # no list: a source is the box's, not a radio's
    svc = _no_radio_box(tmp_path, None)
    cid = next(c.id for c in svc.stack("meshcore").components if c.source and c.source.remote)
    r = svc.save_config_bundle("meshcore", remotes={cid: "https://example.org/fork.git"})
    assert r.ok, r.details


@pytest.mark.no_default_hardware
def test_without_a_radio_the_log_switch_and_the_mesh_password_are_refused_with_the_reason(tmp_path):
    svc = _no_radio_box(tmp_path, None)
    assert "no radio for 'kiss'" in svc.set_rflog("graywolf", "off").summary
    r = svc.hmac_set_secret("meshcom", "enable")
    assert not r.ok and "choose the radio hardware first" in r.summary
    assert not svc._xr_pw_path().exists() and not list((tmp_path / "config").glob("stacks/*.toml"))
