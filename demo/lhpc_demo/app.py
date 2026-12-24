"""Build the demo Flask app: the real lhpc console wired to the simulating DemoService.
Used by the Pyodide bootstrap (and tests)."""
from __future__ import annotations

import os

# The firewall's paths resolve once, when lhpc.core.firewall is imported (LHPC_FW_PATH_PREFIX): a demo-owned prefix,
# so the log fixture's firewall.log never lands in a host's /run when the demo runs under CPython (Pyodide's is its own).
os.environ.setdefault("LHPC_FW_PATH_PREFIX", "/tmp/lhpcroot/fw")

from . import shims

shims.install()   # fcntl no-op MUST precede any lhpc import that pulls it in


def build_app(service=None):
    from lhpc.adapters.web.app import create_app
    from lhpc.core import service_system

    from . import logs_fixture
    from .service import DemoService
    svc = service or DemoService()
    # A browser has no kernel boot id, which a Wi-Fi switch and the ownership records need: a fixed one, in the file lhpc
    # reads instead.
    bid = svc.paths.under("boot_id")
    bid.write_text("00000000-0000-4000-8000-0000000000d1\n", encoding="ascii")
    os.environ["LHPC_BOOT_ID_FILE"] = str(bid)
    # Certificates need a verified clock, and a browser has no kernel to ask: the clock state the Time page shows.
    service_system.read_kernel_time_state = svc._kernel_time_state
    logs_fixture.install(svc.paths)        # the log windows' fixed box logs
    return create_app(service_factory=lambda: svc), svc
