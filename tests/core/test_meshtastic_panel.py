"""Meshtastic's daemon panel (plan MT v6 §3.5, §3.8, T9): on the daemon backend a radio's "Daemon radio parameters"
panel shows Meshtastic's LongFast values, its radio rows greyed: the bridge is their one runtime applier (SET +
read-back). LHPC sends TXMODE and the LBT rows once at the start, never the radio rows or POWER, and there is no Apply
live. The panel's POWER is the bridge's TX power ceiling (`--max-power {daemon:power}`), fixed at the bridge's start.
On `backend = spi` there is no panel. Box H: r1 loraham 433, r2 loraham 868 (SPI), r3 CH341-RFM98 433 and r4 PineDio
868 (USB)."""
from __future__ import annotations

import radios_fixture

from lhpc.core import commands, daemon_params, instances, radio_start
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

READY = {f"/tmp/loraconf-{r}.sock": f"STATUS RADIO=READY ID={r} BOUND=- TXMODE=MANAGED\n".encode()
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
    # red-before (df0dbce9): {} — Meshtastic had no daemon panel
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
    # the LBT rows of the other stacks keep the daemon's base
    assert [(daemon_params.default_value(s, "868", "CADWAIT"), daemon_params.default_value(s, "868", "CADTXAFTERTIMEOUT"))
            for s in ("meshtastic", "kiss", "meshcom")] == [("1000", "1"), ("1500", "0"), ("1500", "0")]


# ---- the start's apply, Apply live --------------------------------------------------------------------------------------

def test_the_start_sends_txmode_and_the_lbt_rows_never_a_radio_row_or_power(tmp_path):
    svc, fake = _svc(tmp_path)
    assert svc.save_daemon_params("meshtastic", {"POWER": "12", "CADIDLE": "60"}, rid="r4").ok
    lines, _tx_ok, gate = svc._apply_stack_daemon_params("meshtastic", "868", "r4")
    # red-before (df0dbce9): no line, {} — nothing applied for a stack that was no daemon client
    assert gate == "" and "  [ok] 868: TXMODE already MANAGED" in lines, lines    # the daemon's STATUS has it already
    assert _sets(fake) == {"TXQUEUE": "1", "CADMONITOR": "0", "CADRSSI": "-90", "CADWAIT": "1000", "CADIDLE": "60",
                           "CADTXAFTERTIMEOUT": "1"}, lines
    assert {p for p, _d in fake.sent} == {"/tmp/loraconf-r4.sock"}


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
    argv = commands.expand_argv(comp.run_argv, comp, svc.stack_config(comp.id, "868", inst), None, "/rt", "/src", "868",
                                inst=inst, daemon=daemon)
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
