"""An optional component's auto-start tick is per radio (Q-09 C). It is saved in the instance's own file
(`<stack>@<rid>.toml`), and that radio's start plan, Settings rows, GPS gate and receiver claim, source locks and restart
read it from there. Another radio of the same stack is unaffected, and a tick left in the old stack-wide file is read by
no radio. A box without a hardware list keeps its one stack-wide file."""
from __future__ import annotations

import tomllib

import pytest
import radios_fixture

from lhpc.core import config as cfgmod
from lhpc.core import gps as gpsmod
from lhpc.core import instances, radio_start, radios, reslock
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

ROWS = (radios.Radio("r1", "low", "loraham", "433"), radios.Radio("r2", "high", "loraham", "868"),
        radios.Radio("r3", "stick", "meshstick-1262", "868", usb_serial="MSTICK01"))
READY = {f"/fake/state/loraham/loraconf-{r}.sock": f"STATUS RADIO=READY ID={r} BOUND=- TXMODE=MANAGED\n".encode()
         for r in ("r1", "r2", "r3")}
SERIAL = "loraham-kiss-serial"


@pytest.fixture
def box(tmp_path, monkeypatch):
    def make(rows=ROWS):
        if rows:
            radios_fixture.write(tmp_path, rows)
        (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
        for name, value in (("hardware_configured", lambda self: True), ("install_blocker", lambda self, c: ""),
                            ("is_built", lambda self, c: True), ("_source_present", lambda self, c: True),
                            ("_verify_band_up", lambda self, b: True)):
            monkeypatch.setattr(ControllerService, name, value)
        monkeypatch.setattr(radio_start, "verify_identity", lambda svc, rid: "")
        return ControllerService(system=FakeSystem(unix_replies=READY).system, paths=Paths(runtime_root=tmp_path))
    return make


def _inst(svc, key):
    return instances.parse_target(svc, key, "start")[1]


def _tick(svc, sid, rid, comp, **values):
    res = svc.save_config_bundle(sid, values={f"autostart_{comp}": "on", **values}, inst=_inst(svc, f"{sid}@{rid}"))
    assert res.ok, (res.summary, res.details)


def _untick(svc, sid, rid, comp):
    res = svc.save_config_bundle(sid, values={f"autostart_{comp}": ""}, inst=_inst(svc, f"{sid}@{rid}"))
    assert res.ok, (res.summary, res.details)


def _plan(svc, sid, rid=""):
    res = svc.run_action("start", sid, inst=_inst(svc, f"{sid}@{rid}") if rid else None, apply=False)
    return res, "\n".join(res.details)


def _stored(tmp_path, name):
    p = tmp_path / "config" / "stacks" / name
    return tomllib.loads(p.read_text()) if p.exists() else {}


def test_a_tick_on_one_radio_starts_that_radios_component_only(box):
    svc = box()
    _tick(svc, "kiss", "r1", SERIAL)
    assert f"[start] {SERIAL}" in _plan(svc, "kiss", "r1")[1]
    assert f"[start] {SERIAL}" not in _plan(svc, "kiss", "r2")[1]


def test_the_tick_is_saved_in_the_radios_own_file(box, tmp_path):
    svc = box()
    _tick(svc, "kiss", "r1", SERIAL)
    _untick(svc, "meshcore", "r3", "meshcore-webui")        # default-on: its untick is what is stored
    assert _stored(tmp_path, "kiss@r1.toml").get(f"autostart_{SERIAL}") == "on"
    assert _stored(tmp_path, "meshcore@r3.toml").get("autostart_meshcore-webui") == "off"
    for other, key in (("kiss@r2.toml", SERIAL), ("kiss.toml", SERIAL), ("meshcore@r2.toml", "meshcore-webui"),
                       ("meshcore.toml", "meshcore-webui")):
        assert f"autostart_{key}" not in _stored(tmp_path, other), other


def test_a_tick_left_in_the_stack_wide_file_is_read_by_no_radio(box, tmp_path):
    svc = box()
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "kiss", {f"autostart_{SERIAL}": "on"})
    for rid in ("r1", "r2"):
        assert f"[start] {SERIAL}" not in _plan(svc, "kiss", rid)[1], rid


def test_the_settings_rows_show_a_radios_own_tick(box):
    svc = box()
    _tick(svc, "kiss", "r1", SERIAL)

    def ticked(rid):
        return next(o for o in svc.config_view("kiss", rid=rid)["optional"] if o["id"] == SERIAL)["autostart"]
    assert (ticked("r1"), ticked("r2")) == (True, False)


@pytest.mark.no_default_hardware                     # the list is really absent (conftest's baseline list off)
def test_a_box_without_a_hardware_list_still_shows_an_older_versions_tick(tmp_path):
    cfgmod.save_stack_config(Paths(runtime_root=tmp_path), "kiss", {f"autostart_{SERIAL}": "on"})
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert next(o for o in svc.config_view("kiss")["optional"] if o["id"] == SERIAL)["autostart"] is True
    assert not svc.save_config_bundle("kiss", values={f"autostart_{SERIAL}": "off"}).ok      # no radio would read it
    assert _stored(tmp_path, "kiss.toml").get(f"autostart_{SERIAL}") == "on"


def _gps_on(svc, monkeypatch, device):
    for rid in ("r1", "r2"):
        assert svc.save_config_bundle("reticulum", values={"use_gps": "on"}, inst=_inst(svc, f"reticulum@{rid}")).ok
    cfgmod.save_gps(svc._paths, source="nmea", device=device, nmea_baud="9600")
    svc._invalidate_config()
    monkeypatch.setattr(gpsmod, "gpsd_owns_device", lambda d, h, po, timeout=3.0: (False, "free"))


def test_only_the_radio_whose_sideband_is_ticked_is_gated_on_gps(box, monkeypatch):
    svc = box()
    _gps_on(svc, monkeypatch, "/dev/lhpc-test-missing-receiver")       # a plan that cannot resolve: refused
    _tick(svc, "reticulum", "r2", "sideband")
    assert svc.gps_block("reticulum", _inst(svc, "reticulum@r2"))[0]
    assert svc.gps_block("reticulum", _inst(svc, "reticulum@r1")) == ("", [])


def _start_lock_keys(svc, key):
    seen, orig = [], svc._lifecycle_lock_keys

    def spy(*a, **k):
        seen.append(orig(*a, **k))
        raise reslock.ResourceBusy("probe", {"operation": "probe"})
    svc._lifecycle_lock_keys = spy
    res = svc.start(key.partition("@")[0], inst=_inst(svc, key), apply=True)
    svc._lifecycle_lock_keys = orig
    assert not res.ok and "busy" in res.summary, res.summary
    return seen[0]


def test_a_start_claims_the_receiver_and_locks_the_sources_of_its_own_radios_ticks(box, monkeypatch):
    svc = box()
    _gps_on(svc, monkeypatch, "/dev/null")
    _tick(svc, "reticulum", "r2", "sideband")
    claim = "claim." + svc._gps_device_claim("reticulum", _inst(svc, "reticulum@r2"))
    source = reslock.source_lock_key("src/sideband")
    r2, r1 = _start_lock_keys(svc, "reticulum@r2"), _start_lock_keys(svc, "reticulum@r1")
    assert claim != "claim." and claim in r2 and source in r2, r2
    assert claim not in r1 and source not in r1, r1


def test_a_restart_brings_back_by_name_only_what_its_radio_does_not_tick(box, tmp_path, monkeypatch):
    svc = box()
    _tick(svc, "kiss", "r1", SERIAL)
    rows = {4000 + n: ["socat", "-d", "-d", f"PTY,link={tmp_path}/state/{rid}/loraham_kiss,raw,echo=0,waitslave,mode=666",
                       f"TCP:127.0.0.1:{8000 + n}"] for n, rid in ((1, "r1"), (2, "r2"))}
    monkeypatch.setattr(svc._system.procfs, "cmdlines", lambda: rows)

    def restarted(rid):
        res = svc.run_action("restart", "kiss", inst=_inst(svc, f"kiss@{rid}"), apply=False)
        assert res.ok, res.summary
        return res.data.get("optional_restarted")
    assert (restarted("r1"), restarted("r2")) == ([], [SERIAL])


WEBUI = "meshcore-webui"


def _meshcore(box):
    """The box with a node name saved on both 868 radios (meshcore's identity: its start refuses without one)."""
    svc = box()
    for rid in ("r2", "r3"):
        assert svc.save_config_bundle("meshcore", values={"file_node_name": f"N{rid}"},
                                      inst=_inst(svc, f"meshcore@{rid}")).ok
    return svc


def test_the_web_ui_starts_with_meshcore_when_no_tick_is_saved(box):
    # His word 11-21 (Q10): each mode auto-starts its own web UI. Red before: no "[start] meshcore-webui".
    svc = _meshcore(box)
    res, plan = _plan(svc, "meshcore", "r3")
    assert res.ok and f"[start] {WEBUI}" in plan, plan


def test_an_untick_is_stored_as_off_for_that_radio_and_a_re_tick_removes_it(box, tmp_path):
    # Only a deviation from the default is stored. Red before: the untick stored nothing (absent = off).
    svc = _meshcore(box)
    _untick(svc, "meshcore", "r3", WEBUI)
    assert _stored(tmp_path, "meshcore@r3.toml").get(f"autostart_{WEBUI}") == "off"
    assert f"[start] {WEBUI}" not in _plan(svc, "meshcore", "r3")[1]
    assert f"[start] {WEBUI}" in _plan(svc, "meshcore", "r2")[1]           # the other radio keeps the default
    _tick(svc, "meshcore", "r3", WEBUI)
    assert f"autostart_{WEBUI}" not in _stored(tmp_path, "meshcore@r3.toml")
    assert f"[start] {WEBUI}" in _plan(svc, "meshcore", "r3")[1]


def test_a_reset_of_the_radios_settings_brings_the_default_back(box, tmp_path, monkeypatch, capsys):
    # The off round trip through the CLI: `lhpc config meshcore@r3 --reset --yes` clears r3's untick only.
    from lhpc.adapters.cli.main import main
    svc = _meshcore(box)
    _tick(svc, "kiss", "r1", SERIAL)
    _untick(svc, "meshcore", "r3", WEBUI)
    _untick(svc, "meshcore", "r2", WEBUI)
    before = {n: (tmp_path / "config" / "stacks" / n).read_bytes() for n in ("meshcore@r2.toml", "kiss@r1.toml")}
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["config", "meshcore@r3", "--reset", "--yes"]) == 0, capsys.readouterr().out
    assert f"autostart_{WEBUI}" not in _stored(tmp_path, "meshcore@r3.toml")
    svc = ControllerService(system=FakeSystem(unix_replies=READY).system, paths=Paths(runtime_root=tmp_path))
    assert svc.save_config_bundle("meshcore", values={"file_node_name": "Nr3"}, inst=_inst(svc, "meshcore@r3")).ok
    assert f"[start] {WEBUI}" in _plan(svc, "meshcore", "r3")[1]        # (the reset cleared the node name too)
    assert {n: (tmp_path / "config" / "stacks" / n).read_bytes() for n in before} == before


def test_a_default_off_component_keeps_absent_as_off_and_stores_its_tick(box, tmp_path):
    # Regression guard (green before): the default-off case is as it was.
    svc = box()
    assert f"[start] {SERIAL}" not in _plan(svc, "kiss", "r1")[1]
    _tick(svc, "kiss", "r1", SERIAL)
    assert _stored(tmp_path, "kiss@r1.toml").get(f"autostart_{SERIAL}") == "on"
    _untick(svc, "kiss", "r1", SERIAL)
    assert f"autostart_{SERIAL}" not in _stored(tmp_path, "kiss@r1.toml")
