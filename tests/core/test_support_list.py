"""The platform support list in the controller: a start of a stack backend this machine cannot run carries a
`[warning]` naming it (and so does its install), and the doctor lists the rows that apply. Never a refusal."""
import pytest

import radios_fixture
from lhpc.core import commands, instances
from lhpc.core import config as _cfg
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService


def _svc(tmp_path, arch):
    radios_fixture.write(tmp_path)
    radios_fixture.reticulum_backend(tmp_path, ["r2"])          # r2 runs the direct-SPI node, r1 the default daemon
    files = {"/proc/sys/kernel/arch": arch} if arch else {}
    svc = ControllerService(system=FakeSystem(files=files).system, paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham")
    svc._invalidate_config()
    return svc


@pytest.mark.parametrize("arch, sid, rid, expected", [
    ("x86_64\n", "meshtastic", "", ["meshtastic: unsupported on x86_64 (needs SPI)"]),
    ("x86_64\n", "reticulum", "r2", ["reticulum: unsupported on x86_64 (needs SPI)"]),
    ("x86_64\n", "reticulum", "r1", []),                       # the daemon backend runs on a PC
    ("x86_64\n", "kiss", "r1", []),
    ("aarch64\n", "meshtastic", "", []),
    ("aarch64\n", "reticulum", "r2", []),
    (None, "meshtastic", "", []),                              # no CPU to read: as before
])
def test_support_warnings_follow_the_instance_backend(tmp_path, arch, sid, rid, expected):
    svc = _svc(tmp_path, arch)
    assert instances.support_warnings(svc, sid, commands.Instance(rid) if rid else None) == expected


@pytest.mark.parametrize("arch, lines", [
    ("x86_64\n", ["  meshtastic spi backend: unsupported on x86_64 (needs SPI)",
                  "  reticulum spi backend: unsupported on x86_64 (needs SPI)"]),
    ("aarch64\n", []),
])
def test_the_doctor_lists_the_rows_that_apply(tmp_path, arch, lines):
    details = _svc(tmp_path, arch).doctor().details
    assert any(ln.partition(":")[0] == "runtime root" for ln in details)
    assert [ln for ln in details if " backend: unsupported on " in ln] == lines


def _echo_instance(svc_, sid, inst):
    """A support-list stub that names the instance it was asked about, so a start that lost the instance shows."""
    return [f"{sid}@{getattr(inst, 'rid', None)}: unsupported on x86_64 (x)"]


@pytest.mark.parametrize("band, rid", [("433", "r1"), ("868", "r2")])
def test_the_start_plan_carries_the_support_warning(tmp_path, monkeypatch, band, rid):
    svc = _svc(tmp_path, "x86_64\n")
    monkeypatch.setattr(instances, "support_warnings", _echo_instance)
    res = svc.run_action("start", "kiss", band=band, apply=False)
    assert res.ok is True, res.summary
    assert res.details[-1] == f"  [warning] kiss@{rid}: unsupported on x86_64 (x)"


@pytest.mark.parametrize("band, rid", [("433", "r1"), ("868", "r2")])
def test_the_start_result_carries_the_support_warning_also_when_it_fails(tmp_path, monkeypatch, band, rid):
    """A start that fails (here: no daemon installed) still names what this machine cannot run: it may be why."""
    svc = _svc(tmp_path, "x86_64\n")
    monkeypatch.setattr(instances, "support_warnings", _echo_instance)
    res = svc.run_action("start", "kiss", band=band, apply=True)
    assert res.ok is False
    assert "  [BLOCKED] daemon: not installed — run: lhpc install daemon" in res.details
    assert res.details[-1] == f"  [warning] kiss@{rid}: unsupported on x86_64 (x)"


@pytest.mark.parametrize("band, rid", [("433", "r1"), ("868", "r2")])
def test_the_start_result_carries_the_support_warning_when_it_succeeds(tmp_path, monkeypatch, band, rid):
    """A start that comes up names what this machine cannot run too (the warning is no failure hint only)."""
    from lhpc.core.lifecycle import Lifecycle, StartLaunch
    svc = _svc(tmp_path, "x86_64\n")
    monkeypatch.setattr(instances, "support_warnings", _echo_instance)
    monkeypatch.setattr(ControllerService, "hardware_configured", lambda self: True)
    monkeypatch.setattr(ControllerService, "_ensure_daemon", lambda self, *a, **k: ([], True, ""))
    for name in ("is_built", "_source_present"):
        monkeypatch.setattr(ControllerService, name, lambda self, c: True)
    monkeypatch.setattr(ControllerService, "install_blocker", lambda self, c: "")
    monkeypatch.setattr(ControllerService, "start_blocking_requirements", lambda self, comp: [])
    monkeypatch.setattr(Lifecycle, "start", lambda self, s, c, *a, **k: StartLaunch(True, ""))
    monkeypatch.setattr(ControllerService, "_ready_endpoints_present", lambda self, c, inst: (True, ["up"]))
    monkeypatch.setattr(ControllerService, "_run_post_start", lambda self, *a, **k: (None, ""))
    res = svc.run_action("start", "kiss", band=band, apply=True)
    assert res.ok is True, (res.summary, res.details)
    assert res.details[-1] == f"  [warning] kiss@{rid}: unsupported on x86_64 (x)"


@pytest.mark.parametrize("arch, stack, expected", [
    ("x86_64\n", "meshtastic", ["  [warning] meshtastic: unsupported on x86_64 (needs SPI)"]),
    ("x86_64\n", "reticulum", []),                 # its backend is chosen per instance, at start
    ("x86_64\n", "kiss", []),
    ("aarch64\n", "meshtastic", []),
])
def test_the_install_plan_carries_the_support_warning(tmp_path, arch, stack, expected):
    res = _svc(tmp_path, arch).install(stack, apply=False)
    assert res.ok is True, res.summary
    assert [ln for ln in res.details if " unsupported on " in ln] == expected
    assert not expected or res.details[-len(expected):] == expected       # after the plan's own lines


@pytest.mark.parametrize("arch, expected", [
    ("x86_64\n", ["  [warning] meshtastic: unsupported on x86_64 (needs SPI)"]),
    ("aarch64\n", []),
])
def test_the_applied_install_carries_the_support_warning(tmp_path, arch, expected):
    """Applied, too: the fake system clones nothing, so the install fails on its source on every machine, and only the
    PC's result names what it cannot run."""
    res = _svc(tmp_path, arch).install("meshtastic", apply=True)
    assert (res.ok, res.summary) == (False, "Install (adopt/verify sources): completed with 1 failure(s).")
    assert [ln for ln in res.details if " unsupported on " in ln] == expected
    assert not expected or res.details[-len(expected):] == expected       # after the install's own lines


def test_an_install_of_every_stack_names_each_one_a_pc_cannot_run(tmp_path):
    res = _svc(tmp_path, "x86_64\n").install(None, apply=False)
    assert res.ok is True, res.summary
    assert res.details[-1] == "  [warning] meshtastic: unsupported on x86_64 (needs SPI)"
    assert [ln for ln in res.details if " unsupported on " in ln] == [res.details[-1]]


# ---- the requirement lines: a PC gets the reason, never a Raspberry Pi command (F-VM2) ----
SPI_CMD = "printf 'dtparam=spi=on\\ndtoverlay=spi0-0cs\\n' | sudo tee -a /boot/firmware/config.txt"
WHY = "unsupported on x86_64 (needs SPI)"


def _req(svc, sid, pred):
    return next(r for c in svc.stack(sid).components for r in c.requires if pred(r))


def _spidev(r):
    return r.check_file == "/dev/spidev0.0"


def _x11(r):
    return r.install == "sudo apt install -y libx11-dev"


def test_a_requirement_reads_its_own_backend_else_the_unkeyed_stacks(tmp_path, monkeypatch):
    import dataclasses
    svc = _svc(tmp_path, "x86_64\n")
    assert instances.unsupported_req(svc, "meshtastic", _req(svc, "meshtastic", _spidev)) == WHY   # radio_access
    assert instances.unsupported_req(svc, "reticulum", _req(svc, "reticulum", _spidev)) == WHY     # backend = spi
    assert instances.unsupported_req(svc, "reticulum", _req(svc, "reticulum", _x11)) == ""         # shared
    real = ControllerService.stack
    monkeypatch.setattr(ControllerService, "stack", lambda self, sid: dataclasses.replace(real(self, sid), radio_access="spi")
                        if sid == "reticulum" else real(self, sid))
    assert instances.unsupported_req(svc, "reticulum", _req(svc, "reticulum", _x11)) == ""         # keyed: never
    assert instances.unsupported_req(_svc(tmp_path, "aarch64\n"), "meshtastic", _req(svc, "meshtastic", _spidev)) == ""


def _missing(svc, sid):
    return [d for d in svc.system_deps(sid) if not d["satisfied"]]


def test_a_pc_s_system_deps_name_the_spi_backend_instead_of_a_pi_command(tmp_path):
    svc = _svc(tmp_path, "x86_64\n")
    mt = _missing(svc, "meshtastic")
    assert mt and all(d["install"] == "" and d["unsupported"] == f"meshtastic: {WHY}" and d["what"].endswith(f" — {WHY}")
                      for d in mt)                                  # an unkeyed stack: every requirement (stated risk)
    sat = [(d["what"], d["install"], d["unsupported"]) for d in svc.system_deps("meshtastic") if d["satisfied"]]
    pi = [(d["what"], d["install"], d["unsupported"]) for d in _svc(tmp_path / "pi", "aarch64\n").system_deps("meshtastic")
          if d["satisfied"]]
    assert sat and sat == pi                         # only a miss is marked: a satisfied row is the Pi's, whole
    spi = next(d for d in mt if d["what"].startswith(_req(svc, "meshtastic", _spidev).note))
    assert spi["what"] == f"{_req(svc, 'meshtastic', _spidev).note} — {WHY}"
    rt = {d["what"].partition(" — ")[0]: d for d in _missing(svc, "reticulum")}
    assert rt[_req(svc, "reticulum", _spidev).note.partition(" — ")[0]]["unsupported"] == f"reticulum: {WHY}"
    x11 = next(d for d in _missing(svc, "reticulum") if d["install"] == "sudo apt install -y libx11-dev")
    assert (x11["unsupported"], x11["what"]) == ("", _req(svc, "reticulum", _x11).note)   # sideband's: as before
    assert sorted(d["install"] for d in _missing(svc, "reticulum") if d["install"]) == [
        "lhpc build reticulum", "sudo apt install -y libx11-dev"]


@pytest.mark.parametrize("arch", ["aarch64\n", None])
def test_a_pi_s_system_deps_keep_their_commands(tmp_path, arch):
    svc = _svc(tmp_path, arch)
    for sid in ("meshtastic", "reticulum"):
        assert [d["unsupported"] for d in svc.system_deps(sid)] == [""] * len(svc.system_deps(sid))
    spi = next(d for d in svc.system_deps("meshtastic") if d["install"] == SPI_CMD)
    assert spi == {"what": _req(svc, "meshtastic", _spidev).note, "install": SPI_CMD, "unsupported": "",
                   "satisfied": False, "runtime": False, "gui": False, "provisioned": False, "mandatory": True}


@pytest.mark.parametrize("arch, lines", [
    ("x86_64\n", [f"  [blocked] meshtastic: missing mandatory deps — meshtastic: {WHY}",
                  f"  [blocked] reticulum: missing mandatory deps — reticulum: {WHY}"]),
    ("aarch64\n", [f"  [blocked] meshtastic: missing mandatory deps — run: {SPI_CMD}; sudo apt install -y "
                   "libyaml-cpp-dev libuv1-dev libgpiod-dev libi2c-dev libusb-1.0-0-dev libulfius-dev libssl-dev "
                   "libbluetooth-dev pkg-config",
                   f"  [blocked] reticulum: missing mandatory deps — run: {SPI_CMD}; sudo apt install -y "
                   "python3-libgpiod python3-spidev; sudo apt install -y python3-spidev"]),
])
def test_the_auto_install_preflight_names_what_a_pc_cannot_run(tmp_path, arch, lines):
    details = _svc(tmp_path, arch).auto_install(apply=False).details
    blocked = [ln for ln in details if ln.startswith(("  [blocked] meshtastic:", "  [blocked] reticulum:"))]
    assert blocked == lines


@pytest.mark.needs_session
@pytest.mark.parametrize("arch, detail", [
    ("x86_64\n", f"missing mandatory system deps — meshtastic: {WHY}"),
    ("aarch64\n", f"missing mandatory system deps — run: {SPI_CMD}; sudo apt install -y libyaml-cpp-dev libuv1-dev "
                  "libgpiod-dev libi2c-dev libusb-1.0-0-dev libulfius-dev libssl-dev libbluetooth-dev pkg-config"),
])
def test_the_auto_install_run_blocks_a_pc_s_spi_stack_with_its_reason(tmp_path, monkeypatch, arch, detail):
    """Stubs as the dep gate's own run test (tests/install/test_install_dep_gate.py): the run reaches the real gate."""
    from lhpc.core.install import Installer, PlanAction
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(ControllerService, "_frozen_ref", lambda self, comp, source: (("f" * 40, "frozen: stub"), ""))
    monkeypatch.setattr(Installer, "adopt_source",
                        lambda self, comp, force=False, source="pinned", pinned_expected=None, locked=False:
                        PlanAction("adopt", "", f"adopt {comp.id}", status="done", detail="ok"))
    monkeypatch.setattr(ControllerService, "build",
                        lambda self, t, apply=False, auto_install_ctx=None, **k: ActionResult(True, "built"))
    monkeypatch.setattr(ControllerService, "test",
                        lambda self, t, tx=False, apply=False, auto_install_ctx=None, **k: ActionResult(True, "tested"))
    lines = []
    _svc(tmp_path, arch).auto_install(apply=True, tests=True, emit=lines.append)
    blocked = [ln for ln in lines if ln.startswith("==== meshtastic: BLOCKED")]
    assert blocked == [f"==== meshtastic: BLOCKED ({detail}) ===="]


def _doctor_dep_lines(details):
    return [ln for ln in details if ln.startswith("    [system] ")]


def test_a_pc_s_doctor_names_the_spi_backend_and_offers_no_pi_command(tmp_path):
    svc = _svc(tmp_path, "x86_64\n")
    details = svc.doctor().details
    note = _req(svc, "meshtastic", _spidev).note
    assert f"    [system] {note} — missing: /dev/spidev0.0 — {WHY}" in details
    rnote = _req(svc, "reticulum", _spidev).note
    assert f"    [system] {rnote} — missing: /dev/spidev0.0 — {WHY}" in details
    assert [ln for ln in details if "/boot/firmware/config.txt" in ln] == []       # no dep line, no next command
    assert [ln for ln in _doctor_dep_lines(details) if ln.endswith(WHY) and "| run yourself:" in ln] == []


def test_a_pi_s_doctor_keeps_the_config_txt_command(tmp_path):
    svc = _svc(tmp_path, "aarch64\n")
    details = svc.doctor().details
    note = _req(svc, "meshtastic", _spidev).note
    assert f"    [system] {note} — missing: /dev/spidev0.0 | run yourself: {SPI_CMD}" in details
    assert f"  {SPI_CMD}" in details                                               # the next commands
    assert [ln for ln in details if WHY in ln] == []


_CURL = "sudo apt install -y ca-certificates curl"


def _mt_items(svc):
    (svc._paths.runtime_root / svc.stack("meshtastic").main_component.source.path).mkdir(parents=True)   # installed
    sec = next(s for s in svc.dependency_overview()["sections"] if s["stack"] == "meshtastic")
    return {d["label"]: d for d in sec["deps"]}


@pytest.mark.parametrize("arch, detail, install", [
    ("x86_64\n", f"missing: /dev/spidev0.0 — {WHY}", ""),
    ("aarch64\n", "missing: /dev/spidev0.0", SPI_CMD),
])
def test_the_dependencies_page_names_what_a_pc_cannot_run(tmp_path, arch, detail, install):
    svc = _svc(tmp_path, arch)
    items = _mt_items(svc)
    spi, curl = _req(svc, "meshtastic", _spidev).note, _req(svc, "meshtastic", lambda r: r.install == _CURL).note
    assert items[spi] == {"label": spi, "satisfied": False, "mandatory": True, "detail": detail, "install": install,
                          "op": None, "target": None, "runtime": False, "note": "", "restart_pending": False, "gui": False}
    assert items[curl] == {"label": curl, "satisfied": True, "mandatory": True, "detail": "present", "install": _CURL,
                           "op": None, "target": None, "runtime": False, "note": "", "restart_pending": False,
                           "gui": False}                                # a satisfied one: as before, on every machine


def _start_lines(svc, sid, cid):
    from lhpc.core.lifecycle import req_remediation
    comp = next(c for c in svc.stack(sid).components if c.id == cid)
    return [req_remediation(r, False) for r in svc.start_blocking_requirements(comp)], comp


@pytest.mark.parametrize("covered", [False, True])                    # both return paths of the start gate
def test_a_pc_s_start_gate_names_the_spi_backend_and_no_command(tmp_path, monkeypatch, covered):
    if covered:
        monkeypatch.setattr(ControllerService, "binary_covers", lambda self, cid: True)
        monkeypatch.setattr(ControllerService, "binary_requirement_class", lambda self, cid, req: "blocker")
    svc = _svc(tmp_path, "x86_64\n")
    lines, _ = _start_lines(svc, "meshtastic", "meshtastic")
    assert f"missing {_req(svc, 'meshtastic', _spidev).note} — {WHY}" in lines
    assert lines and all(ln.endswith(f" — {WHY}") for ln in lines)                # no "(<command>)" on any line
    rlines, _ = _start_lines(svc, "reticulum", "rns")
    assert f"missing {_req(svc, 'reticulum', _spidev).note} — {WHY}" in rlines
    assert [ln for ln in rlines if "/boot/firmware/config.txt" in ln or "(sudo apt" in ln] == []


def test_a_pi_s_start_gate_keeps_every_requirement_as_it_is(tmp_path):
    from lhpc.core.lifecycle import req_remediation
    svc = _svc(tmp_path, "aarch64\n")
    lines, comp = _start_lines(svc, "meshtastic", "meshtastic")
    assert lines == [req_remediation(r, False) for r in svc._lifecycle().missing_requirements(comp)]
    assert f"missing {_req(svc, 'meshtastic', _spidev).note} ({SPI_CMD})" in lines
