"""Meshtastic's daemon panel (plan MT v6 §3.5, §3.8, T9): on the daemon backend a radio's "Daemon radio parameters"
panel shows Meshtastic's LongFast values, its radio rows greyed: the bridge is their one runtime applier (SET +
read-back). LHPC sends TXMODE and the LBT rows once at the start, never the radio rows or POWER, and there is no Apply
live. The panel's POWER is the bridge's TX power ceiling (`--max-power {daemon:power}`), fixed at the bridge's start.
On `backend = spi` there is no panel. The list: r1 loraham 433, r2 loraham 868 (SPI), r3 CH341-RFM98 433 and r4
PineDio 868 (USB). The start's SETs through the public start: tests/cli/test_stack_start_instance.py."""
from __future__ import annotations

import radios_fixture

from lhpc.core import commands, daemon_params, instances, radio_start
from lhpc.core.config import Config
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

READY = {f"/fake/state/loraham/loraconf-{r}.sock": f"STATUS RADIO=READY ID={r} BOUND=- TXMODE=MANAGED\n".encode()
         for r in ("r3", "r4")}
RADIO_ROWS = ("FREQ", "SF", "BW", "CR", "CRC", "LDRO", "PREAMBLE", "SYNC")


def _svc(tmp_path):
    radios_fixture.write(tmp_path, radios_fixture.BOX_H)
    fake = FakeSystem(unix_replies=READY)
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path)), fake


def _rows(svc, rid):
    view = svc.daemon_params_view("meshtastic", rid=rid)
    assert view, f"no daemon panel of meshtastic on {rid}"
    return {r["name"]: r for r in view["rows"]}


def _sets(fake):
    """{PARAM: value} of every `SET PARAM=value` sent, in the order sent (each param once)."""
    out = {}
    for _path, data in fake.sent:
        line = data.decode().strip()
        if line.startswith("SET "):
            name, _, value = line[4:].partition("=")
            assert name not in out, (name, fake.sent)
            out[name] = value
    return out


# ---- the panel --------------------------------------------------------------------------------------------------------

def test_the_panel_shows_on_a_daemon_radio_and_none_on_spi(tmp_path):
    svc, _fake = _svc(tmp_path)
    view = svc.daemon_params_view("meshtastic", rid="r4")
    assert view and (view["app_applied"], view["save_only"], view["can_apply"]) == (True, False, False), view
    assert svc.daemon_params_view("meshtastic", rid="r2") == {}           # an unsaved SPI radio: spi until its start
    radios_fixture.reticulum_backend(tmp_path, ["r4"], "spi", sid="meshtastic")
    assert svc.daemon_params_view("meshtastic", rid="r4") == {}
    refused = svc.save_daemon_params("meshtastic", {"CADWAIT": "900"}, rid="r4")
    assert not refused.ok and "meshtastic@r4 uses backend spi: its radio settings are on its Config page" in \
        refused.summary, refused.summary


def test_the_panel_starts_from_longfast_with_the_radio_rows_greyed(tmp_path):
    svc, _fake = _svc(tmp_path)
    r4, r3 = _rows(svc, "r4"), _rows(svc, "r3")
    assert {n: r4[n]["value"] for n in (*RADIO_ROWS, "POWER", "TXMODE", "CADWAIT", "CADTXAFTERTIMEOUT")} == {
        "FREQ": "869.525", "SF": "11", "BW": "250.0", "CR": "5", "CRC": "1", "LDRO": "AUTO", "PREAMBLE": "16",
        "SYNC": "0x2B", "POWER": "14", "TXMODE": "MANAGED", "CADWAIT": "1000", "CADTXAFTERTIMEOUT": "1"}
    assert r3["FREQ"]["value"] == "433.875"
    assert sorted(n for n, r in r4.items() if r["app_owned"]) == sorted(("MODE", *RADIO_ROWS))


# ---- Apply live -----------------------------------------------------------------------------------------------------

def test_apply_live_is_refused_while_it_runs(tmp_path, monkeypatch):
    svc, fake = _svc(tmp_path)
    monkeypatch.setattr(radio_start, "radio_dependents", lambda svc, band, inst=None: ["meshtastic@r4"])
    assert radio_start.radio_clients(svc, "r4", "meshtastic") == ([], True)
    assert svc.daemon_params_view("meshtastic", rid="r4")["can_apply"] is False
    refused = svc.apply_daemon_params("meshtastic", rid="r4")
    assert not refused.ok and ("meshtastic@r4's daemon parameters apply at its next start: its bridge sets the radio, "
                               "LHPC sends TXMODE and the LBT rows once before it") in refused.summary, refused.summary
    assert _sets(fake) == {}


# ---- the bridge's ceiling ---------------------------------------------------------------------------------------------

def test_the_bridge_is_launched_with_the_panels_power_as_its_ceiling(tmp_path):
    svc, _fake = _svc(tmp_path)
    assert svc.save_daemon_params("meshtastic", {"POWER": "12"}, rid="r4").ok
    comp = svc.stack("meshtastic").component("meshtastic-bridge")
    inst = instances.copy_of(svc, "meshtastic", "r4")[0]
    daemon = radio_start.daemon_values(svc, "meshtastic", inst)
    argv = commands.expand_argv(comp.run_argv, comp, svc.stack_config(comp.id, "868", inst), Config().operator,
                                "/rt", "/src", "868", inst=inst, daemon=daemon)
    assert daemon == {"power": "12"} and argv[argv.index("--max-power") + 1] == "12", argv


def test_a_power_saved_while_the_bridge_runs_is_raised_with_a_restart_or_refused_when_lower(tmp_path, monkeypatch):
    svc, _fake = _svc(tmp_path)
    assert svc.save_daemon_params("meshtastic", {"POWER": "11"}, rid="r4").ok
    monkeypatch.setattr(radio_start, "radio_dependents", lambda svc, band, inst=None: ["meshtastic@r4"])
    assert radio_start.running_ceiling_stacks(svc, "r4") == ["meshtastic"]
    low = svc.save_daemon_params("meshtastic", {"POWER": "9"}, rid="r4")
    assert not low.ok and ("meshtastic@r4 runs with its TX power ceiling at 11 dBm, and a lower POWER takes effect "
                           "only with a restart: stop it (lhpc stack stop meshtastic@r4), save, then start it"
                           ) in low.summary, low.summary
    assert svc._daemon_param_applies("meshtastic", "r4")["POWER"] == "11"     # nothing saved
    assert svc.save_daemon_params("meshtastic", {"POWER": "13"}, rid="r4").ok
    marker = svc.restart_required("meshtastic@r4")
    assert marker and "dp_POWER" in str(marker), marker


def test_the_panel_takes_only_a_power_its_bridge_starts_with(tmp_path):
    """The bridge starts with a --max-power of 1 to 17 only. r3's SX127x begins at 2, r4's SX1262 itself takes 0 to 20."""
    svc, _fake = _svc(tmp_path)
    assert {rid: _rows(svc, rid)["POWER"]["num"] for rid in ("r3", "r4")} == {
        "r3": {"min": "2", "max": "17"}, "r4": {"min": "1", "max": "17"}}
    for rid, power in (("r4", "0"), ("r4", "18"), ("r4", "20"), ("r4", "22"), ("r3", "1"), ("r3", "18"), ("r3", "20")):
        res = svc.save_daemon_params("meshtastic", {"POWER": power}, rid=rid)
        assert not res.ok and "17 dBm for Meshtastic" in res.summary, (rid, power, res.summary)
        assert "POWER" not in radio_start.instance_dp(svc, "meshtastic", rid), (rid, power)
    for rid, power in (("r4", "1"), ("r4", "17"), ("r3", "2"), ("r3", "17")):
        assert svc.save_daemon_params("meshtastic", {"POWER": power}, rid=rid).ok, (rid, power)
    assert svc.save_daemon_params("daemon", {"POWER": "20"}, rid="r4").ok      # the radio's own: what its chip takes


def test_an_emptied_power_is_refused_where_the_radios_own_does_not_start_the_bridge(tmp_path):
    """Without a POWER of its own Meshtastic gets the radio's: 18 would be saved and then refused at the start."""
    svc, _fake = _svc(tmp_path)
    assert svc.save_daemon_params("daemon", {"POWER": "18"}, rid="r4").ok
    assert svc.save_daemon_params("meshtastic", {"POWER": "10"}, rid="r4").ok
    for values in ({"POWER": ""}, radio_start.reset_values(svc, "meshtastic", "r4")):          # emptied; Reset to defaults
        res = svc.save_daemon_params("meshtastic", values, rid="r4")
        assert not res.ok and "1 to 17 dBm for Meshtastic" in res.summary and "radio's own 18 dBm" in res.summary, res.summary
        assert radio_start.instance_dp(svc, "meshtastic", "r4")["POWER"] == "10"
    other = daemon_params.LBT_PARAMS[0]                                                        # a save without POWER
    value = daemon_params.default_value("meshtastic", "868", other)
    assert svc.save_daemon_params("meshtastic", {other: value}, rid="r4").ok
    assert svc.save_daemon_params("daemon", {"POWER": "14"}, rid="r4").ok
    assert svc.save_daemon_params("meshtastic", {"POWER": ""}, rid="r4").ok
    assert svc._daemon_param_applies("meshtastic", "r4")["POWER"] == "14"
