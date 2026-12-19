"""LEG-D41 (found by the live leg): a USB radio's daemon start passes --hw <the model variant's preset>; the
daemon's hw parameter admits it, so the start reaches the launch (it was refused "invalid configuration: hw:
'meshstick-1262' not in (…)" before any launch)."""
import pytest
import radios_fixture
import repo_paths

from lhpc.core import radios, usb_access
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from lhpc.core.usb_access import Probe

STICKS = repo_paths.REPO / "tests" / "data" / "usb_sysfs" / "meshstick"     # the Meshstick on 1-1.3, no serial


def test_a_usb_radios_daemon_start_reaches_the_launch_with_its_preset(tmp_path, monkeypatch):
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"),
                                    radios.Radio("r3", "stick", "meshstick-1262", "868", usb_port="1-1.3")))
    real_scan = usb_access.scan
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: real_scan(STICKS))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: Probe.PRESENT)
    monkeypatch.setattr(ControllerService, "hardware_configured", lambda self: True)
    monkeypatch.setattr(ControllerService, "radio_bands", lambda self: ["433", "868"])
    for name in ("is_built", "_source_present"):
        monkeypatch.setattr(ControllerService, name, lambda self, c: True)
    monkeypatch.setattr(ControllerService, "install_blocker", lambda self, c: "")
    spawned = []

    def spawn(self, argv, log, cwd=None, env=None):
        spawned.append(list(argv))
        raise OSError("captured (no process)")
    monkeypatch.setattr(Lifecycle, "_real_spawn", spawn)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.start("daemon", apply=True, band="868")
    assert spawned, res.details                                   # the launch was reached (then captured)
    argv = spawned[0]
    assert argv[argv.index("--hw") + 1] == "meshstick-1262" and argv[argv.index("--id") + 1] == "r3"
    assert not any("invalid configuration" in line for line in res.details), res.details


def test_a_shared_band_starts_each_radios_daemon_with_its_own_preset(tmp_path, monkeypatch):
    # Item 16 (DEC-W53), replacing PKT-D20 item 5's refusal: the board's r2 and an added stick r3 on 868 each get
    # their own 868 daemon, the board's with its preset and the stick's with its own.
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"),
                                    radios.Radio("r2", "high", "loraham", "868"),
                                    radios.Radio("r3", "stick", "meshstick-1262", "868", usb_port="1-1.3")))
    real_scan = usb_access.scan
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: real_scan(STICKS))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: Probe.PRESENT)
    monkeypatch.setattr(ControllerService, "hardware_configured", lambda self: True)
    monkeypatch.setattr(ControllerService, "radio_bands", lambda self: ["433", "868"])
    for name in ("is_built", "_source_present"):
        monkeypatch.setattr(ControllerService, name, lambda self, c: True)
    monkeypatch.setattr(ControllerService, "install_blocker", lambda self, c: "")
    spawned = []
    monkeypatch.setattr(Lifecycle, "_real_spawn", lambda self, argv, *a, **k: spawned.append(argv))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.start("daemon", apply=True, band="868")
    assert [(a[a.index("--id") + 1], a[a.index("--hw") + 1]) for a in spawned] == [
        ("r2", "loraham"), ("r3", "meshstick-1262")], res.details
    assert not any("two enabled radios" in line for line in res.details), res.details


REBOOT = ("reboot required: config.txt asks for soft SPI chip selects, but the running kernel booted with kernel")


@pytest.mark.parametrize("band, launched, ok, line", [
    ("868", ["r3"], True, "  [ok] start daemon r3 --radio 868"),
    ("433", [], False, f"  [fail] start daemon r1 --radio 433: {REBOOT}")], ids=["usb-r3", "spi-r1"])
def test_only_an_spi_radios_daemon_waits_for_the_reboot_a_chip_select_change_needs(tmp_path, monkeypatch, real_spawn,
                                                                                   band, launched, ok, line):
    # the daemon's spi.bus.0 claim is `claims_if = "spi"`: a USB stick's daemon does not use the SPI bus
    from lhpc.core import spi_mode
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"),
                                    radios.Radio("r3", "stick", "meshstick-1262", "868", usb_port="1-1.3")))
    real_scan = usb_access.scan
    monkeypatch.setattr(usb_access, "scan", lambda *a, **k: real_scan(STICKS))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: Probe.PRESENT)
    monkeypatch.setattr(ControllerService, "hardware_configured", lambda self: True)
    monkeypatch.setattr(ControllerService, "radio_bands", lambda self: ["433", "868"])
    for name in ("is_built", "_source_present"):
        monkeypatch.setattr(ControllerService, name, lambda self, c: True)
    monkeypatch.setattr(ControllerService, "install_blocker", lambda self, c: "")
    monkeypatch.setattr(spi_mode, "read_config_txt", lambda paths=None: "dtparam=spi=on\ndtoverlay=spi0-0cs\n")
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: "kernel")
    spawned, replies = [], {}

    def spawn(self, argv, log_path, cwd=None, env=None):    # an ownable sleeper as r3's daemon, its CONF READY once up
        spawned.append(list(argv))
        replies["/fake/state/loraham/loraconf-r3.sock"] = b"STATUS RADIO=READY ID=r3 BOUND=-@1-1.3 TXMODE=MANAGED\n"
        return real_spawn(argv, log_path, cwd, env)
    monkeypatch.setattr(Lifecycle, "_real_spawn", spawn)
    svc = ControllerService(system=FakeSystem(unix_replies=replies).system, paths=Paths(runtime_root=tmp_path))
    res = svc.start("daemon", apply=True, band=band)
    assert res.ok is ok and line in res.details, (res.summary, res.details)        # the status + its whole line
    assert [a[a.index("--id") + 1] for a in spawned] == launched, res.details
    assert [d for d in res.details if REBOOT in d] == ([] if ok else [line]), res.details
