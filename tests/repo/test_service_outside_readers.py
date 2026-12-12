"""The lab (testlab/lhpc_testlab), the hardware kit (testlab/hardware) and the demo (demo/lhpc_demo) read members of
ControllerService and of its Lifecycle, many of them private. None of these readers runs in this suite, so a rename in
lhpc/ would break them only in a lab or kit run. This test reads their source and looks every member they name up on a
real service.

Scan set (non-test code): testlab/lhpc_testlab/*.py, testlab/hardware/**/*.sh and *.py, demo/lhpc_demo/**/*.py.
Receivers: `svc.<name>` and `ControllerService().<name>` (every name) and `s._<name>` (private names only: `s` names
other things too) are looked up on the service; `_lifecycle().<name>` and `life.<name>` on its Lifecycle. A reader
that uses another receiver name is not seen: add its pattern here."""
import inspect
import re

import repo_paths

from lhpc.core.manifest import default_manifest_path
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

SCAN = ("testlab/lhpc_testlab/*.py", "testlab/hardware/**/*.sh", "testlab/hardware/**/*.py", "demo/lhpc_demo/**/*.py")
SERVICE = (re.compile(r"\bsvc\.(\w+)"), re.compile(r"ControllerService\(\)\.(\w+)"), re.compile(r"\bs\.(_\w+)"))
LIFECYCLE = (re.compile(r"_lifecycle\(\)\.(\w+)"), re.compile(r"\blife\.(\w+)"))
# Private members the readers use today, at least one that only each receiver pattern sees. The scan must find
# them, so a scan that lost a receiver or the kit fails; a glob that matches no file fails by itself.
ANCHORS = {"svc._admission_guard", "svc._page_ports", "svc._stack_webs_candidates", "svc._stop_intent_stacks",
           "svc._lifecycle", "life._original_ceased", "life._spawn"}


def _has(obj, name):
    """True when the instance or its class holds `name`; runs no property and calls nothing."""
    try:
        inspect.getattr_static(obj, name)
    except AttributeError:
        return False
    return True


def test_every_member_the_lab_demo_and_kit_read_exists(tmp_path):
    svc = ControllerService(manifest_path=default_manifest_path(), system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    owners = ((SERVICE, svc, "svc"), (LIFECYCLE, svc._lifecycle(), "life"))
    seen, missing = set(), []
    for glob in SCAN:
        paths = sorted(repo_paths.REPO.glob(glob))
        assert paths, f"{glob} matches no file"
        for path in paths:
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for patterns, obj, tag in owners:
                    for pattern in patterns:
                        for match in pattern.finditer(line):
                            name = f"{tag}.{match.group(1)}"
                            seen.add(name)
                            if not _has(obj, match.group(1)):
                                missing.append(f"{path.relative_to(repo_paths.REPO)}:{lineno} {name}")
    assert seen >= ANCHORS, f"the scan no longer sees {sorted(ANCHORS - seen)}"
    assert not missing, "read outside lhpc/ but missing on the service:\n" + "\n".join(missing)
