"""The test lab's image (.devcontainer/Dockerfile) installs every apt package the requirements of the stacks its heavy
acceptance lane START legs boot name (testlab.yml: "the binary meshcom (qemu-system-xtensa) and meshtastic START
legs"): a requirement it lacks refuses that start in the lab. A repository invariant (it reads the Dockerfile and the
manifest), not behaviour."""
import re

import pytest
import repo_paths

from lhpc.core.manifest import load_manifest


def _image_packages() -> set:
    text = (repo_paths.REPO / ".devcontainer" / "Dockerfile").read_text()
    blocks = re.findall(r"apt-get install -y((?:[^\n]*\\\n)*[^\n]*)", text)
    return {w for b in blocks for w in b.split("&&")[0].replace("\\", " ").split() if not w.startswith("-")}


def _apt_packages(install: str) -> list:
    """The packages of an `apt` / `apt-get` install line, its flags left out (lhpc-binaries' builder reads them so)."""
    words = install.split()
    if not ({"apt", "apt-get"} & set(words) and "install" in words):
        return []
    return [w for w in words[words.index("install") + 1:] if not w.startswith("-")]


@pytest.mark.parametrize("stack_id", ["meshtastic", "meshcom"])
def test_the_lab_image_installs_every_apt_package_a_started_stack_requires(stack_id):
    stack = next(s for s in load_manifest() if s.id == stack_id)
    wanted = [(c.id, p) for c in stack.components for r in c.requires for p in _apt_packages(r.install)]
    assert wanted, stack_id                                                      # anchor: the stack names apt packages
    have = _image_packages()
    assert "libyaml-cpp-dev" in have, sorted(have)                               # anchor: the install list was read
    assert [w for w in wanted if w[1] not in have] == []
