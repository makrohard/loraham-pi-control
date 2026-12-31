"""The MeshCom firmware at the user's own pin and address: `lhpc build meshcom-qemu` fetches it there and records it."""
import dataclasses

import pytest
from seams import readable_heads
import settings_fixture

from lhpc.core import binary_receipt as binary_receipt_mod
from lhpc.core import firmware_pin, source_registry, update_plan
from lhpc.core.config import ConfigError
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService

PIN, LATER, FORK = "c" * 40, "d" * 40, "https://github.com/someone/MeshCom-Firmware.git"


@pytest.fixture
def box(tmp_path):
    (tmp_path / "config").mkdir()

    class Box(FakeSystem):
        steps_fail = False

        def run(self, argv, timeout, cwd=None, env=None):
            res = super().run(argv, timeout, cwd, env)
            if argv[0].endswith((".sh", "/pip", "python3")):                    # a step of the build
                return CommandResult(1 if self.steps_fail and "setup.sh" in argv[0] else 0, "", "")
            return res

        def lane(self, lane):
            assert source_registry.write_record(self.svc._paths, source_registry.RegistryRecord(
                source_rel=self.node().source.path, remote=self.node().source.remote, selector=lane,
                resolved_commit="a" * 40, adopted_at=1.0, txn_id="t1", components=("meshcom-qemu",)))
            self.svc.invalidate_snapshot()

        def save(self, pin="", remote=""):
            tables = [f'[{name}]\nmeshcom-firmware = "{value}"\n' for name, value in (("pins", pin), ("remotes", remote)) if value]
            (tmp_path / "config" / "local.toml").write_text("".join(tables))
            self.svc._invalidate_config()

        def node(self):
            return self.svc.stack("meshcom").component("meshcom-qemu")

        def build(self):
            """(whether `lhpc build` succeeded, the address and commit it fetched the firmware from)."""
            self.calls.clear()
            ok = self.svc.build("meshcom-qemu", apply=True).ok
            fetch = next(a for a in self.calls if a[0].endswith("setup.sh"))
            return ok, (fetch[fetch.index("--src") + 1], fetch[fetch.index("--ref") + 1])

        def built(self):
            self.svc.invalidate_snapshot()                                      # a request of its own
            return "meshcom-qemu" not in self.svc.unbuilt_components("meshcom")
    b = Box(commands=readable_heads(tmp_path))
    b.svc = ControllerService(system=b.system, paths=Paths(runtime_root=tmp_path))
    b.svc._paths.resolve_source(b.node().source.path).mkdir(parents=True)
    firmware = b.svc.stack("meshcom").component("meshcom-firmware").source
    b.manifest = (firmware.remote, firmware.pin_commit)
    b.lane("pinned")
    return b


def test_a_box_without_an_own_pin_or_address_builds_as_before_and_stays_built(box):
    manifest = box.svc.stacks()
    assert not box.built() and box.build() == (True, box.manifest) and box.built()
    box.lane("manual")
    assert box.built() and box.svc.stacks() == manifest
    box.save(pin=box.manifest[1], remote=box.manifest[0].removesuffix(".git"))   # what the manifest names, in other words
    assert box.built() and box.svc.stacks() == manifest


def test_on_manual_the_node_is_built_with_the_pin_and_again_when_it_changes(box):
    box.lane("manual")
    assert box.build()[0]
    for pin, fetched in ((PIN, PIN), (LATER, LATER), ("", box.manifest[1])):
        box.save(pin=pin)
        assert not box.built(), pin
        assert box.build() == (True, (box.manifest[0], fetched)) and box.built(), pin


@pytest.mark.parametrize("lane", ["pinned", "stable", "dev"])
def test_another_lane_ignores_the_pin_and_takes_the_address(box, lane):
    box.lane(lane)
    assert box.build()[0]
    box.save(pin=PIN)
    assert box.built() and box.build() == (True, box.manifest)
    box.save(pin=PIN, remote=FORK)
    assert not box.built() and box.build() == (True, (FORK, box.manifest[1])) and box.built()
    box.save(pin=PIN)
    assert not box.built()


def test_back_from_manual_the_node_is_built_with_known_working_again(box):
    box.save(pin=PIN)
    box.lane("manual")
    assert box.build()[1][1] == PIN and box.built()
    box.lane("pinned")
    assert not box.built() and box.build() == (True, box.manifest) and box.built()


def test_a_build_that_fails_leaves_the_firmware_to_be_built(box):
    box.lane("manual")
    assert box.build()[0]
    box.save(pin=PIN)
    box.steps_fail = True
    assert box.build() == (False, (box.manifest[0], PIN)) and not box.built()
    box.steps_fail = False
    assert box.build()[0] and box.built()


def test_nothing_is_built_while_the_settings_do_not_read(box):
    # the node's build would fetch the manifest's firmware in place of the pin
    box.lane("manual")
    box.save(pin=PIN)
    repair = settings_fixture.spoil(box.svc._paths.runtime_root)
    box.calls.clear()
    with pytest.raises(ConfigError, match=settings_fixture.LINE):
        box.svc.build("meshcom-qemu", apply=True)
    assert not any(a[0].endswith("setup.sh") for a in box.calls)
    repair()
    assert box.build() == (True, (box.manifest[0], PIN))


def test_a_binary_keeps_the_firmware_of_known_working(box, binary_receipt):
    manifest = box.svc.stacks()
    receipt = binary_receipt(box.svc, "meshcom")
    box.save(pin=PIN, remote=FORK)
    box.lane("manual")
    assert box.svc.on_binary_channel("meshcom") and box.svc.stacks() == manifest
    replaced = dataclasses.replace(receipt, registry_baseline={box.node().source.path: "t0"})      # sources came after it
    assert binary_receipt_mod.write_receipt(box.svc._paths, replaced)
    box.svc.invalidate_snapshot()
    assert box.build()[1] == (FORK, PIN)


def test_values_edited_by_hand_that_are_no_commit_and_no_address_are_not_used(box):
    manifest = box.svc.stacks()
    box.lane("manual")
    box.save(pin="dev", remote="--upload-pack=x")
    assert box.svc.stacks() == manifest


def test_an_update_of_the_node_alone_is_confirmed_for_the_firmware_too(box):
    """The node's build fetches it: its pin and its address are part of the plan."""
    parts = [(box.svc.stack("meshcom"), box.node())]

    def plan(lane):
        sel = {box.node().source.path: lane}
        return update_plan.pins(box.svc, box.svc.config(), parts, sel, {}, {}, ()), update_plan.details(box.svc, parts, sel, {}, {}, {})[1:]
    box.lane("manual")
    box.save(pin=PIN)
    first, lines = plan("manual")
    assert len(lines) == 1 and lines[0].startswith("  meshcom-firmware: ") and PIN[:9] in lines[0] and box.manifest[0] in lines[0]
    box.save(pin=LATER)
    second, _ = plan("manual")
    box.save(pin=LATER, remote=FORK)
    third, lines = plan("manual")
    assert len({first, second, third}) == 3 and FORK in lines[0]
    assert plan("pinned")[1] == []                                              # another lane has no pin to confirm


@pytest.mark.parametrize("parts, lane, said", [(["meshcom-firmware"], "manual", True), (["meshcom-firmware"], "dev", False),
                                               (["meshcom-qemu", "meshcom-firmware"], "manual", False)])
def test_an_update_of_the_firmware_alone_says_that_the_node_decides(box, parts, lane, said):
    items = [(box.svc.stack("meshcom"), box.svc.stack("meshcom").component(p)) for p in parts]
    lines = update_plan.details(box.svc, items, dict.fromkeys((c.source.path for _, c in items), lane), {}, {}, {})
    assert any("choose Manual there or at the app" in line for line in lines) is said, lines


def test_the_firmware_updated_with_its_node_is_in_the_plan_once(box):
    box.lane("manual")
    firmware = box.svc.stack("meshcom").component("meshcom-firmware")
    assert firmware_pin.with_node(box.svc, [box.node()]) == [firmware]
    assert firmware_pin.with_node(box.svc, [box.node(), firmware]) == firmware_pin.with_node(box.svc, [firmware]) == []
