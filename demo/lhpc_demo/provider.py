"""The LHPC_SYSTEM_PROVIDER factory for the demo. lhpc's ControllerService calls
`build(paths)` and uses the returned .system/.manifest_path/.wrap_spawn. Set
LHPC_SYSTEM_PROVIDER=lhpc_demo.provider:build in the Pyodide bootstrap."""
from __future__ import annotations

from lhpc.core.probes.backends import CommandResult, FakeSystem, SystemProvider

# What Doctor asks of every box: SPI and GPIO are there, and systemd answers.
_DEVICES = {"/dev/spidev0.0", "/dev/gpiochip0"}
_RUNNING = CommandResult(returncode=0, stdout="running\n", stderr="")


def build(paths):
    fake = FakeSystem(char_devices=set(_DEVICES), commands={
        ("systemctl", "is-system-running"): _RUNNING, ("systemctl", "--user", "is-system-running"): _RUNNING})
    return SystemProvider(system=fake.system, manifest_path=None, wrap_spawn=None)
