"""A Settings field emptied and saved: a value that cannot be empty (a number, a port, a choice) is its default again,
a text that may be empty is saved empty."""
import pytest
import radios_fixture
from lhpc.core import commands, instances, radios
from lhpc.core.config import _load_runtime_toml, _stack_config_path
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

ROWS = (radios.Radio("r1", "a", "uputronics", "433", ce="ce0"), radios.Radio("r2", "b", "uputronics", "868", ce="ce1"))


def _svc(tmp_path):
    radios_fixture.write(tmp_path, ROWS)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _save(svc, inst, **values):
    res = svc.save_config_bundle(inst.stack, values=values, inst=inst.copy)
    assert res.ok, res.details
    return _load_runtime_toml(svc._paths, _stack_config_path(svc._paths, inst.stack, inst.copy))


class _On:
    def __init__(self, svc, stack, rid):
        self.stack, self.copy = stack, instances.copy_of(svc, stack, rid)[0]


@pytest.mark.parametrize(("stack", "rid", "key", "set_to"), [
    ("kiss", "r1", "kiss_port", "8050"), ("kiss", "r2", "rx_freq", "869.4"), ("graywolf", "r1", "igate_server", "a.example"),
    ("meshtastic", "r1", "file_cs", "9"), ("meshtastic", "r1", "region", "US"), ("reticulum", "r2", "file_frequency", "869500000")])
def test_an_emptied_number_port_or_choice_leaves_no_stored_value(tmp_path, stack, rid, key, set_to):
    svc = _svc(tmp_path)
    inst = _On(svc, stack, rid)
    assert _save(svc, inst, **{key: set_to})[key] == set_to
    assert key not in _save(svc, inst, **{key: ""})


def test_an_emptied_backend_follows_the_radio_again(tmp_path):
    svc = _svc(tmp_path)
    copy = _On(svc, "meshtastic", "r1").copy
    for value, stored in (("spi", {"backend": "spi"}), ("", {})):
        res = svc.save_config_bundle("meshtastic", values={"backend": value}, inst=copy, chosen=True)
        assert res.ok, res.details
        assert _load_runtime_toml(svc._paths, _stack_config_path(svc._paths, "meshtastic", copy)) == stored


def test_after_a_pin_and_a_backend_were_emptied_the_defaults_follow_a_change_of_the_radio(tmp_path):
    """The stored value is gone, not replaced by the default of the day."""
    def start_takes(svc):
        copy = _On(svc, "meshtastic", "r1").copy
        rows = {r["key"]: r["value"] for g in svc.config_param_groups("meshtastic", inst=copy) for r in g["rows"]}
        return svc.file_config_values("meshtastic", inst=copy)["cs"], rows["backend"]
    svc = _svc(tmp_path)
    copy = _On(svc, "meshtastic", "r1").copy
    for values, taken in (({"file_cs": "9", "backend": "daemon"}, ("9", "daemon")), ({"file_cs": "", "backend": ""}, ("8", "spi"))):
        res = svc.save_config_bundle("meshtastic", values=values, inst=copy, chosen=True)
        assert res.ok, res.details
        assert start_takes(svc) == taken
    for row, taken in ((radios.Radio("r1", "a", "uputronics", "433", ce="ce1"), ("7", "spi")),
                       (radios.Radio("r1", "s", "ch341-rfm98pw-433", "433", usb_serial="CHE1W433"), (None, "daemon"))):
        radios_fixture.write(tmp_path, (row,))
        cs, backend = start_takes(ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)))
        assert (cs if backend == "spi" else None, backend) == taken         # a stick has no SPI pins


def test_the_next_start_takes_the_default_port_after_the_field_was_emptied(tmp_path):
    svc = _svc(tmp_path)
    inst = _On(svc, "kiss", "r1")
    _save(svc, inst, kiss_port="8050")
    _save(svc, inst, kiss_port="")
    comp = svc.stack("kiss").component("loraham-kiss-tnc")
    port = next(p for p in comp.run_params if p.name == "kiss_port")
    assert commands._param_raw(port, dict(svc.stack_config("kiss", "433", inst.copy)), inst.copy) == "8001"


def test_an_emptied_port_is_checked_against_the_other_ports_as_its_default(tmp_path):
    svc = _svc(tmp_path)
    kiss = _On(svc, "kiss", "r1")
    _save(svc, kiss, kiss_port="8050")
    _save(svc, _On(svc, "meshcom", "r1"), port="8001")
    res = svc.save_config_bundle("kiss", values={"kiss_port": ""}, inst=kiss.copy)
    assert not res.ok and any("8001" in d and "meshcom" in d for d in res.details), res.details


def test_a_text_that_may_be_empty_stays_empty(tmp_path):
    svc = _svc(tmp_path)
    assert _save(svc, _On(svc, "chat", "r1"), file_aprs_path="")["file_aprs_path"] == ""
