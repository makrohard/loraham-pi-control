"""The platform support list in the controller: a start of a stack backend this machine cannot run carries a
`[warning]` naming it (and so does its install), and the doctor lists the rows that apply. Never a refusal."""
from dataclasses import replace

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
    radios_fixture.reticulum_backend(tmp_path, ["r2"], "daemon", sid="meshtastic")   # r1 unsaved on its SPI model: spi
    files = {"/proc/sys/kernel/arch": arch} if arch else {}
    svc = ControllerService(system=FakeSystem(files=files).system, paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham")
    svc._invalidate_config()
    return svc


@pytest.mark.parametrize("arch, sid, rid, expected", [
    ("x86_64\n", "meshtastic", "", []),                        # no instance: the default daemon backend (not proven yet)
    ("x86_64\n", "meshtastic", "r1", ["meshtastic: unsupported on x86_64 (needs SPI)"]),   # its SPI model reads spi
    ("x86_64\n", "meshtastic", "r2", []),                      # saved daemon: allowed on a PC, not proven yet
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


def _meshtastic_only(svc_, sid, inst):
    """A support-list stub with one row, so the install's carrying of a warning stays provable: with the real list no
    stack warns at install on a PC (each backend is chosen per instance; Meshtastic's default is the daemon)."""
    return [f"{sid}: unsupported on x86_64 (x)"] if sid == "meshtastic" else []


@pytest.mark.parametrize("arch", ["x86_64\n", "aarch64\n"])
@pytest.mark.parametrize("stack", ["meshtastic", "reticulum", "kiss"])
def test_no_install_warns_with_the_real_list(tmp_path, arch, stack):
    res = _svc(tmp_path, arch).install(stack, apply=False)
    assert res.ok is True, res.summary
    assert [ln for ln in res.details if " unsupported on " in ln] == []


@pytest.mark.parametrize("stack, expected", [
    ("meshtastic", ["  [warning] meshtastic: unsupported on x86_64 (x)"]),
    ("kiss", []),
])
def test_the_install_plan_carries_the_support_warning(tmp_path, monkeypatch, stack, expected):
    monkeypatch.setattr(instances, "support_warnings", _meshtastic_only)
    res = _svc(tmp_path, "x86_64\n").install(stack, apply=False)
    assert res.ok is True, res.summary
    assert [ln for ln in res.details if " unsupported on " in ln] == expected
    assert not expected or res.details[-len(expected):] == expected       # after the plan's own lines


def test_the_applied_install_carries_the_support_warning(tmp_path, monkeypatch):
    """Applied, too: the fake system clones nothing, so the install fails on its sources (Meshtastic + its bridge),
    and its result still ends with the warning."""
    monkeypatch.setattr(instances, "support_warnings", _meshtastic_only)
    res = _svc(tmp_path, "x86_64\n").install("meshtastic", apply=True)
    assert res.ok is False and res.summary == "Install (adopt/verify sources): completed with 2 failure(s).", res.summary
    assert res.details[-1] == "  [warning] meshtastic: unsupported on x86_64 (x)"
    assert [ln for ln in res.details if " unsupported on " in ln] == [res.details[-1]]


def test_an_install_of_every_stack_names_each_one_the_list_names(tmp_path, monkeypatch):
    monkeypatch.setattr(instances, "support_warnings", _meshtastic_only)
    res = _svc(tmp_path, "x86_64\n").install(None, apply=False)
    assert res.ok is True, res.summary
    assert res.details[-1] == "  [warning] meshtastic: unsupported on x86_64 (x)"
    assert [ln for ln in res.details if " unsupported on " in ln] == [res.details[-1]]


_SPI_REMEDY = "printf 'dtparam=spi=on\\ndtoverlay=spi0-0cs\\n' | sudo tee -a /boot/firmware/config.txt"
_PC = "unsupported on x86_64 (needs SPI)"
def _switch(sid):
    return f"; use the daemon backend: lhpc config {sid}@<rid> backend daemon"


@pytest.mark.parametrize("arch", ["x86_64\n", "aarch64\n"])
def test_a_device_a_pc_cannot_have_warns_with_the_support_reason_not_the_pi_remedy(tmp_path, monkeypatch, arch):
    """The install dep gate (the one classifier of the CLI, web and auto-install gates) on a stack this machine cannot
    run: its missing device needs no Pi-only command but the support list's reason, and it only warns (the list is
    never a refusal); a stack with a daemon backend names the switch. A Pi keeps the device's block and remedy."""
    pc = arch.startswith("x86")
    svc = _svc(tmp_path, arch)
    gate = svc.install_dep_gate("meshtastic")
    dev = {k: [(d["what"].partition("SPI device")[0].removesuffix(" — "), d["install"]) for d in gate[k]
               if "SPI device" in d["what"]] for k in ("block", "warn")}      # (the text before the device, command)
    assert dev == ({"block": [], "warn": [(_PC + _switch("meshtastic"), "")]} if pc else {"block": [("", _SPI_REMEDY)], "warn": []}), dev
    plan = "\n".join(svc.auto_install(source="pinned", tests=False, apply=False).details)
    assert ("/boot/firmware" in plan) is (not pc)                  # the auto-install plan prints no Pi command on a PC
    # the backend a requirement names counts too: r2 runs Reticulum's spi backend, which has a daemon backend
    ret = {k: [d["what"].partition(" — ")[0] for d in svc.install_dep_gate("reticulum")[k] if _PC in d["what"]]
           for k in ("block", "warn")}
    assert ret == ({"block": [], "warn": [_PC + _switch("reticulum")]} if pc else {"block": [], "warn": []}), ret
    if pc:                                                          # the named switch is the remedy
        from lhpc.adapters.cli import main as cli
        monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
        assert cli.main(["config", "reticulum@r2", "backend", "daemon"]) == 0
        svc._invalidate_config()
        assert [d for d in svc.install_dep_gate("reticulum")["warn"] if _PC in d["what"]] == []


def test_a_stack_without_a_daemon_backend_names_no_switch(tmp_path, monkeypatch):
    """The switch is named only when the stack has a daemon backend: Meshtastic with an spi-only backend param (as it
    was before its daemon backend) warns with the reason alone."""
    svc = _svc(tmp_path, "x86_64\n")
    st = svc.stack("meshtastic")
    spi_only = replace(st, components=tuple(
        replace(c, run_params=tuple(replace(p, choices=("spi",)) if p.name == instances.BACKEND else p
                                    for p in c.run_params)) for c in st.components))
    stack = svc.stack
    monkeypatch.setattr(svc, "stack", lambda stack_id: spi_only if stack_id == "meshtastic" else stack(stack_id))
    warn = [d["what"].partition(" — ")[0] for d in svc.install_dep_gate("meshtastic")["warn"] if _PC in d["what"]]
    assert warn == [_PC], warn


def test_the_pc_device_warning_reads_once_in_the_cli_and_on_the_confirm_page(tmp_path, capsys):
    """The command-less entry through its consumers: the CLI's install gate prints it as one warning line naming the
    stack once; the install confirm page shows the reason in the warning note without an empty command box."""
    from htmlq import parse

    from lhpc.adapters.cli import main as cli
    from lhpc.adapters.web.app import create_app
    svc = _svc(tmp_path, "x86_64\n")
    cli._print_install_dep_gate(svc, "meshtastic", check=True)
    out = capsys.readouterr().out
    assert [ln.partition(" — ")[0] for ln in out.splitlines() if _PC in ln] == \
        [f"WARN  optional dependency not installed for 'meshtastic': {_PC}{_switch('meshtastic')}"], out
    app = create_app(service_factory=lambda: svc)
    app.config["SESSION_COOKIE_SECURE"] = False
    c = app.test_client()
    csrf = parse(c.get("/stacks").get_data(as_text=True)).field_default("_csrf")
    doc = parse(c.post("/action", data={"_csrf": csrf, "op": "install", "target": "meshtastic"}).get_data(as_text=True))
    assert f"{_PC}{_switch('meshtastic')} — SPI device" in doc.within(doc.find("div", class_="depnote-warn")[0]).text
    assert [b for b in doc.find("div", class_="depnote-bad") if _PC in b.text] == []
    assert [p for p in doc.find("pre", class_="next") if not p.text.strip()] == []     # no empty command box
