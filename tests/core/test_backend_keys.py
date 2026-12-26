"""The generic per-instance backend keys of a component, on a fixture stack (no shipped stack; Meshtastic's use is
tests/core/test_meshtastic_backend.py, Reticulum's tests/core/test_reticulum_backend.py): a component named by the
instance's `backend_depends` is admitted though optional (plan MT v6 §3.2), `spi_radio_default` is the unsaved
default on an SPI-model radio, and `backend_marker` scopes the first-start save (§3.3). The list: r1 loraham 433,
r2 loraham 868 (SPI), r3 CH341-RFM98 433 and r4 PineDio 868 (USB)."""
from __future__ import annotations

import pytest
import radios_fixture

from lhpc.core import instances, radio_start, radios, spi_mode, usb_access
from lhpc.core.manifest import ManifestError
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

_STACK = '''
[[stack]]
id = "x"
name = "x"
main = "x-main"
  [[stack.component]]
  id = "x-main"
  name = "x-main"
  kind = "service"
  band = "868"
  bands = ["868"]
  run_argv = ["sleep", "60"]
  readiness = "process"
  backend_depends = { daemon = ["x-helper"] }
  {extra}
    [[stack.component.param]]
    name = "backend"
    kind = "enum"
    choices = ["daemon", "spi"]
    default = "daemon"
    {param}
  [[stack.component]]
  id = "x-helper"
  name = "x-helper"
  kind = "service"
  optional = true
  run_argv = ["sleep", "60"]
  readiness = "process"
'''
MARKER = 'backend_marker = { daemon = "NEEDLE" }\n  marker_path = "build/x/bin"\n  marker_note = "a build with the needle"'


def _svc(tmp_path, extra="", param=""):
    radios_fixture.write(tmp_path, radios_fixture.BOX_H)
    m = tmp_path / "m.toml"
    m.write_text(_STACK.replace("{extra}", extra).replace("{param}", param))
    return ControllerService(manifest_path=m, system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _ids(svc, rid):
    return [c.id for _s, c in svc._run_order("x", instances.copy_of(svc, "x", rid)[0])]


def test_a_component_named_by_the_instances_backend_depends_is_admitted_though_optional(tmp_path):
    svc = _svc(tmp_path)
    assert _ids(svc, "r4") == ["x-helper", "x-main"]
    radios_fixture.reticulum_backend(tmp_path, ["r2"], "spi", sid="x")
    assert _ids(svc, "r2") == ["x-main"]                       # another backend does not admit it


def test_an_spi_radio_default_is_what_an_unsaved_instance_on_an_spi_radio_reads(tmp_path):
    svc = _svc(tmp_path, param='spi_radio_default = "spi"')
    comp = svc.stack("x").component("x-main")
    assert {r: instances.backend_of(svc, "x", comp, r) for r in ("r2", "r4")} == {"r2": "spi", "r4": "daemon"}
    assert _ids(svc, "r2") == ["x-main"] and _ids(svc, "r4") == ["x-helper", "x-main"]


CHIPS_1262 = 'spi_chips = ["sx1262"]'


def _names(why, *parts):
    return [p for p in parts if p not in why] == []


def test_spi_chips_lets_the_spi_backend_drive_that_chip_on_a_usb_stick_too(tmp_path):
    # r4 (PineDio, SX1262 on USB) starts on spi, r2 (SX127x on the SPI bus) does not
    svc = _svc(tmp_path, param=CHIPS_1262)
    radios_fixture.reticulum_backend(tmp_path, ["r2", "r4"], "spi", sid="x")
    assert instances.copy_of(svc, "x", "r4")[1] == "" and _ids(svc, "r4") == ["x-main"]
    assert _names(instances.copy_of(svc, "x", "r2")[1], "x@r2", "SX1262", "SX127x", "use x@r4")
    assert instances.eligible(svc.stack("x"), svc) == ("r4",)


def test_without_a_radio_of_its_chips_the_refusal_names_the_chip_to_add(tmp_path):
    svc = _svc(tmp_path, param=CHIPS_1262)
    radios_fixture.write(tmp_path, radios_fixture.BOX_H[:2])               # r1, r2: SX127x on the SPI bus
    radios_fixture.reticulum_backend(tmp_path, ["r2"], "spi", sid="x")
    assert _names(instances.copy_of(svc, "x", "r2")[1], "SX127x", "add an SX1262")


def test_a_save_of_spi_is_judged_by_the_chip_too(tmp_path):
    svc = _svc(tmp_path, param=CHIPS_1262)
    refusal = {r: instances.backend_save_refusal(svc, "x", {}, {"backend": "spi"}, instances.copy_of(svc, "x", r)[0])
               for r in ("r2", "r4")}
    assert refusal["r4"] == "" and _names(refusal["r2"], "x@r2", "SX1262", "SX127x", "backend = daemon")


SPIDEV = '[[stack.component.require]]\n  check_file = "/dev/spidev0.0"\n  backend = "spi"\n  needs_if = "spi"\n'
HAT_AND_STICK = (radios.Radio("r1", "hat", "waveshare-sx1262", "868"),
                 radios.Radio("r2", "stick", "pinedio-usb-1262", "868", usb_port="1-1"))


@pytest.mark.parametrize("on_spi, needed", [(["r2"], False), (["r1"], True), (["r1", "r2"], True)])
def test_a_requirement_of_one_transport_is_asked_only_with_such_a_radio_on_its_backend(tmp_path, on_spi, needed):
    # the radio not named stays on the daemon: a HAT there does not make the stick's stack need the SPI device
    svc = _svc(tmp_path, param=CHIPS_1262 + "\n    " + SPIDEV)
    radios_fixture.write(tmp_path, HAT_AND_STICK)
    radios_fixture.reticulum_backend(tmp_path, on_spi, "spi", sid="x")
    assert [d["what"] for d in svc.install_dep_gate("x")["block"]] == ["/dev/spidev0.0"] * needed
    order = {r: svc._run_order("x", instances.copy_of(svc, "x", r)[0]) for r in on_spi}
    assert {r: [q.check_file for _s, c in o for q in c.requires] for r, o in order.items()} == \
        {r: ["/dev/spidev0.0"] * (r == "r1") for r in on_spi}                    # each start asks its own radio


def test_without_a_radio_a_requirement_of_one_transport_is_kept(tmp_path):
    svc = _svc(tmp_path, param=SPIDEV)
    m = tmp_path / "m.toml"
    m.write_text(m.read_text().replace('default = "daemon"', 'default = "spi"'))
    radios_fixture.write(tmp_path, ())
    svc = ControllerService(manifest_path=m, system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert [d["what"] for d in svc.install_dep_gate("x")["block"]] == ["/dev/spidev0.0"]


@pytest.mark.parametrize("bad", [SPIDEV.replace('needs_if = "spi"', 'needs_if = "i2c"'),
                                 SPIDEV.replace('  backend = "spi"\n', "")])
def test_needs_if_loads_only_as_a_transport_beside_a_backend(tmp_path, bad):
    with pytest.raises(ManifestError, match="needs_if is one of"):
        _svc(tmp_path, param=bad).stacks()


# ---- a radio the stack drives itself (`spi_chips`): the start's own checks and what its config file is told ----
CONFIG = """
    [stack.component.config_file]
    path = "{runtime}/config/files/{instance_dir}x.env"
    fmt = "env"
      [[stack.component.config_file.param]]
      name = "board"
      key = "BOARD"
      default = "{radio_preset}"
      hidden = true
      [[stack.component.config_file.param]]
      name = "stick"
      key = "STICK"
      default = "{usb_device}"
      hidden = true
"""


def _direct(tmp_path, monkeypatch, *sticks, chips=CHIPS_1262, mode="soft", access=usb_access.Probe.PRESENT):
    """HAT_AND_STICK (r2: known by its port 1-1) plus an equal stick r3 with a serial, all on `spi`; `sticks`: the
    (port, USB address, serial or "") plugged in."""
    svc = _svc(tmp_path, param=chips + CONFIG)
    radios_fixture.write(tmp_path, HAT_AND_STICK + (
        radios.Radio("r3", "stick 2", "pinedio-usb-1262", "868", usb_serial="PINE0003"),))
    radios_fixture.reticulum_backend(tmp_path, ["r1", "r2", "r3"], "spi", sid="x")

    def there(text):
        return usb_access.Field(usb_access.Probe.PRESENT, text)
    none = usb_access.Field(usb_access.Probe.ABSENT)
    found = tuple(usb_access.UsbDevice(p, there("1a86"), there("5512"), there("1"), there(p[2:]), there(a), none,
                                       there(serial) if serial else none) for p, a, serial in sticks)
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: usb_access.Scan(usb_access.Probe.PRESENT, found))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: access)
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: mode)
    return svc


def _start_refusal(svc, rid):
    res = svc.start("x", inst=instances.copy_of(svc, "x", rid)[0])
    return "" if res.ok else res.summary


def _file(svc, tmp_path, rid):
    svc.write_config_files("x", inst=instances.copy_of(svc, "x", rid)[0])
    text = (tmp_path / "config" / "files" / rid / "x.env").read_text()
    return dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.startswith("#"))


def test_two_equal_sticks_each_give_their_own_usb_address(tmp_path, monkeypatch):
    svc = _direct(tmp_path, monkeypatch, ("1-1", "65", ""), ("1-2", "66", "PINE0003"))
    assert [_start_refusal(svc, r) for r in ("r2", "r3")] == ["", ""]
    assert [_file(svc, tmp_path, r)["STICK"] for r in ("r2", "r3")] == ["1:65", "1:66"]
    assert _file(svc, tmp_path, "r3")["BOARD"] == "pinedio-usb-1262"


def test_a_missing_or_locked_stick_refuses_the_start(tmp_path, monkeypatch):
    svc = _direct(tmp_path, monkeypatch, ("1-1", "65", ""))
    assert _start_refusal(svc, "r2") == ""
    assert _names(_start_refusal(svc, "r3"), "r3", "PINE0003")


def test_a_stick_pulled_out_after_the_starts_check_fails_the_config_file_with_its_reason(tmp_path, monkeypatch):
    svc = _direct(tmp_path, monkeypatch, ("1-2", "66", "PINE0003"))
    r2, r3 = (svc.write_config_files("x", inst=instances.copy_of(svc, "x", r)[0])[0] for r in ("r2", "r3"))
    assert r2.status == "failed" and _names(r2.detail, "port 1-1")
    assert not (tmp_path / "config/files/r2/x.env").exists() and r3.status == "written"


def test_sticks_swapped_after_the_starts_check_are_judged_again_by_the_config_file(tmp_path, monkeypatch):
    """r2 is its port, 1-1. A stick with a serial there is another radio's, as the start's own check says; one without a
    serial, or r2's own plugged in again, is r2 with its new address."""
    svc = _direct(tmp_path, monkeypatch, ("1-1", "67", "PINE0003"))
    r2, r3 = (svc.write_config_files("x", inst=instances.copy_of(svc, "x", r)[0])[0] for r in ("r2", "r3"))
    assert r2.status == "failed" and _names(r2.detail, "port 1-1", "PINE0003") and r2.detail in _start_refusal(svc, "r2")
    assert not (tmp_path / "config/files/r2/x.env").exists() and r3.status == "written"
    _direct(tmp_path, monkeypatch, ("1-1", "68", ""), ("1-2", "69", "PINE0003"))
    assert [_file(svc, tmp_path, r)["STICK"] for r in ("r2", "r3")] == ["1:68", "1:69"]


@pytest.mark.parametrize("own_first", [True, False])
def test_a_stick_swapped_while_the_config_file_is_written_is_judged_and_addressed_by_one_scan(
        tmp_path, monkeypatch, own_first):
    """r2's own stick and r3's change places at port 1-1 between two scans: the first scan alone counts."""
    scans = []
    for stick in (("1-1", "65", ""), ("1-1", "67", "PINE0003")):
        svc = _direct(tmp_path, monkeypatch, stick)
        scans.append(usb_access.scan(""))
    in_turn = iter(scans if own_first else scans[::-1])
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: next(in_turn))
    r2 = svc.write_config_files("x", inst=instances.copy_of(svc, "x", "r2")[0])[0]
    f = tmp_path / "config/files/r2/x.env"
    if own_first:
        assert r2.status == "written" and "STICK=1:65\n" in f.read_text()
    else:
        assert r2.status == "failed" and _names(r2.detail, "port 1-1", "PINE0003") and not f.exists()


def test_a_stick_without_access_refuses_the_start_known_by_its_port_or_its_serial(tmp_path, monkeypatch):
    svc = _direct(tmp_path, monkeypatch, ("1-1", "65", ""), ("1-2", "66", "PINE0003"), access=usb_access.Probe.ABSENT)
    for rid in ("r2", "r3"):
        why = _start_refusal(svc, rid)
        assert f"{rid}: no access to " in why and radio_start.USB_SETUP_HINT in why
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: usb_access.Probe.UNKNOWN)     # cannot be told: the start decides
    assert [_start_refusal(svc, rid) for rid in ("r2", "r3")] == ["", ""]


def test_spi_chips_alone_make_a_stack_follow_its_saved_backend(tmp_path):
    svc = _svc(tmp_path, param=CHIPS_1262)
    m = tmp_path / "m.toml"
    m.write_text(m.read_text().replace('backend_depends = { daemon = ["x-helper"] }', ""))
    svc = ControllerService(manifest_path=m, system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.stack("x").component("x-main").backend_depends == ()             # no other backend key is left
    radios_fixture.reticulum_backend(tmp_path, ["r4"], "spi", sid="x")
    assert instances.access(svc, svc.stack("x"), "r4") == "spi" and instances.access(svc, svc.stack("x"), "r2") == "daemon"


@pytest.mark.parametrize("mode, owned, refused", [("kernel", (8, 7), True), ("soft", (8, 7), False),
                                                  ("kernel", (8, 21), False)])       # a board on the kernel's own pin
def test_a_board_whose_chip_select_the_kernel_does_not_have_needs_soft_ones(tmp_path, monkeypatch, mode, owned, refused):
    svc = _direct(tmp_path, monkeypatch, mode=mode)
    monkeypatch.setattr(spi_mode, "CE_PINS", owned)
    why = _start_refusal(svc, "r1")
    assert bool(why) == refused and _names(why, "r1", "GPIO 21", "soft chip selects") == refused
    assert _file(svc, tmp_path, "r1")["BOARD"] == "waveshare-sx1262"


def test_a_stack_without_spi_chips_or_on_the_daemon_is_not_asked(tmp_path, monkeypatch):
    svc = _direct(tmp_path, monkeypatch, chips="", mode="kernel")               # Reticulum's and Meshtastic's case
    assert _start_refusal(svc, "r1") == "" and _file(svc, tmp_path, "r1").get("BOARD", "") == ""
    svc = _direct(tmp_path / "d", monkeypatch, mode="kernel")
    radios_fixture.reticulum_backend(tmp_path / "d", ["r1", "r2"], "daemon", sid="x")
    assert [_start_refusal(svc, r) for r in ("r1", "r2")] == ["", ""]


def _first_start(svc, rid, apply=True):
    with instances.first_start(svc, "x", instances.copy_of(svc, "x", rid)[0], apply) as refused:
        return refused


def _saved(tmp_path, rid):
    import tomllib
    f = tmp_path / "config" / "stacks" / f"x@{rid}.toml"
    return tomllib.loads(f.read_text()).get("backend") if f.exists() else None


def test_the_first_start_save_is_made_only_for_a_component_that_declares_a_backend_marker(tmp_path):
    # T5d (F6): with the marker found, an unsaved SPI-radio instance is saved `daemon` at its first start; without
    # `backend_marker` (Reticulum's case) it stays unsaved. The dry run saves nothing.
    svc = _svc(tmp_path, MARKER, 'spi_radio_default = "spi"')
    (tmp_path / "build" / "x").mkdir(parents=True)
    (tmp_path / "build" / "x" / "bin").write_bytes(b"... NEEDLE ...")
    assert _first_start(svc, "r2", apply=False) is None and _saved(tmp_path, "r2") is None
    assert _first_start(svc, "r2") is None and _saved(tmp_path, "r2") == "daemon"
    svc = _svc(tmp_path / "plain", "", 'spi_radio_default = "spi"')
    assert _first_start(svc, "r2") is None and _saved(tmp_path / "plain", "r2") is None


@pytest.mark.parametrize("extra, want", [(MARKER, ["x-helper", "x-main"]), ("", ["x-main"])],
                         ids=["backend-marker", "no-marker"])
def test_the_start_plan_of_an_unsaved_spi_radio_takes_the_first_start_backend_only_with_a_backend_marker(
        tmp_path, extra, want):
    # §3.3 through the public start: the plan reads what its apply saves first (daemon admits x-helper), and nothing
    # is written; without `backend_marker` it runs the static default (spi)
    svc = _svc(tmp_path, extra, 'spi_radio_default = "spi"')
    (tmp_path / "build" / "x").mkdir(parents=True)
    (tmp_path / "build" / "x" / "bin").write_bytes(b"... NEEDLE ...")
    plan = svc.start("x", inst=instances.copy_of(svc, "x", "r2")[0])
    assert (plan.ok, plan.details) == (True, [f"  [start] {c} (band 868)" for c in want]), plan.summary
    assert _saved(tmp_path, "r2") is None


def test_a_missing_marker_refuses_the_start_on_that_backend_with_its_note(tmp_path):
    svc = _svc(tmp_path, MARKER)
    refused = _first_start(svc, "r4")
    assert (refused.ok, refused.summary) == (False, "Refusing to start: x@r4: backend daemon needs a build with the "
                                                    "needle")
    radios_fixture.reticulum_backend(tmp_path, ["r2"], "spi", sid="x")
    assert _first_start(svc, "r2") is None                     # spi declares no marker
