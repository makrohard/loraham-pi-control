"""MeshCore's per-radio `backend`: `daemon` (the default, any radio) or `spi` (openHop's own SX1262 driver, a HAT or a USB
stick). The backend decides the claims, the requirements, the daemon dependency and the `[radio]` keys of the host's file.
Radios: r1 the Waveshare HAT, r2 a PINE64 stick known by its USB port, r3 an equal one known by its serial, all 868; r4 a
LoRaHAM board (SX127x) on 433, whose pins fit beside the HAT's."""
from __future__ import annotations

import contextlib
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import radios_fixture

from lhpc.core import instances, radio_start, radios, spi_mode, usb_access
from lhpc.core.model import ResourceMode
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

ROWS = (radios.Radio("r1", "hat", "waveshare-sx1262", "868"),
        radios.Radio("r2", "stick", "pinedio-usb-1262", "868", usb_port="1-1"),
        radios.Radio("r3", "stick 2", "pinedio-usb-1262", "868", usb_serial="PINE0003"),
        radios.Radio("r4", "board", "loraham", "433"))
BAND = {r.id: r.band for r in ROWS}
NODE, DAEMON, RNS, MESHTASTIC = (("meshcore", "meshcore-node"), ("daemon", "loraham-daemon"), ("reticulum", "rns"),
                                 ("meshtastic", "meshtastic"))
DAEMON_SIDE = [("loraham.daemon-socket.{radio:868}", "consumer"), ("loraham.profile.868", "requirement")]
RADIO = ("loraham.radio.{radio:868}", "exclusive")
BUS = [("spi.bus.0", "exclusive"), ("spi.bus.0.unlocked", "exclusive")]


def _argv(root, cid, rid):
    return {"loraham-daemon": ["loraham_daemon", "--radio", BAND[rid], "--id", rid], "rns": ["loraham-rns-node"],
            "meshtastic": ["meshtasticd"],
            "meshcore-node": ["python", "-m", "meshcore_host", f"{root}/config/files/{rid}/meshcore.toml"]}[cid]


@contextlib.contextmanager
def _box(tmp_path, *running, spi=("r1", "r2", "r3"), rows=ROWS):
    """The box with MeshCore, Reticulum and Meshtastic on backend `spi` on the radios `spi`, on the daemon elsewhere, and
    `running` ((stack, component), radio) as real sleep processes with their launch records."""
    radios_fixture.write(tmp_path, rows)
    for sid in ("meshcore", "reticulum", "meshtastic"):
        radios_fixture.reticulum_backend(tmp_path, spi, "spi", sid=sid)
        radios_fixture.reticulum_backend(tmp_path, [r.id for r in rows if r.id not in spi], "daemon", sid=sid)
    procs = [subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
             for _ in running]
    try:
        table = {p.pid: _argv(tmp_path, who[1], rid) for p, (who, rid) in zip(procs, running)}
        svc = ControllerService(system=FakeSystem(cmdlines_data=table).system, paths=Paths(runtime_root=tmp_path))
        for p, ((sid, cid), rid) in zip(procs, running):
            stk = svc.stack(sid)
            assert svc._lifecycle().record_launch(stk, stk.component(cid), p.pid, band=BAND[rid], extra={"rid": rid})
        yield svc
    finally:
        for p in procs:
            p.kill()
            p.wait(timeout=5)


@pytest.fixture
def plugged_in(monkeypatch):
    def there(text):
        return usb_access.Field(usb_access.Probe.PRESENT, text)
    none = usb_access.Field(usb_access.Probe.ABSENT)
    found = tuple(usb_access.UsbDevice(p, there("1a86"), there("5512"), there("1"), there(p[2:]), there(a), none,
                                       there(serial) if serial else none)
                  for p, a, serial in (("1-1", "65", ""), ("1-2", "66", "PINE0003")))
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: usb_access.Scan(usb_access.Probe.PRESENT, found))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: usb_access.Probe.PRESENT)
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: "soft")


def _inst(svc, sid, rid):
    return instances.copy_of(svc, sid, rid)[0]


def _as_started(svc, rid):
    """(the ids of the run order, the node's claims beside its ports, its requirements) of meshcore@rid."""
    order = svc._run_order("meshcore", _inst(svc, "meshcore", rid))
    node = next(c for _s, c in order if c.id == "meshcore-node")
    return ([c.id for _s, c in order],
            [(r.key, r.mode.value) for r in node.resources if r.kind.value != "tcp-port"],
            [q.check_file or ",".join(q.groups) for q in node.requires])


# -- the start's variant --------------------------------------------------------------------------------------

def test_on_the_daemon_the_node_is_a_daemon_client_as_before(tmp_path):
    with _box(tmp_path, spi=()) as svc:
        for rid in ("r1", "r2"):
            ids, claims, needs = _as_started(svc, rid)
            assert ids == ["loraham-daemon", "meshcore-node", "meshcore-webui"]
            assert (claims, needs) == (DAEMON_SIDE, [])


@pytest.mark.parametrize("spi, first", [((), ["loraham-daemon"]), (("r1",), [])])
def test_the_position_feed_starts_only_for_a_live_source(tmp_path, spi, first):
    with _box(tmp_path, spi=spi) as svc:
        for source, feed in (("off", []), ("gpsd", ["meshcore-gps"])):
            assert svc.set_gps(source=source, host="127.0.0.1", port=2947).ok
            assert _as_started(svc, "r1")[0] == [*first, *feed, "meshcore-node", "meshcore-webui"], source


def test_without_a_saved_backend_the_node_is_on_the_daemon(tmp_path):
    radios_fixture.write(tmp_path, ROWS)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert [instances.access(svc, svc.stack("meshcore"), r) for r in ("r1", "r2")] == ["daemon"] * 2


def test_on_spi_the_node_owns_its_radio_and_a_hat_the_bus_too(tmp_path):
    with _box(tmp_path) as svc:
        ids, claims, needs = _as_started(svc, "r1")
        assert ids == ["meshcore-node", "meshcore-webui"] and claims == [RADIO, *BUS]
        assert needs == ["/dev/spidev0.0", "spi,gpio", "/var/lib/dpkg/info/python3-spidev.list"]
        ids, claims, needs = _as_started(svc, "r2")
        assert "loraham-daemon" not in ids and claims == [RADIO]
        assert needs == ["/usr/include/libusb-1.0/libusb.h"]


@pytest.mark.parametrize("row, refused", [(ROWS[0], False), (ROWS[1], False),
                                          (radios.Radio("r1", "board", "loraham", "868"), True)])
def test_spi_is_saved_for_an_sx1262_radio_only(tmp_path, row, refused):
    with _box(tmp_path, spi=(), rows=(row,)) as svc:
        res = svc.save_config("meshcore", {"backend": "spi"}, inst=_inst(svc, "meshcore", row.id))
        said = " ".join([res.summary, *res.details])
        assert res.ok != refused and ("drives SX1262 radios only, r1 is an SX127x radio" in said) == refused


# -- who may run beside it ------------------------------------------------------------------------------------

@pytest.mark.parametrize("node, other, who, blocked", [
    ("r1", "r1", DAEMON, True), ("r1", "r4", DAEMON, True), ("r1", "r2", DAEMON, False),     # radio; bus; a stick
    ("r2", "r2", DAEMON, True), ("r2", "r1", DAEMON, False), ("r2", "r3", DAEMON, False),    # a stick shares nothing
    ("r1", "r1", RNS, True), ("r1", "r4", MESHTASTIC, True), ("r2", "r4", MESHTASTIC, False),
])
def test_the_radio_and_a_hats_bus_have_one_user_in_both_start_orders(tmp_path, node, other, who, blocked):
    spi = ("r1", "r2") + (("r4",) if who == MESHTASTIC else ())                  # its own driver on r4
    for running, start in (((who, other), (NODE, node)), ((NODE, node), (who, other))):
        with _box(tmp_path / start[0][1], running, spi=spi) as svc:
            (sid, cid), rid = start
            inst = _inst(svc, sid, rid)
            comp = next(c for _s, c in svc._run_order(sid, inst) if c.id == cid)              # as the run asks
            radio = BAND[rid] if (sid, cid) == DAEMON else ""                                 # a daemon start names its band so
            assert bool(svc.run_blockers(sid, BAND[rid], radio, inst)) == blocked, (start, "before the start")
            assert bool(svc._running_conflicts(comp, BAND[rid], inst)) == blocked, (start, "inside it")


def test_a_daemon_stop_names_the_node_only_while_it_runs_on_the_daemon(tmp_path):
    for spi, orphaned in ((("r1",), []), ((), ["meshcore"])):
        with _box(tmp_path / str(len(spi)), (NODE, "r1"), spi=spi) as svc:
            assert svc.stop_dependents("daemon") == svc.stop_dependents("daemon", bands={"868"}) == orphaned


@pytest.mark.parametrize("who", [NODE, MESHTASTIC])
def test_a_daemon_stop_leaves_the_node_that_drives_its_radio_itself(tmp_path, who):
    # two equal sticks: r2 on `spi`, r3 on the daemon
    with _box(tmp_path, (who, "r2"), (who, "r3"), spi=("r1", "r2")) as svc:
        for band in ("868", ""):                          # the band's daemons, every daemon
            assert radio_start.daemon_dependents(svc, "daemon", band, None, None) == [f"{who[0]}@r3"]


# -- the host's file ------------------------------------------------------------------------------------------

def _radio_table(svc, tmp_path, rid):
    written = svc.write_config_files("meshcore", inst=_inst(svc, "meshcore", rid))
    assert not [w for w in written if w.status == "failed"], written
    return tomllib.loads((tmp_path / "config" / "files" / rid / "meshcore.toml").read_text())["radio"]


def test_the_file_names_the_board_the_stick_and_openhops_own_power(tmp_path, plugged_in):
    with _box(tmp_path) as svc:
        want = {"r1": ("waveshare-sx1262", ""), "r2": ("pinedio-usb-1262", "1:65"), "r3": ("pinedio-usb-1262", "1:66")}
        for rid, (board, stick) in want.items():
            t = _radio_table(svc, tmp_path, rid)
            assert (t["backend"], t["board"], t.get("usb_device", ""), t["spi_txpower"]) == ("spi", board, stick, 22)
            assert "txpower" not in t and t["preset"] == "eu_uk_narrow"


def test_the_nodes_rf_log_has_its_folder_without_a_daemon_start(tmp_path, plugged_in):
    with _box(tmp_path) as svc:
        assert not (tmp_path / "logs" / "r3").exists()                  # no daemon has run on this radio
        log = _radio_table(svc, tmp_path, "r3")["rf_log_path"]
        assert log == str(tmp_path / "logs" / "r3" / "rf-meshcore.log")
        assert (tmp_path / "logs" / "r3").is_dir()


def test_a_folder_the_rf_log_cannot_use_fails_the_config_by_name(tmp_path, plugged_in):
    with _box(tmp_path) as svc:
        (tmp_path / "logs").mkdir(exist_ok=True)
        (tmp_path / "logs" / "r3").write_text("")
        failed = [w.detail for w in svc.write_config_files("meshcore", inst=_inst(svc, "meshcore", "r3")) if w.status == "failed"]
        assert len(failed) == 1 and "logs/r3" in failed[0]


def test_a_saved_power_arrives_as_it_is_and_leaves_the_daemons_alone(tmp_path, plugged_in):
    with _box(tmp_path, spi=("r2",)) as svc:
        for rid in ("r1", "r2"):
            assert svc.save_config("meshcore", {"file_spi_txpower": "-8", "file_txpower": "11"},
                                   inst=_inst(svc, "meshcore", rid)).ok
        assert _radio_table(svc, tmp_path, "r2")["spi_txpower"] == -8
        assert _radio_table(svc, tmp_path, "r1")["txpower"] == 11
        for power, saved in (("-9", False), ("22", True), ("23", False)):
            assert svc.save_config("meshcore", {"file_spi_txpower": power}, inst=_inst(svc, "meshcore", "r2")).ok == saved, power


def test_on_the_daemon_the_file_has_no_key_of_the_other_backend(tmp_path):
    with _box(tmp_path, spi=("r2",)) as svc:
        t = _radio_table(svc, tmp_path, "r1")
        assert not {"backend", "board", "usb_device", "spi_txpower"} & set(t)
        assert t["txpower"] == 14 and t["data_socket"].endswith("/loraf-r1.sock")


# -- the settings page ----------------------------------------------------------------------------------------

def test_the_settings_show_one_power_that_counts(tmp_path):
    with _box(tmp_path, spi=("r2",)) as svc:
        def shown(rid):
            return {f["name"] for f in svc.config_param_fields("meshcore", _inst(svc, "meshcore", rid))}
        assert "backend" in shown("r1") and "txpower" not in shown("r1")            # the daemon panel has it
        assert {"backend", "spi_txpower", "frequency", "preset"} <= shown("r2") and "txpower" not in shown("r2")
        assert not {"radio_backend", "radio_board", "radio_usb_device"} & (shown("r1") | shown("r2"))


def test_the_daemon_panel_is_there_on_the_daemon_only(tmp_path):
    with _box(tmp_path, spi=("r2",)) as svc:
        assert svc.daemon_params_view("meshcore", rid="r1") and svc.save_daemon_params("meshcore", {"POWER": "5"}, rid="r1").ok
        assert svc.daemon_params_view("meshcore", rid="r2") == {}
        res = svc.save_daemon_params("meshcore", {"POWER": "5"}, rid="r2")
        assert not res.ok and "its radio settings are on its Config page" in res.summary


def test_the_spi_bus_is_the_one_shipped_key_claimed_shared_and_alone(tmp_path):
    """The start check compares the modes of both sides only since such a key exists: a second one needs its own start-order
    cases above."""
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    modes = {}
    for r in (r for s in svc.stacks() for c in s.components for r in c.resources if not r.advisory):
        modes.setdefault(r.key, set()).add(r.mode)
    assert {k for k, m in modes.items() if {ResourceMode.EXCLUSIVE, ResourceMode.COOPERATIVE} <= m} == {"spi.bus.0"}


def _named(svc, rid):
    """MeshCore on radio `rid` with its node name, without which every start is refused."""
    assert svc.save_config_bundle("meshcore", values={"file_node_name": "Chat 1"}, inst=_inst(svc, "meshcore", rid)).ok


def _venv(root, runs=13, left_over=12):
    """The host's file for the Python 3.<runs> that MeshCore's venv runs and for 3.<left_over>, which ran it before."""
    venv = root / "src/openhop-core/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/python").symlink_to(f"/usr/bin/python3.{runs}")
    files = [venv / f"lib/python3.{minor}/site-packages/meshcore_host/config.py" for minor in (runs, left_over)]
    for f in files:
        f.parent.mkdir(parents=True)
    return files


@pytest.mark.parametrize("op", ["start", "restart"])
def test_a_build_from_before_the_backend_is_refused_on_spi_only(tmp_path, plugged_in, op):
    """The host of an older build ignores `backend` and waits for the daemon for ever, with nothing said."""
    host, _other = _venv(tmp_path)
    shipped = (Path(__file__).resolve().parents[2] / "lhpc/data/meshcore_host/meshcore_host/config.py").read_text()
    with _box(tmp_path, spi=("r1",)) as svc:
        for rid in ("r1", "r2"):
            _named(svc, rid)

        def asked(rid):
            res = getattr(svc, op)("meshcore", inst=_inst(svc, "meshcore", rid))
            return res.ok, "lhpc build meshcore" in res.summary
        host.write_text("[radio] without the key")
        assert (asked("r1"), asked("r2")) == ((False, True), (True, False))
        host.write_text(shipped)
        assert asked("r1") == (True, False)


@pytest.mark.parametrize("pythons", [(13, 12), (12, 13)])
@pytest.mark.parametrize("runs_the_new_one", [True, False])
def test_the_build_that_counts_is_the_one_of_the_python_the_venv_runs(tmp_path, plugged_in, runs_the_new_one, pythons):
    """An upgrade of the system leaves the folder of the Python before it in the venv, with the host built then."""
    runs, left_over = _venv(tmp_path, *pythons)
    runs.write_text("spi_txpower" if runs_the_new_one else "an older host")
    left_over.write_text("an older host" if runs_the_new_one else "spi_txpower")
    with _box(tmp_path, spi=("r1",)) as svc:
        _named(svc, "r1")
        res = svc.start("meshcore", inst=_inst(svc, "meshcore", "r1"))
        assert (res.ok, "lhpc build meshcore" in res.summary) == (runs_the_new_one, not runs_the_new_one), res.summary
