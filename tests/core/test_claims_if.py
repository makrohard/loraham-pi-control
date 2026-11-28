"""A claim may say `claims_if = "spi" | "usb"`; it is made only when the radio's transport is the one named. At load
a `claims_if = "usb"` claim is dropped (no component makes one) and a `claims_if = "spi"` claim kept; per radio a
start keeps it on an SPI radio only (instances.on_radio: tests/core/test_usb_daemon_start.py and
tests/cli/test_stack_start_instance.py); a radio of no known transport (not on the list) keeps it, and a start without
a radio keeps it while a radio of that transport is listed. The daemon's `spi.bus.0` claim is the one that carries it."""
import pytest

from lhpc.core.config import HW_SETUPS
import radios_fixture

from lhpc.core import instances
from lhpc.core.manifest import ManifestError, _parse_component, _parse_resource, load_manifest
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _comp(*claims):
    return _parse_component({"id": "x", "resource": [
        {"key": key, "kind": "spi-bus", "mode": "cooperative", **extra} for key, extra in claims]})


def test_a_claim_for_another_transport_is_dropped():
    comp = _comp(("spi.bus.0", {"claims_if": "spi"}), ("usb.only", {"claims_if": "usb"}),
                 ("always", {}))
    assert [r.key for r in comp.resources] == ["spi.bus.0", "always"]
    assert comp.resources[0].claims_if == "spi"


@pytest.mark.parametrize("bad", ["SPI", "i2c", "", 1, True])
def test_an_unknown_transport_is_refused(bad):
    with pytest.raises(ManifestError, match="claims_if"):
        _parse_resource({"key": "k", "kind": "spi-bus", "claims_if": bad})


def test_the_daemons_spi_bus_claim_is_spi_only_and_kept():
    daemon = next(c for st in load_manifest() for c in st.components if c.id == "loraham-daemon")
    spi = [r for r in daemon.resources if r.key == "spi.bus.0"]
    assert len(spi) == 1 and spi[0].claims_if == "spi"


@pytest.mark.parametrize("rid, kept", [("r1", True), ("r3", False), ("r9", True)])
def test_a_radio_of_no_known_transport_keeps_the_daemons_spi_bus_claim(tmp_path, rid, kept):
    # r1 is an SPI HAT, r3 a USB stick; r9 is not on the list, so it names no transport and the claim stays (a kept
    # claim only adds the chip-select gate, a dropped one would skip it on an SPI radio).
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R3))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    daemon = svc.stack("daemon").component("loraham-daemon")
    assert any(r.key == "spi.bus.0" for r in daemon.resources)                  # anchor: the template claims it
    assert any(r.key == "spi.bus.0" for r in instances.on_radio(svc, daemon, rid).resources) is kept


_DIY433 = radios_fixture.radios.Radio("r1", "diy", "ch341-rfm98pw-433", "433", usb_serial="DIY43301")


@pytest.mark.parametrize("rows, kept", [
    pytest.param((radios_fixture.R1, radios_fixture.R3), True, id="an-spi-radio-listed"),
    pytest.param((_DIY433,), False, id="usb-only"),
    pytest.param((), True, id="empty-list"),
    pytest.param(None, True, id="no-list", marks=pytest.mark.no_default_hardware),     # the file absent, no baseline
])
def test_a_start_without_a_radio_keeps_the_spi_bus_claim_unless_every_listed_radio_is_usb(tmp_path, rows, kept):
    # `lhpc stack start reticulum` runs without a radio: the daemon in its run order is the one whose kept-running
    # warning ("its next start is refused") and launch gate read this claim; a USB-only box has no SPI bus user; a
    # box with an empty or no hardware list (an SPI board set up before it) keeps the claim.
    if rows is not None:
        radios_fixture.write(tmp_path, rows)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    daemon = [c for _s, c in svc._run_order("reticulum") if c.id == "loraham-daemon"]
    assert len(daemon) == 1                                                       # anchor: the daemon is in the order
    assert any(r.key == "spi.bus.0" for r in daemon[0].resources) is kept


def test_every_setup_until_l5_is_spi():
    # The board setups (config.HW_SETUPS) name SPI boards only; USB radios are rows of the hardware list.
    presets = {p for _label, bands in HW_SETUPS.values() for p in bands.values()}
    assert presets == {"loraham", "uputronics-ce0", "uputronics-ce1", "waveshare-sx1262"}
