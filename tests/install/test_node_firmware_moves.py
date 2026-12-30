"""LHPC moves the firmware of MeshCom's node, and the node's own source stays: `lhpc update meshcom --yes` builds the node
with the new firmware.

Through cli.main(["install" | "build" | "update", ...]) on a small manifest with the real ids. The two upstreams are local
repositories behind git's `insteadOf` rewrite; the node's `setup.sh` records the firmware's commit as the real one does."""
import pytest

from lhpc.adapters.cli import main as cli
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import RealSystem
from lhpc.core.services import ControllerService

NODE, FIRMWARE = "https://github.com/up/node", "https://github.com/up/firmware"
AGAIN = "  meshcom-qemu: built again, because of its firmware"
SETUP = '#!/bin/sh\nmkdir -p .run && echo "$4" > .run/meshcom-source.sha && echo built > flash.bin\n'


@pytest.fixture
def box(tmp_path, git, make_repo, monkeypatch, capsys):
    """`b.pins` = LHPC's pins of (node, firmware); `b.move(which)` = a new commit there; its sha."""
    ups = {NODE: tmp_path / "node", FIRMWARE: tmp_path / "firmware"}
    pins = [make_repo(ups[NODE], {"scripts/setup.sh": SETUP, ".gitignore": ".run\nflash.bin\n"}), make_repo(ups[FIRMWARE])]
    (ups[NODE] / "scripts/setup.sh").chmod(0o755)
    git(ups[NODE], "commit", "-qam", "executable")
    pins[0] = git(ups[NODE], "rev-parse", "HEAD")
    for up in ups.values():
        git(up, "branch", "-M", "main")
    cfg = tmp_path / "gitconfig"
    cfg.write_text("".join(f'[url "file://{up}"]\n\tinsteadOf = {url}\n' for url, up in ups.items())
                   + '[protocol "file"]\n\tallow = always\n')
    monkeypatch.setitem(backends._FIXED_ENV, "GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setitem(backends._FIXED_ENV, "GIT_CONFIG_SYSTEM", "/dev/null")
    rt = tmp_path / "rt"
    (rt / "config").mkdir(parents=True)

    class Box:
        node = rt / "src/node"

        def svc(self):
            (tmp_path / "m.toml").write_text(
                '[[stack]]\nid = "meshcom"\nname = "MeshCom"\nmain = "meshcom-qemu"\n'
                '[[stack.component]]\nid = "meshcom-qemu"\nname = "node"\nkind = "service"\nrun_argv = ["true"]\n'
                'readiness = "process"\nbuild_marker = "flash.bin"\n'
                f'build_steps = [{{ argv = ["scripts/setup.sh", "--src", "{FIRMWARE}", "--ref", "{{pin:src/firmware}}"] }}]\n'
                f'[stack.component.source]\npath = "src/node"\nremote = "{NODE}"\nbranch = "main"\npin_commit = "{self.pins[0]}"\n'
                '[[stack.component]]\nid = "meshcom-firmware"\nname = "firmware"\nkind = "firmware"\ntx_capable = false\noptional = true\n'
                f'[stack.component.source]\npath = "src/firmware"\nremote = "{FIRMWARE}"\nbranch = "main"\npin_commit = "{self.pins[1]}"\n')
            return ControllerService(manifest_path=tmp_path / "m.toml", system=RealSystem(), paths=Paths(runtime_root=rt))

        def move(self, which):
            up = list(ups.values())[which]
            git(up, "commit", "-q", "--allow-empty", "-m", "next")
            return git(up, "rev-parse", "HEAD")

        def install(self, firmware_copy):
            """From Known working, and built. `firmware_copy`: the source of the optional part meshcom-firmware stays."""
            assert cli.main(["install", "meshcom", "--source", "pinned", "--yes"]) == 0
            assert firmware_copy or cli.main(["uninstall", "meshcom-firmware", "--yes"]) == 0
            assert (rt / "src/firmware").exists() is firmware_copy
            assert self.cli("build", "meshcom") == tuple(self.pins)

        def cli(self, *argv):
            assert cli.main([*argv, "--yes"]) == 0
            return git(self.node, "rev-parse", "HEAD"), (self.node / ".run/meshcom-source.sha").read_text().strip()

        def plan(self):
            """What the dry run of `lhpc update meshcom` says of the node."""
            capsys.readouterr()
            assert cli.main(["update", "meshcom"]) == 0
            return [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("  meshcom-qemu: ")]
    b = Box()
    b.pins = pins
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: b.svc())
    return b


@pytest.mark.parametrize("firmware_copy", [True, False])
def test_a_node_on_manual_takes_the_new_firmware_at_an_update(box, firmware_copy):
    """Its plan names the build also where the firmware's own source is a part of the update."""
    box.install(firmware_copy)
    node, _ = box.cli("update", "meshcom", "--source", "manual")
    [stays] = box.plan()
    assert "nothing is fetched" in stays
    box.pins[1] = box.move(1)
    assert box.plan() == [stays, AGAIN]
    assert box.svc().unbuilt_components("meshcom") == ["meshcom-qemu"]
    assert box.cli("update", "meshcom") == (node, box.pins[1])
    assert box.svc().unbuilt_components("meshcom") == []


@pytest.mark.parametrize("shape", ["full", "shallow", "moved-by-hand"])
def test_a_node_ahead_of_known_working_takes_the_new_firmware_at_an_update(box, git, capsys, shape):
    """No source moves at the update, its dry run names the build. A shallow checkout alone cannot tell that it is ahead."""
    box.install(firmware_copy=False)
    before, ahead = box.pins[0], box.move(0)
    if shape == "moved-by-hand":
        git(box.node, "pull", "-q", str(box.node.parents[2] / "node"), "main")
        box.cli("build", "meshcom")
    else:
        box.pins[0] = ahead
        box.cli("update", "meshcom")
        box.pins[0] = before                                     # an LHPC with the older pin
    if shape == "shallow":
        git(box.node, "fetch", "-q", "--depth", "1", f"file://{box.node.parents[2] / 'node'}", "main")
        assert git(box.node, "rev-parse", "--is-shallow-repository") == "true"
    assert git(box.node, "rev-parse", "HEAD") == ahead and box.svc().unbuilt_components("meshcom") == []
    box.pins[1] = box.move(1)
    assert box.cli("update", "meshcom") == (ahead, box.pins[1])
    assert box.svc().unbuilt_components("meshcom") == []
    capsys.readouterr()
    box.cli("update", "meshcom")
    assert "Nothing to update for 'meshcom'" in capsys.readouterr().out
    [kept] = box.plan()
    assert "is not newer than the installed version: kept" in kept
    box.pins[1] = box.move(1)
    assert box.plan() == [kept, AGAIN]
