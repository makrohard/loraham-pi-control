"""The Firewall page's rows in two groups, Running and Stopped (`stack_groups`): each stack on each of its radios stands
once, by its name and radio, in the group its own processes put it in; every direct port of the page's form is in one of
the rows, so a save keeps its tick; a group names what its rows open without a password."""
import pytest
import radios_fixture
from firewall_fixture import NET, meshtastic_svc as _svc

from lhpc.core import config, stack_groups
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService


def _groups(svc):
    view = svc.firewall_settings_view()
    return view, stack_groups.firewall(svc, view, svc.build_snapshot())


def _labels(group):
    return [r["label"] for r in group["rows"]]


def _row(groups, label):
    return next(r for g in ("running", "stopped") for r in groups[g]["rows"] if r["label"] == label)


def test_a_stack_runs_on_one_radio_and_is_stopped_on_the_other(tmp_path):
    _view, g = _groups(_svc(tmp_path, running=["r2"]))
    assert _labels(g["running"]) == ["Meshtastic @r2"]
    assert "Meshtastic @r1" in _labels(g["stopped"])
    assert [p["port"] for p in _row(g, "Meshtastic @r1")["ports"]] == [4403, 9443, 24380]
    assert [p["port"] for p in _row(g, "Meshtastic @r2")["ports"]] == [4536, 9576, 24513]


def test_a_process_that_names_no_radio_counts_for_each_radio_of_its_stack(tmp_path):
    _view, g = _groups(_svc(tmp_path, running=["r1"], radio_named=False))
    assert _labels(g["running"]) == ["Meshtastic @r1", "Meshtastic @r2"]


def test_the_rows_stand_by_radio_in_the_hardware_lists_order(tmp_path):
    svc = _svc(tmp_path)
    radios_fixture.write(tmp_path, radios_fixture.RADIOS[::-1])
    rids = [label.rpartition("@")[2] for label in _labels(_groups(svc)[1]["stopped"])]
    assert set(rids) == {"r1", "r2"} and rids == sorted(rids, reverse=True)


def test_every_direct_port_of_the_form_is_in_one_row(tmp_path):
    svc = _svc(tmp_path, running=["r1"])
    assert svc.save_config("kiss", {"kiss_host": "0.0.0.0"}, band="433").ok
    view, g = _groups(svc)
    shown = [p["id"] for name in ("running", "stopped") for r in g[name]["rows"] for p in r["ports"]]
    assert "loraham-kiss-tnc-r1.tcp-8001" in shown
    assert sorted(shown) == sorted(e["id"] for e in view["endpoints"])


@pytest.mark.parametrize("running,group", [([], "stopped"), (["r1"], "running")])
def test_a_direct_port_opened_without_a_password_is_named_by_its_group(tmp_path, running, group):
    svc = _svc(tmp_path, running=running)
    assert not any(_groups(svc)[1][name]["risks"] for name in ("running", "stopped"))
    assert svc.firewall_configure(allow_endpoints=["meshtastic-r1.tcp-4403"]).ok
    _view, g = _groups(svc)
    assert {name: g[name]["risks"] for name in ("running", "stopped")} == {
        "running": [], "stopped": [], group: ["Meshtastic @r1: port 4403 is open without a password"]}


@pytest.mark.parametrize("access,login", [("local-open-remote-auth", True), ("no-auth", False)])
def test_an_exposed_page_without_a_login_is_named_and_one_with_a_login_is_not(tmp_path, access, login):
    svc = _svc(tmp_path)
    port = svc._page_ports()["meshcom@r1"]
    config.save_stackweb_config(svc._paths, "meshcom@r1", mode="lan", port=port, scheme="https", access_mode=access,
                                allowed_cidrs=(NET,))
    _view, g = _groups(_reopened(svc))
    page, = _row(g, "MeshCom (QEMU) @r1")["pages"]
    assert (page["port"], page["state"], page["login"]) == (port, "open", login)
    assert g["stopped"]["risks"] == ([] if login else [f"MeshCom (QEMU) @r1: port {port} is open without a password"])


def test_a_page_has_a_name_unless_it_is_the_stacks_own_only_page(tmp_path):
    _view, g = _groups(_svc(tmp_path))
    assert [p["name"] for p in _row(g, "Meshtastic @r1")["pages"]] == [""]
    assert [p["name"] for p in _row(g, "Reticulum (RNS) @r2")["pages"]] == ["MeshChat"]
    assert [p["name"] for p in _row(g, "MeshCore (OpenHop) @r2")["pages"]] == ["MeshCore Web UI", "openHop repeater dashboard"]


def test_a_page_that_is_not_exposed_is_open_ahead_only_while_the_console_is_exposed(tmp_path):
    assert {p["state"] for r in _groups(_svc(tmp_path))[1]["stopped"]["rows"] for p in r["pages"]} == {"ahead"}
    config.save_webserver_config(Paths(runtime_root=tmp_path), remote_exposed=False, bind="127.0.0.1")
    _view, g = _groups(_svc(tmp_path, exposed=False))
    assert {p["state"] for r in g["stopped"]["rows"] for p in r["pages"]} == {"closed"} and g["console"] is None


def test_an_opened_port_of_no_listed_page_is_kept_apart(tmp_path):
    svc = _svc(tmp_path)
    assert _groups(svc)[1]["other"] == []
    config.save_stackweb_config(svc._paths, "meshcom@r9", mode="lan", port=9999, scheme="https",
                                access_mode="auth-everywhere", allowed_cidrs=(NET,))
    _view, g = _groups(_reopened(svc))
    assert [p["port"] for p in g["other"]] == [9999] and g["console"]["port"] == 8443


def _reopened(svc):
    return ControllerService(system=svc._system, paths=svc._paths)
