"""The LHPC_SYSTEM_PROVIDER factory for the demo. lhpc's ControllerService calls
`build(paths)` and uses the returned .system/.manifest_path/.wrap_spawn. Set
LHPC_SYSTEM_PROVIDER=lhpc_demo.provider:build in the Pyodide bootstrap."""
from __future__ import annotations

from lhpc.core.probes.backends import FakeSystem, SystemProvider


def build(paths):
    return SystemProvider(system=FakeSystem().system, manifest_path=None, wrap_spawn=None)
