"""L1 (DEC-W339), through the lab's public path: the reset installs the stacks our binaries cover on this machine
(aarch64: meshcom and meshtastic; x86_64: meshcom) from the binary mirror the workflow filled before the lanes
(LHPC_BINARY_MIRROR), and a reset whose mirror lacks the files fails closed, naming the mirror, instead of fetching
live. With no mirror set these skip; another machine skips with its name."""
from __future__ import annotations

import os
import platform

import pytest
from lhpc_testlab.testing import LabServer

# The stacks lhpc-binaries publishes per machine (the workflow's BIN_STACKS of each leg).
BINARY_STACKS = {"aarch64": ("meshcom", "meshtastic"), "arm64": ("meshcom", "meshtastic"), "x86_64": ("meshcom",)}

pytestmark = pytest.mark.skipif(not os.environ.get("LHPC_BINARY_MIRROR"),
                                reason="the binary mirror is the CI lane's (LHPC_BINARY_MIRROR unset)")


@pytest.mark.parametrize("stack", ["meshcom", "meshtastic"])
def test_the_reset_installed_the_binary_stack_from_the_mirror(lab, stack):
    machine = platform.machine()
    if machine not in BINARY_STACKS:
        pytest.skip(f"no lhpc-binaries target for machine {machine}")
    if stack not in BINARY_STACKS[machine]:
        pytest.skip(f"{stack} has no binary for {machine}")
    from lhpc.core import binary_receipt
    from lhpc.core.paths import Paths
    state, _rec, why = binary_receipt.receipt_state(Paths(runtime_root=lab.root), stack)
    assert state == "valid", f"{stack}: binary receipt {state} — {why}"


def test_a_reset_with_an_empty_mirror_fails_closed_naming_it(tmp_path_factory):
    empty = tmp_path_factory.mktemp("emptymirror")
    server = LabServer(tmp_path_factory.mktemp("emptyroot") / "runtime")
    server.env["LHPC_BINARY_MIRROR"] = str(empty)
    with pytest.raises(RuntimeError, match=f"index-v3.json is not in the binary mirror {empty}"):
        server.init_and_reset()
