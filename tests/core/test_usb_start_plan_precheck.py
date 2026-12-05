"""B5 minimum, Table P wired: a USB radio's daemon start is checked against the attached sticks and its node's
access before anything launches (radio_start.usb_precheck → usb_flow.start_precheck). An SPI row is unchanged."""
import shutil

import pytest
import radios_fixture
import repo_paths

from lhpc.core import radio_start, radios, usb_access
from lhpc.core.paths import Paths
from lhpc.core.probes import backends
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from lhpc.core.usb_access import Probe

STICKS = repo_paths.REPO / "tests" / "data" / "usb_sysfs" / "meshstick"     # the Meshstick on 1-1.3, no serial
REAL_SCAN = usb_access.scan


def _svc(tmp_path, row, monkeypatch, access=Probe.PRESENT, sticks=STICKS):
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"), row))
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: REAL_SCAN(sticks))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: access)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


SERIALLESS = radios.Radio("r2", "stick", "meshstick-1262", "868", usb_port="1-1.3")


@pytest.mark.parametrize("row,access,sticks,refusal", [
    (SERIALLESS, Probe.PRESENT, STICKS, ""),
    (SERIALLESS, Probe.UNKNOWN, STICKS, ""),                         # the daemon decides (P11)
    (SERIALLESS, Probe.ABSENT, STICKS, f"r2: no access to /dev/bus/usb/001/005; {radio_start.USB_SETUP_HINT}"),
    (radios.Radio("r2", "stick", "meshstick-1262", "868", usb_port="1-1.9"), Probe.PRESENT, STICKS,
     "r2: no stick on port 1-1.9: plug the stick into port 1-1.9"),
    (SERIALLESS, Probe.PRESENT, "/nonexistent-sys", "r2: USB devices cannot be listed"),
    # DEC-W35: the start opens the stick by the port its serial is listed on, so a serial not plugged in refuses
    (radios.Radio("r2", "stick", "meshstick-1262", "868", usb_serial="CHE1W868"), Probe.ABSENT, STICKS,
     "r2: no stick with serial CHE1W868 is plugged in"),
])
def test_a_usb_radios_start_plan_carries_the_precheck(tmp_path, monkeypatch, row, access, sticks, refusal):
    svc = _svc(tmp_path, row, monkeypatch, access, sticks)
    params, why, _notes = radio_start.start_plan(svc, "r2")
    assert why == refusal
    assert params is not None                                         # the plan is computed; the refusal decides


def test_an_spi_radio_never_asks_usb(tmp_path, monkeypatch):
    svc = _svc(tmp_path, SERIALLESS, monkeypatch)
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: pytest.fail("an SPI row scanned USB"))
    assert radio_start.start_plan(svc, "r1")[1] == ""


def test_a_refused_usb_radio_is_never_launched(tmp_path, monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    svc = _svc(tmp_path, radios.Radio("r2", "stick", "meshstick-1262", "868", usb_port="1-1.9"), monkeypatch)
    monkeypatch.setattr(ControllerService, "hardware_configured", lambda self: True)
    monkeypatch.setattr(ControllerService, "radio_bands", lambda self: ["433", "868"])
    for name in ("is_built", "_source_present"):
        monkeypatch.setattr(ControllerService, name, lambda self, c: True)
    monkeypatch.setattr(ControllerService, "install_blocker", lambda self, c: "")
    launched = []
    monkeypatch.setattr(Lifecycle, "start", lambda self, s, c, *a, **k: launched.append((c.id, k.get("band"))))
    res = svc.start("daemon", apply=True, band="868")
    assert not res.ok and launched == []
    assert "  [BLOCKED] daemon on 868: r2: no stick on port 1-1.9: plug the stick into port 1-1.9" in res.details


def test_the_access_inputs_are_the_librarys_types(monkeypatch):
    # The library judges groups only as a frozenset (anything else is UNKNOWN): the real reader, fed fixed answers at
    # its OS boundaries (ids, the account, the group table), gives frozensets of names and an int euid.
    import grp
    import pwd
    import types
    from lhpc.core.usb_access import Membership
    names = {1000: "dev", 46: "plugdev"}
    monkeypatch.setattr(backends.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(backends.os, "getegid", lambda: 1000)
    monkeypatch.setattr(backends.os, "getgroups", lambda: [1000, 46])
    monkeypatch.setattr(backends, "_gid_name", lambda gid: names[gid])
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_name="dev", pw_gid=1000))
    monkeypatch.setattr(grp, "getgrall", lambda: [types.SimpleNamespace(gr_name="plugdev", gr_mem=["dev"]),
                                                  types.SimpleNamespace(gr_name="gpio", gr_mem=["other"])])
    effective, configured, euid = backends.host_usb_groups()
    assert (effective, configured, euid) == (frozenset({"dev", "plugdev"}), frozenset({"dev", "plugdev"}), 1000)
    assert type(effective) is frozenset and type(configured) is frozenset
    assert usb_access.plugdev(effective, configured) is Membership.MEMBER


def test_a_group_that_cannot_be_named_is_unknown_never_no_access(monkeypatch):
    def unnamed(gid):
        raise KeyError(gid)
    monkeypatch.setattr(backends, "_gid_name", unnamed)
    effective, configured, _euid = backends.host_usb_groups()
    assert (effective, configured) == (None, None)
    from lhpc.core.usb_access import Membership
    assert usb_access.plugdev(effective, configured) is Membership.UNKNOWN


def test_the_usb_groups_come_from_the_services_system():
    # A fake answers from its own group fields (euid -1 = unknown: no real /dev node is judged); a System without a
    # reader names no group, UNKNOWN everywhere. Neither reads this host's groups.
    spi_gpio = frozenset({"spi", "gpio"})
    assert radio_start._groups(FakeSystem().system) == (spi_gpio, spi_gpio, -1)
    bare = backends.System(runner=None, procfs=None, fs=None, unix=None)
    assert radio_start._groups(bare) == (None, None, -1)


def test_the_start_precheck_judges_the_node_with_the_systems_groups(tmp_path, monkeypatch):
    svc = _svc(tmp_path, SERIALLESS, monkeypatch)
    seen = []

    def node_access(device, effective_groups, euid, **kw):           # a recorder with node_access's signature
        seen.append((effective_groups, euid))
        return Probe.PRESENT
    monkeypatch.setattr(usb_access, "node_access", node_access)
    assert radio_start.start_plan(svc, "r2")[1] == ""
    assert seen == [(frozenset({"spi", "gpio"}), -1)]                   # the fake's groups, never the host's


@pytest.mark.parametrize("groups, rule, want", [
    (frozenset({"plugdev"}), True, ("plugdev_member", "rule_current")),
    (None, False, ("plugdev_absent", "rule_missing")),
], ids=["set", "default"])
def test_the_doctors_group_and_rule_lines_read_the_services_system(tmp_path, monkeypatch, groups, rule, want):
    """The pair: "default" is its control (green before the fix on a host without plugdev and without the rule, as a
    CI runner); the pair is red on any host."""
    from lhpc.core.usb_flow import DOCTOR_TEXTS
    _svc(tmp_path, SERIALLESS, monkeypatch)                            # the hardware list, the scan and node stubs
    fake = FakeSystem() if groups is None else FakeSystem(effective_group_names=groups, configured_group_names=groups)
    if rule:
        fake.etc_root = radios_fixture.udev_rule_root(tmp_path)
    lines = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path)).doctor().details
    for key in want:
        assert "  " + DOCTOR_TEXTS[key] in lines, (key, lines)


def test_the_doctor_prints_the_usb_lines_for_a_usb_row(tmp_path, monkeypatch):
    svc = _svc(tmp_path, SERIALLESS, monkeypatch)
    lines = svc.doctor().details
    # the stick lines, as a rendered doctor printed them (the rule and libusb lines depend on this host)
    for want in ("  port 1-1.3: the device node is readable and writable", "  r2: stick present on port 1-1.3",
                 "  r2: hotplug not known (no note from this start)"):
        assert want in lines, (want, lines)
    spi_only = tmp_path / "spi"
    radios_fixture.write(spi_only)
    assert [f.text for f in radio_start.doctor_usb(ControllerService(system=FakeSystem().system,
                                                                     paths=Paths(runtime_root=spi_only)))] == \
        ["USB: no USB radio in the hardware list"]


@pytest.mark.parametrize("failed,rc", [("", 0), ("1", 7)])
def test_the_standalone_blocks_last_line_exits_0_on_a_granted_group(failed, rc):
    # NOTE-2: the last line of the standalone block decides the copybox run's rc: 0 when the group grant
    # succeeded, 7 when it failed (NOTE-1's `[ -n … ] && exit 7` ended a successful run with rc 1).
    import subprocess

    from lhpc.core import radio_models, usb_flow
    last = usb_flow.usb_setup_text("op", radio_models.load(), standalone=True).rstrip("\n").splitlines()[-1]
    assert last == usb_flow.GROUPS_EXIT_LINE
    out = subprocess.run(["bash", "-c", f"_GROUPS_FAILED={failed}\n{last}"], capture_output=True, timeout=10)
    assert out.returncode == rc


def test_the_doctors_module_and_driver_lines_read_the_services_sysfs_root(tmp_path, monkeypatch):
    """spi_ch341 and the stick's kernel driver are read from the service's System, as the scan is: the Meshstick tree
    (module loaded, 1-1.3 held by spi-ch341) and the same tree without both give their own lines, whatever this host
    has loaded or bound."""
    from lhpc.core.usb_flow import DOCTOR_TEXTS
    monkeypatch.setattr(usb_access, "node_access", lambda device, effective_groups, euid, **kw: Probe.PRESENT)
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"), SERIALLESS))
    bare = tmp_path / "bare"
    shutil.copytree(STICKS, bare, symlinks=True)
    shutil.rmtree(bare / "module" / "spi_ch341")                      # module/ stays: "not loaded", not unknown
    (bare / "bus" / "usb" / "devices" / "1-1.3:1.0" / "driver").unlink()   # the interface stays: "no driver"

    def lines(root):
        return ControllerService(system=_sysfs(root),
                                 paths=Paths(runtime_root=tmp_path)).doctor().details
    loaded, unloaded = lines(STICKS), lines(bare)
    for got in (loaded, unloaded):
        assert "  r2: stick present on port 1-1.3" in got, got            # the same stick, read from each tree
    assert "  " + DOCTOR_TEXTS["module_present"] in loaded and "  " + DOCTOR_TEXTS["module_absent"] in unloaded
    assert "  " + DOCTOR_TEXTS["binding_present"].format(port="1-1.3") in loaded, loaded
    assert "  " + DOCTOR_TEXTS["binding_absent"].format(port="1-1.3") in unloaded, unloaded


def _sysfs(root):
    """A fake whose USB probes read the sysfs tree `root` (set on the instance)."""
    fake = FakeSystem()
    fake.sys_root = str(root)
    return fake.system
