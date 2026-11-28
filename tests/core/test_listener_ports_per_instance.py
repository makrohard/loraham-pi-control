"""K8f S4-4b1 (D2-CTX B5, DEC-W409p/q): the host-listener inventory is per instance. Each instance listens at its own
radio's port of its own base (its store, or the save's value for the saving instance only: base + 133 x (n - 1),
W348), and each radio r1..r64 without a saved instance holds the stack's template instance (the manifest bases), so
a save is refused exactly where two owners would share a port on some radio. Two radios on 433 (r1, r2)."""
import re

import pytest
import radios_fixture

from lhpc.core import instances
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path, rows=(radios_fixture.R1, radios_fixture.R2)):
    radios_fixture.write(tmp_path, rows)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _save(svc, target, values):
    return svc.save_config_bundle(target.partition("@")[0], values=values,
                                  inst=instances.parse_target(svc, target, "start")[1])


def test_a_base_one_step_from_another_instances_base_on_another_radio_saves(tmp_path):
    # kiss@r1 at base 7633 listens on 7633; meshcom@r1 at 7500 listens on 7500 (meshcom@r2 keeps its own 7133): no two
    # owners share a port. red on 617eed17: refused, "port 7500 is already kiss/loraham-kiss-tnc's listener" (the two
    # bases differ by 133, read as one base for every radio)
    svc = _svc(tmp_path)
    assert _save(svc, "kiss@r1", {"kiss_port": "7633"}).ok
    r = _save(svc, "meshcom@r1", {"port": "7500"})
    assert r.ok, r.details


def test_a_port_another_radios_instance_listens_on_is_refused_by_its_instance(tmp_path):
    # kiss@r2 at base 7367 listens on 7500 (r2: + 133); meshcom@r1 at 7500 would listen there too: refused, naming
    # kiss@r2. red on 617eed17: saved (the inventory held kiss's fallback base, r1's 8001, only)
    svc = _svc(tmp_path)
    assert _save(svc, "kiss@r2", {"kiss_port": "7367"}).ok
    r = _save(svc, "meshcom@r1", {"port": "7500"})
    assert not r.ok and r.details == ["meshcom@r1/meshcom-bridge: port 7500 is already kiss@r2/loraham-kiss-tnc's listener"], \
        r.details


def test_a_future_radios_listener_is_named_as_its_template(tmp_path):
    # only r1 on the list: graywolf on a radio added as r2 would start at its manifest base, 8080 + 133 = 8213, so
    # kiss@r1 on 8213 is refused and the owner says it is a future radio's template. red on 617eed17: named
    # "graywolf/graywolf"
    svc = _svc(tmp_path, (radios_fixture.R1,))
    r = _save(svc, "kiss@r1", {"kiss_port": "8213"})
    assert not r.ok and r.details == [
        "kiss@r1/loraham-kiss-tnc: port 8213 is already graywolf@r2 (template)/graywolf's listener"], r.details


def test_a_saved_base_is_judged_on_its_own_radio_not_projected_to_r64(tmp_path):
    # G1-K8F-S4-4B1 B1, DEC-W409s: kiss@r1 at base 60000 listens on 60000 (in range); r2 keeps its own base and a new
    # radio starts from the manifest's, so nothing projects 60000 to r64. red on 3b83a071: refused, "port 60000 on r64
    # gives 68379, outside 1024..65535"
    svc = _svc(tmp_path)
    r = _save(svc, "kiss@r1", {"kiss_port": "60000"})
    assert r.ok, r.details


@pytest.mark.parametrize("body, error", [
    (b"node_name = \n", r"Invalid value \(at line 1, column 13\)"),
    (b"\xff\n", "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte")], ids=["malformed", "not-utf-8"])
@pytest.mark.parametrize("target, values", [("meshtastic@r2", {"node_name": "TEST"}), ("kiss@r1", {"kiss_port": "8050"})],
                         ids=["its-own-file", "another-stacks-save"])
def test_a_port_save_while_a_stack_file_does_not_read_is_refused_naming_the_file(tmp_path, body, error, target, values):
    # no port of that file's instance is known, so no port can be judged (fail-closed); nothing is written
    svc = _svc(tmp_path)
    bad, own = tmp_path / "config/stacks/meshtastic@r2.toml", tmp_path / f"config/stacks/{target}.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(body)
    r = _save(svc, target, values)
    assert (r.ok, r.summary, len(r.details)) == (False, f"Config not saved for '{target.partition('@')[0]}'.", 1), r
    assert re.fullmatch(rf"{re.escape(str(bad))}: {error}", r.details[0]), r.details
    assert bad.read_bytes() == body and (own == bad or not own.exists())
