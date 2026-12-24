"""The generic per-instance backend keys of a component, on a fixture stack (no shipped stack; Meshtastic's use is
tests/core/test_meshtastic_backend.py, Reticulum's tests/core/test_reticulum_backend.py): a component named by the
instance's `backend_depends` is admitted though optional (plan MT v6 §3.2), `spi_radio_default` is the unsaved
default on an SPI-model radio, and `backend_marker` scopes the first-start save (§3.3). The list: r1 loraham 433,
r2 loraham 868 (SPI), r3 CH341-RFM98 433 and r4 PineDio 868 (USB)."""
from __future__ import annotations

import pytest
import radios_fixture

from lhpc.core import instances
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


def test_spi_chips_lets_the_spi_backend_drive_that_chip_on_a_usb_stick_too(tmp_path):
    # r4 (PineDio, SX1262 on USB) starts on spi, r2 (SX127x on the SPI bus) does not
    svc = _svc(tmp_path, param=CHIPS_1262)
    radios_fixture.reticulum_backend(tmp_path, ["r2", "r4"], "spi", sid="x")
    assert instances.copy_of(svc, "x", "r4")[1] == "" and _ids(svc, "r4") == ["x-main"]
    assert instances.copy_of(svc, "x", "r2")[1] == \
        "x@r2: x with backend spi drives SX1262 radios only, r2 is an SX127x radio: use x@r4"
    assert instances.eligible(svc.stack("x"), svc) == ("r4",)


def test_without_a_radio_of_its_chips_the_refusal_names_the_chip_to_add(tmp_path):
    svc = _svc(tmp_path, param=CHIPS_1262)
    radios_fixture.write(tmp_path, radios_fixture.BOX_H[:2])               # r1, r2: SX127x on the SPI bus
    radios_fixture.reticulum_backend(tmp_path, ["r2"], "spi", sid="x")
    assert instances.copy_of(svc, "x", "r2")[1].endswith("r2 is an SX127x radio: add an SX1262 radio on the Hardware page")


def test_a_save_of_spi_is_judged_by_the_chip_too(tmp_path):
    svc = _svc(tmp_path, param=CHIPS_1262)
    refusal = {r: instances.backend_save_refusal(svc, "x", {}, {"backend": "spi"}, instances.copy_of(svc, "x", r)[0])
               for r in ("r2", "r4")}
    assert refusal == {"r4": "", "r2": "x@r2: x with backend spi drives SX1262 radios only, r2 is an SX127x radio: "
                                       "keep backend = daemon"}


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
