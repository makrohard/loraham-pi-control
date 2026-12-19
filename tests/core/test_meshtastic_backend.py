"""Meshtastic's per-radio `backend` (plan MT v6 §3.1-3.3): `daemon` (the default, any radio: meshtasticd's transparent
module through its bridge and the LoRaHAM daemon) or `spi` (the direct RF95 driver, SPI radios only). An unsaved
instance reads a STATIC default from saved config only (spi on an SPI-model radio, else daemon), never the binary;
its first start decides it from the build (tests/cli/test_stack_start_instance.py). The list: r1 loraham 433, r2 loraham
868 (SPI), r3 CH341-RFM98 433 and r4 PineDio 868 (USB)."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys

import pytest
import radios_fixture
import yaml

from lhpc.core import commands, instances, spi_mode
from lhpc.core.config import Config
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

BOX_H = radios_fixture.BOX_H
SID = "meshtastic"
CAPABLE, OLDER = b"\x7fELF meshtasticd ... TransparentDevice ...", b"\x7fELF meshtasticd ... RF95 ..."
ARGV = {"loraham-daemon": lambda rid, band: ["loraham_daemon", "--radio", band, "--id", rid],
        "meshtastic": lambda rid, band: ["meshtasticd", "-c", f"/x/{rid}/meshtasticd.yaml"]}


def _backend(tmp_path, rid, value):
    radios_fixture.reticulum_backend(tmp_path, [rid], value, sid=SID)


def _binary(tmp_path, data):
    """The built meshtasticd (`marker_path`) with `data`, or none for None."""
    exe = tmp_path / "build" / "tools" / "meshtasticd" / "meshtasticd"
    if data is None:
        exe.unlink(missing_ok=True)
        return
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(data)


def _svc(tmp_path, table=None):
    radios_fixture.write(tmp_path, BOX_H)
    return ControllerService(system=FakeSystem(cmdlines_data=table or {}).system, paths=Paths(runtime_root=tmp_path))


def _comp(svc):
    return svc.stack(SID).component(SID)


def _backends(svc):
    return {rid: instances.backend_of(svc, SID, _comp(svc), rid) for rid in ("r1", "r2", "r3", "r4")}


@contextlib.contextmanager
def _box(tmp_path, *holders):
    """The four-radio list with `holders` running as real sleep processes under their spec's argv, each with its
    launch record: (stack, component, rid, band)."""
    radios_fixture.write(tmp_path, BOX_H)
    procs = [subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True)
             for _ in holders]
    try:
        svc = _svc(tmp_path, {p.pid: ARGV[h[1]](h[2], h[3]) for p, h in zip(procs, holders)})
        for p, (sid, cid, rid, band) in zip(procs, holders):
            stk = svc.stack(sid)
            assert svc._lifecycle().record_launch(stk, stk.component(cid), p.pid, band=band, extra={"rid": rid})
        yield svc
    finally:
        for p in procs:
            p.kill()
            p.wait(timeout=5)


# ---- the readers: saved value, else the static default; never the binary (T5, T6) ---------------------------------

@pytest.mark.parametrize("binary", [None, OLDER, CAPABLE], ids=["not-built", "older-build", "transparent-build"])
def test_an_unsaved_instance_reads_spi_on_an_spi_radio_and_daemon_on_any_other_whatever_the_build(tmp_path, binary):
    svc = _svc(tmp_path)
    _binary(tmp_path, binary)
    assert _backends(svc) == {"r1": "spi", "r2": "spi", "r3": "daemon", "r4": "daemon"}
    assert instances.eligible(svc.stack(SID), svc) == ("r1", "r2", "r3", "r4")
    assert instances.in_use(svc, svc.stack(SID), _comp(svc)) == {"spi", "daemon"}


def test_a_saved_backend_wins_and_spi_stays_refused_on_a_usb_radio(tmp_path):
    svc = _svc(tmp_path)
    assert svc.save_config(SID, {"backend": "daemon"}, inst=commands.Instance("r2", band="868")).ok
    res = svc.save_config(SID, {"backend": "spi"}, inst=commands.Instance("r4", band="868"))
    assert not res.ok and "meshtastic with backend spi drives SPI radios only, r4 is a USB-CH341 radio" in " ".join(
        [res.summary, *res.details]), (res.summary, res.details)
    _backend(tmp_path, "r3", "spi")                                      # a hand-written file: not offered there
    svc._invalidate_config()
    assert _backends(svc) == {"r1": "spi", "r2": "daemon", "r3": "spi", "r4": "daemon"}
    assert instances.eligible(svc.stack(SID), svc) == ("r1", "r2", "r4")


def test_meshtastic_is_the_one_keyed_component_of_its_stack(tmp_path):
    # instances.access reads the first keyed component: the bridge carries no backend entries of its own
    assert [c.id for c in _svc(tmp_path).stack(SID).components if instances.keyed(c)] == [SID]


# ---- the start's variant: claims, requirements, the bridge (T3, T7) -------------------------------------------------

def _radio_side(comp):
    return [(r.key, r.mode.value) for r in comp.resources if r.kind.value in ("radio-band", "spi-bus", "daemon-socket")]


_COMMON_REQUIRES = ["curl", "/usr/include/yaml-cpp/yaml.h", "/usr/include/jsoncpp/json/json.h",
                    "{runtime}/build/tools/meshtastic-cli/.venv/bin/meshtastic"]
_UNIT = "/etc/systemd/system/multi-user.target.wants/meshtasticd.service"


def _requires(comp):
    """`comp`'s requirements, each by what it checks (a command, a file, groups or a file that must be absent)."""
    return [q.cmd or q.check_file or ",".join(q.groups) or q.absent_file for q in comp.requires]


def _order(svc, rid):
    order = svc._run_order(SID, instances.copy_of(svc, SID, rid)[0])
    return [c.id for _s, c in order], next(c for _s, c in order if c.id == SID), order


def _fw_listeners(svc, rid):
    """The listener ids the firewall gate of `meshtastic@<rid>`'s start checks against the applied firewall."""
    return {s["id"] for s in svc._fw_prospective_stack_scopes(SID, "", instances.copy_of(svc, SID, rid)[0])}


def test_the_daemon_backend_runs_the_daemon_and_the_bridge_and_makes_no_spi_claim(tmp_path):
    svc = _svc(tmp_path)
    ids, mt, order = _order(svc, "r4")
    assert [i for i in ids if i in ("loraham-daemon", "meshtastic-bridge", SID)] == [
        "loraham-daemon", "meshtastic-bridge", SID]
    assert _radio_side(mt) == [("loraham.daemon-socket.{radio:868}", "consumer"),
                               ("loraham.daemon-socket.{radio:433}", "consumer")]
    assert _requires(mt) == [*_COMMON_REQUIRES, _UNIT]                             # no spidev, no spi/gpio groups
    bridge = next(c for _s, c in order if c.id == "meshtastic-bridge")
    argv = commands.expand_argv(bridge.run_argv, bridge, {}, Config().operator, "/rt", "/rt/src/b", "868",
                                inst=instances.copy_of(_svc(tmp_path), SID, "r4")[0], daemon={"power": "14"})
    assert argv == [".venv/bin/loraham-meshtastic-bridge",        # its own venv: a launch runs in its source
                    "--listen", "127.0.0.1:24779", "--conf-socket", "/rt/state/loraham/loraconf-r4.sock",   # r4: 24380 + 3 x 133
                    "--data-socket", "/rt/state/loraham/loraf-r4.sock", "--max-power", "14"]
    assert _fw_listeners(svc, "r4") == {"meshtastic-r4.tcp-4403", "meshtastic-r4.tcp-9443",   # the start's firewall gate
                                        "meshtastic-bridge-r4.tcp-24380"}


def test_the_spi_backend_runs_as_before(tmp_path):
    svc = _svc(tmp_path)
    ids, mt, _order_ = _order(svc, "r2")
    assert "loraham-daemon" not in ids and "meshtastic-bridge" not in ids
    assert _fw_listeners(svc, "r2") == {"meshtastic-r2.tcp-4403", "meshtastic-r2.tcp-9443"}   # no bridge to cover
    assert _radio_side(mt) == [("loraham.radio.{radio:868}", "exclusive"), ("loraham.radio.{radio:433}", "exclusive"),
                               ("spi.bus.0.unlocked", "exclusive")]
    assert _requires(mt) == [*_COMMON_REQUIRES, "/dev/spidev0.0", "spi,gpio", _UNIT]


# ---- the rendered meshtasticd.yaml (T2; spi byte-identical: tests/stacks/test_meshtastic_uputronics.py) --------------

def _lora(tmp_path, svc, rid):
    inst = instances.copy_of(svc, SID, rid)[0]
    assert all(w.status == "written" for w in svc.write_config_files(SID, inst.band, inst=inst))
    return yaml.safe_load((tmp_path / "config" / "files" / rid / "meshtasticd.yaml").read_text())["Lora"]


@pytest.mark.parametrize("mode", ["soft", "kernel"])
def test_the_daemon_yaml_names_the_bridge_and_leaves_every_rf95_key_out(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: mode)
    svc = _svc(tmp_path)
    for rid in ("r2", "r4"):
        assert svc.save_config(SID, {"file_cs": "8", "file_reset": "5", "file_busy": "6"},
                               inst=instances.copy_of(svc, SID, rid)[0]).ok
    r2 = instances.copy_of(svc, SID, "r2")[0]
    assert svc.save_config(SID, {"backend": "daemon"}, inst=r2).ok
    for rid, port in (("r2", 24513), ("r4", 24779)):
        assert _lora(tmp_path, svc, rid) == {"Module": "transparent", "TransparentDevice": f"127.0.0.1:{port}"}
    assert svc.save_config(SID, {"backend": "spi"}, inst=r2).ok
    spi = _lora(tmp_path, svc, "r2")
    assert (spi["Module"], spi.get("Reset"), spi.get("Busy"), "TransparentDevice" in spi) == ("RF95", 5, 6, False)


# ---- what runs (T5c) ------------------------------------------------------------------------------------------------

def test_a_running_daemon_instance_keeps_its_backend_when_the_build_loses_transparent(tmp_path):
    _backend(tmp_path, "r2", "daemon")
    _binary(tmp_path, OLDER)
    with _box(tmp_path, (SID, SID, "r2", "868"), ("daemon", "loraham-daemon", "r2", "868")) as svc:
        assert instances.backend_of(svc, SID, _comp(svc), "r2") == "daemon"
        assert instances.live(svc, svc.stack(SID), _comp(svc)) == {"daemon"}
        assert SID in svc.stop_dependents("daemon")


def test_a_legacy_unsaved_running_instance_on_an_spi_radio_reads_spi(tmp_path):
    # 0.14.4 ran meshtastic on SPI radios only, unsaved: what runs is spi, so the daemon's stop leaves it alone
    _binary(tmp_path, CAPABLE)
    with _box(tmp_path, (SID, SID, "r2", "868"), ("daemon", "loraham-daemon", "r1", "433")) as svc:
        assert instances.live(svc, svc.stack(SID), _comp(svc)) == {"spi"}
        assert SID not in svc.stop_dependents("daemon")
        with instances.first_start(svc, SID, instances.copy_of(svc, SID, "r2")[0], True) as refused:
            assert refused is None                                       # a running instance is never re-decided
        assert not (tmp_path / "config" / "stacks" / "meshtastic@r2.toml").exists()


def test_the_shared_spi_warning_is_about_backend_spi_only(tmp_path):
    # docs/architecture.md, SPI policy: on backend daemon meshtasticd never opens the bus, so a start of the daemon on
    # 433 beside it on 868 carries no warning, nor the reverse; the same daemon start beside meshtasticd on spi does.
    from lhpc.core.service_lifecycle_ops import SPI_SHARED_WARNING
    warned = f"  [warning] {SPI_SHARED_WARNING}"
    with _box(tmp_path / "spi", (SID, SID, "r2", "868")) as svc:
        assert warned in svc.start("daemon", band="433").details
    _backend(tmp_path / "daemon", "r2", "daemon")
    _binary(tmp_path / "daemon", CAPABLE)
    with _box(tmp_path / "daemon", (SID, SID, "r2", "868"), ("daemon", "loraham-daemon", "r2", "868")) as svc:
        plan = svc.start("daemon", band="433")
        assert plan.ok and warned not in plan.details, (plan.summary, plan.details)
    with _box(tmp_path / "daemon", ("daemon", "loraham-daemon", "r1", "433")) as svc:
        r2 = instances.copy_of(svc, SID, "r2")[0]
        assert svc.save_config_bundle(SID, values={"node_name": "Field Node", "node_short": "FN1"}, inst=r2).ok
        plan = svc.start(SID, band="868", inst=r2)
        assert plan.ok and warned not in plan.details, (plan.summary, plan.details)

# ---- the marker search (T8) -----------------------------------------------------------------------------------------

def test_the_marker_is_a_byte_search_cached_by_the_files_mtime_and_size(tmp_path):
    exe = tmp_path / "bin"
    assert not instances.marker_ok(exe, "TransparentDevice")             # missing
    exe.write_bytes(b"")
    assert not instances.marker_ok(exe, "TransparentDevice")             # empty
    exe.write_bytes(OLDER)
    assert not instances.marker_ok(exe, "TransparentDevice")
    exe.write_bytes(CAPABLE)                                             # another size
    assert instances.marker_ok(exe, "TransparentDevice")
    st = exe.stat()
    exe.write_bytes(CAPABLE.replace(b"TransparentDevice", b"XransparentDevice"))     # the same size ...
    os.utime(exe, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))                     # ... a newer mtime
    assert not instances.marker_ok(exe, "TransparentDevice")


def test_the_marker_is_found_across_a_read_chunk(tmp_path):
    # the binary is read in 1 MiB chunks, not mapped (a mapping faults with SIGBUS when a build rewrites it in place)
    exe = tmp_path / "bin"
    exe.write_bytes(b"\0" * ((1 << 20) - 5) + b"TransparentDevice")                     # the needle straddles chunk 1/2
    assert instances.marker_ok(exe, "TransparentDevice")
    exe.write_bytes(b"\0" * ((1 << 20) - 5) + b"Transparent" + b"\0" + b"Device")
    assert not instances.marker_ok(exe, "TransparentDevice")
