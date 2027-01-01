"""Grouped dependency diagnosis (system / build / runtime) + the RadioLib build_requires
edge: reported truthfully with operator commands, enforced in update inclusion and
uninstall refcounting. LHPC never installs system packages itself."""


import gzip
import re

from lhpc.core import lifecycle as lcmod
from lhpc.core import source_registry
from lhpc.core.manifest import ManifestError, parse_manifest
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService
from seams import readable_heads, write_own_rev

import pytest

import repo_paths

ADOPTED_AT = 1_700_000_000.0    # a record's adoption time: data no product path compares with now


def _stamp_inputs(path, text):
    """Write the recorded inputs where a real build puts them — beside the built artifact, whose
    directory a real build has already created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _svc(tmp_path, cmdlines=None):
    return ControllerService(system=FakeSystem(cmdlines_data=cmdlines or {},
                                               commands=readable_heads(tmp_path)).system,
                             paths=Paths(runtime_root=tmp_path))


def _seed_sources(svc, tmp_path, stack_id):
    """Create the source directories for a stack, so a build test exercises the GUI gate
    rather than the missing-source one. `build()` refuses a component whose source is absent
    (it would otherwise hand Popen a nonexistent cwd and fail with a bare rc 127), so a test
    about GUI skipping has to start from an INSTALLED stack — which is the only state in
    which building it was ever meaningful."""
    for c in svc.stack(stack_id).components:
        if c.source:
            (tmp_path / c.source.path).mkdir(parents=True, exist_ok=True)


def _own(tmp_path, rel, comps):
    assert source_registry.write_record(
        Paths(runtime_root=tmp_path),
        source_registry.RegistryRecord(f"src/{rel}", "", "pinned", "", ADOPTED_AT, "",
                                       tuple(comps)))


def test_daemon_reports_radiolib_build_dep(tmp_path):
    svc = _svc(tmp_path)
    g = svc.deps_report("daemon")
    build = [d for d in g["build"] if "radiolib" in d.label]
    assert build and not build[0].satisfied            # not installed in the empty runtime
    assert "install" in build[0].install_cmd           # operator command offered
    (tmp_path / "src" / "RadioLib").mkdir(parents=True)
    g2 = _svc(tmp_path).deps_report("daemon")
    assert all(d.satisfied for d in g2["build"])       # present once the checkout exists


def test_the_pine64_source_is_no_build_dependency_of_the_daemon(tmp_path):
    # USB support on a source build is optional (default: adopted by `lhpc install daemon`): the
    # daemon builds without the pine64 clone, so it is never a build dependency to satisfy.
    g = _svc(tmp_path).deps_report("daemon")
    assert not [d for d in g["build"] if "libch341" in d.label]


def test_system_deps_carry_operator_commands(tmp_path):
    g = _svc(tmp_path).deps_report("voice")
    assert g["system"] and all(not d.satisfied for d in g["system"])
    assert all(re.fullmatch(r"sudo apt install -y [a-z0-9][a-z0-9.+-]*( [a-z0-9][a-z0-9.+-]*)*",
                            d.install_cmd) for d in g["system"]), [d.install_cmd for d in g["system"]]
    assert all("not executed by LHPC" in d.note for d in g["system"])


def test_runtime_ordering_listed(tmp_path):
    g = _svc(tmp_path).deps_report("chat")
    assert any("loraham-daemon" in d.label for d in g["runtime"])


def test_doctor_itemizes_unmet_dependencies(tmp_path):
    res = _svc(tmp_path).doctor()
    assert res.ok
    blob = "\n".join(res.details)
    assert "[build] radiolib source checkout" in blob
    assert "not executed by LHPC" in blob


def test_doctor_ends_with_a_copyable_install_block(tmp_path):
    # A genuinely-missing dep (spi/gpio not granted) surfaces its grant command in a consolidated,
    # copyable "Install the missing dependencies:" block at the VERY END — after the per-dep lines.
    fake = FakeSystem(effective_group_names=frozenset(), configured_group_names=frozenset())
    details = ControllerService(system=fake.system,
                                paths=Paths(runtime_root=tmp_path)).doctor().details
    assert "Install the missing dependencies:" in details
    hi = details.index("Install the missing dependencies:")
    # placed after the components/conflicts tally (i.e. at the very end)
    assert hi > next(i for i, ln in enumerate(details) if "observed resource conflicts" in ln)
    block = details[hi + 1:]
    assert any("sudo usermod -aG spi,gpio $USER" in ln for ln in block)   # the grant command, copyable
    assert not any(ln.strip().startswith(("lhpc install", "lhpc build")) for ln in block)    # rule-10: absence over a namespace; no value is compared by its prefix; no actions


def test_doctor_prints_a_short_script_once_and_the_time_set_up_not_at_all(tmp_path):
    # The time set-up is a script of hundreds of lines, the clock rule's one of about twenty.
    from lhpc.core import deps
    res = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).doctor()
    text = "\n".join(res.details)
    items, block = text.split("Install the missing dependencies:")
    assert "clock discipline (chrony + gpsd): not installed" in items
    assert "LHPC_TIME_SOURCE" not in text                  # the script's own end mark
    assert deps.CLOCK_RULE_PATH not in items and deps.CLOCK_RULE_PATH in block
    # the web's copy boxes keep both in full
    clock_rule, time_set_up = (next(f["fixes"][0]["target"] for f in res.data["findings"] if what in f["text"])
                               for what in ("time sync and clock authorization", "clock discipline (chrony + gpsd)"))
    assert time_set_up == deps.time_source_install_cmd() and deps.CLOCK_RULE_PATH in clock_rule
    assert {clock_rule, time_set_up} <= set(res.data["install_cmds"])


def test_every_controller_dep_has_a_copyable_install_command(tmp_path):
    # Coverage invariant: no controller dependency is ever shown "missing" as a dead end — it must carry
    # EITHER a copyable install command OR an explanatory note (for genuinely un-installable-by-command
    # deps like systemd, where `apt install systemd` would be nonsense advice).
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    for grp in svc.controller_system_deps():
        for d in grp["deps"]:
            assert d["install"] or d.get("note"), f"{d['what']} has neither install command nor note"
    # venv deps target the running interpreter, not a bare `pip`, and the range they install is
    # the one pyproject declares — never a literal a bump would leave behind
    import sys
    import tomllib
    flat = [d for grp in svc.controller_system_deps() for d in grp["deps"]]
    flask = next(d for d in flat if d["what"] == "flask")
    declared = next(dep for dep in tomllib.loads((repo_paths.REPO / "pyproject.toml").read_text())
                    ["project"]["dependencies"] if dep.startswith("flask"))
    assert flask["install"] == f"{sys.executable} -m pip install '{declared}'"


_USER_BUS = "/usr/lib/systemd/user/dbus.socket"     # shipped by dbus-user-session (measured: Debian 13, 26.04, Pi)


@pytest.mark.no_default_user_bus
def test_the_user_bus_package_is_a_required_apt_dependency(tmp_path):
    # The console's units need the user D-Bus (%t/bus); without dbus-user-session they die 226/NAMESPACE.
    def entry(paths):
        svc = ControllerService(system=FakeSystem(paths=paths).system, paths=Paths(runtime_root=tmp_path))
        apt = next(g for g in svc.controller_system_deps() if g["title"] == "System packages (apt)")
        return next(d for d in apt["deps"] if d["what"] == "dbus-user-session")
    absent, present = entry(set()), entry({_USER_BUS})
    assert absent["required"] is True
    assert absent["install"] == "sudo apt install -y dbus-user-session"
    assert absent["satisfied"] is False
    assert present["satisfied"] is True


@pytest.mark.no_default_user_bus
def test_doctor_names_the_missing_user_bus_package_with_its_apt_line(tmp_path):
    def doctor(paths):
        return ControllerService(system=FakeSystem(paths=paths).system,
                                 paths=Paths(runtime_root=tmp_path)).doctor()
    missing, present = doctor(set()), doctor({_USER_BUS})
    assert "  dbus-user-session: MISSING — sudo apt install -y dbus-user-session" in missing.details
    assert not missing.ok
    assert "  dbus-user-session: present" in present.details
    assert present.ok


def test_a_password_backup_needs_gpg_agent_beside_gpg(tmp_path, monkeypatch):
    # gpg-agent is only a Recommends of Debian's gpg; without it gpg refuses the password (exit 2).
    monkeypatch.setattr("shutil.which", lambda cmd, *a, **k: None)     # only the fallback paths count
    def entry(paths):
        svc = ControllerService(system=FakeSystem(paths=paths).system, paths=Paths(runtime_root=tmp_path))
        return next(d for grp in svc.controller_system_deps() for d in grp["deps"] if d["what"] == "gpg")
    assert entry({"/usr/bin/gpg"})["satisfied"] is False
    both = entry({"/usr/bin/gpg", "/usr/bin/gpg-agent"})
    assert both["satisfied"] is True
    assert both["install"] == "sudo apt install -y gpg gpg-agent"


def test_build_requires_manifest_validation():
    base = {
        "stack": [{
            "id": "s", "name": "s", "main": "a",
            "component": [
                {"id": "a", "name": "a", "kind": "service", "run": "true",
                 "readiness": "process", "build_requires": ["b"],
                 "source": {"path": "src/a"}},
                {"id": "b", "name": "b", "kind": "library",
                 "source": {"path": "src/b"}},
            ],
        }],
    }
    assert parse_manifest(base)
    bad = {**base}
    bad["stack"][0]["component"][0]["build_requires"] = ["nope"]
    with pytest.raises(ManifestError, match="build_requires unknown"):
        parse_manifest(bad)
    bad["stack"][0]["component"][0]["build_requires"] = ["a"]
    with pytest.raises(ManifestError, match="build_requires itself"):
        parse_manifest(bad)


def test_uninstall_radiolib_refused_while_daemon_installed(tmp_path):
    # daemon source present -> the build edge holds -> radiolib is a SHARED reference.
    (tmp_path / "src" / "loraham-daemon").mkdir(parents=True)
    (tmp_path / "src" / "RadioLib").mkdir(parents=True)
    _own(tmp_path, "RadioLib", ("radiolib",))
    svc = _svc(tmp_path)
    res = svc.uninstall("radiolib", apply=True)
    assert res.ok                                        # plan succeeds…
    assert (tmp_path / "src" / "RadioLib").exists()      # …but the checkout is KEPT (shared)
    assert any("kept" in d and "loraham-daemon" in d for d in res.details)


def test_uninstall_whole_daemon_stack_removes_radiolib(tmp_path):
    from lhpc.core.probes.backends import CommandResult
    (tmp_path / "src" / "loraham-daemon").mkdir(parents=True)
    (tmp_path / "src" / "RadioLib").mkdir(parents=True)
    _own(tmp_path, "loraham-daemon", ("loraham-daemon",))
    _own(tmp_path, "RadioLib", ("radiolib", "loraham-daemon"))
    import os as _os
    remotes = {_os.path.realpath(str(tmp_path / "src" / rel)): remote
               for rel, remote in (
                   ("loraham-daemon", "https://github.com/makrohard/LoRaHAM_Daemon.git"),
                   ("RadioLib", "https://github.com/jgromes/RadioLib"))}
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    real_run = svc._system.runner.run
    def run(argv, timeout, *a, **k):
        argv = list(argv)
        if (len(argv) >= 4 and argv[:2] == ["git", "-C"]
                and argv[3:] == ["config", "--get", "remote.origin.url"]
                and _os.path.realpath(argv[2]) in remotes):
            return CommandResult(0, remotes[_os.path.realpath(argv[2])] + "\n", "")
        return real_run(argv, timeout, *a, **k)
    svc._system.runner.run = run
    res = svc.uninstall("daemon", apply=True)
    assert res.ok, res.details
    assert not (tmp_path / "src" / "RadioLib").exists()
    assert not (tmp_path / "src" / "loraham-daemon").exists()


def test_stack_update_includes_radiolib_despite_optional(tmp_path):
    svc = _svc(tmp_path)
    plan = svc.update("daemon", apply=False)
    blob = "\n".join(plan.details)
    assert "radiolib" in blob                            # build_requires target included


def _planned(svc, target):
    plan = svc.update(target, apply=False)
    assert plan.ok, plan.details
    return {line.split(":")[0].strip() for line in plan.details}


def test_stack_update_includes_an_installed_optional_component(tmp_path):
    """The line status, build and source-check draw: an optional component that is installed
    is part of its stack, so a stack update refreshes it too; one never installed is not."""
    svc = _svc(tmp_path)
    assert "meshcore-cli" not in _planned(svc, "meshcore")             # never installed
    for source in (svc.stack("meshcore").component("meshcore-cli").source, svc.stack("meshcore").main_component.source):
        src = svc._paths.resolve_source(source.path)
        src.mkdir(parents=True)
        svc._system.runner.commands[("git", "-C", str(src), "rev-parse", "HEAD")] = CommandResult(0, source.pin_commit + "\n", "")
    # at its pin: the update gate (STABLE-LANE) has nothing to place; a moved head needs readable history
    assert "meshcore-cli" in _planned(svc, "meshcore")                 # installed
    assert "meshcore-cli" in _planned(svc, "")                         # "all" draws the same line in an installed stack


def test_a_named_optional_component_is_updated_installed_or_not(tmp_path):
    svc = _svc(tmp_path)
    assert _planned(svc, "meshcore-cli") == {"meshcore-cli"}


def test_radiolib_built_state_is_honest(tmp_path):
    # RadioLib compiles via build_steps and declares its .a as `bin`, so is_built must reflect whether
    # build/libRadioLib.a actually exists (it used to be a permanent false-positive True, hiding the
    # need to build it and letting the daemon build fail with "RADIOLIB_DIR not usable").
    svc = _svc(tmp_path)
    radiolib = svc.stack("daemon").component("radiolib")
    (tmp_path / "src" / "RadioLib").mkdir(parents=True)          # checkout present, not built
    assert not svc.is_built(radiolib)
    assert "radiolib" in svc.unbuilt_components("daemon")        # honest "radiolib not built" banner
    art = tmp_path / "src" / "RadioLib" / "build" / "libRadioLib.a"
    art.parent.mkdir(parents=True)
    art.write_bytes(b"")
    assert svc.is_built(radiolib)                               # artifact present -> built
    assert "radiolib" not in svc.unbuilt_components("daemon")


def test_venv_component_built_state_uses_venv_bin_not_exec_name(tmp_path):
    # A stack that compiles an in-tree venv via build_steps; its exec_name is "python"
    # (a process-match NAME), so is_built must NOT key on a bogus <src>/python. It now gates on the
    # `build_marker` (written ONLY after the LAST build step succeeds), NOT the venv interpreter —
    # because the interpreter exists after step 1 (python -m venv), long before the pip installs
    # finish, so a build killed mid-pip would otherwise read "built" and die at start.
    svc = _svc(tmp_path)
    mc = svc.stack("meshcore").component("meshcore-node")
    src = tmp_path / "src" / "openhop-core"
    src.mkdir(parents=True)                                      # checkout present, venv not built
    assert not svc.is_built(mc)                                  # honest: no venv yet
    assert "meshcore-node" in svc.unbuilt_components("meshcore")
    (src / "python").write_bytes(b"")                           # a bogus <src>/python must NOT count
    assert not svc.is_built(mc)                                  # exec_name is ignored
    venv_py = src / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b"")
    assert not svc.is_built(mc)                                  # interpreter alone is NOT enough (marker gates)
    assert "meshcore-node" in svc.unbuilt_components("meshcore")
    # The completion marker is a RECEIPT since build_requires (the node consumes the pinned
    # repeater checkout too): the static text plus the consumed-source lines is_built recomputes.
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    (src / mc.build_marker).write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(mc))
    # ... and, since 0.7.0, the build-input sidecar beside the venv interpreter: the node's build
    # bakes lhpc's own meshcore_host package into the venv, so its content digest is part of "built".
    assert not svc.is_built(mc)
    svc.build_inputs_path(mc).write_text(svc.build_inputs_text(mc))
    assert svc.is_built(mc)
    assert "meshcore-node" not in svc.unbuilt_components("meshcore")


def test_unbuilt_build_deps_flags_radiolib_before_daemon(tmp_path):
    svc = _svc(tmp_path)
    (tmp_path / "src" / "RadioLib").mkdir(parents=True)          # provider checkout present, not built
    (tmp_path / "src" / "loraham-daemon").mkdir(parents=True)
    assert svc.unbuilt_build_deps("daemon") == ["radiolib"]
    art = tmp_path / "src" / "RadioLib" / "build" / "libRadioLib.a"
    art.parent.mkdir(parents=True)
    art.write_bytes(b"")
    assert svc.unbuilt_build_deps("daemon") == []               # built -> no longer a blocker


def test_meshtastic_and_spi_copyboxes_are_executable(tmp_path):
    # meshtasticd is BUILT from the managed source now (server-only, upstream env `native`), so no
    # dependency surface may add a third-party apt repo or install the OBS package — its Depends are
    # what dragged a desktop stack onto a headless image. What IS declared: the build/runtime
    # libraries, as one runnable apt command. The SPI box must be a command, not prose.
    svc = _svc(tmp_path)
    deps = svc.system_deps("meshtastic")
    for d in deps:
        assert "opensuse" not in (d["install"] or "")
        assert "install -y meshtasticd" not in (d["install"] or "")
    libs = next(d for d in deps if "libyaml-cpp-dev" in (d["install"] or ""))
    assert libs["install"] == ("sudo apt install -y libyaml-cpp-dev libuv1-dev libgpiod-dev "
                               "libi2c-dev libusb-1.0-0-dev libulfius-dev libssl-dev "
                               "libbluetooth-dev pkg-config")
    for forbidden in ("libsdl", "libx11", "xkbcommon", "libinput", "libpulse"):
        assert forbidden not in libs["install"]
    spi = next(d for d in deps if d["what"].startswith("SPI device"))
    assert spi["install"] == ("printf 'dtparam=spi=on\\ndtoverlay=spi0-0cs\\n' "
                              "| sudo tee -a /boot/firmware/config.txt")   # a command, not prose
    assert "/boot/firmware/config.txt" in spi["install"] and "Enable SPI" not in spi["install"]


def test_meshtastic_blocks_its_install_on_jsoncpp_on_a_box_with_its_other_build_libraries(tmp_path):
    # the firmware's JSON packet serializer includes json/json.h: a box with the yaml-cpp set is still told (on the
    # lanes whose firmware has it, `sources`; the pinned lane is test_install_dep_gate.py's lane table)
    svc = ControllerService(system=FakeSystem(paths={"/usr/include/yaml-cpp/yaml.h"}).system,
                            paths=Paths(runtime_root=tmp_path))
    gate = svc.install_dep_gate("meshtastic", source="dev")
    assert [d["install"] for d in gate["block"] if "jsoncpp" in d["install"]] == ["sudo apt install -y libjsoncpp-dev"], gate
    svc = ControllerService(system=FakeSystem(paths={"/usr/include/yaml-cpp/yaml.h",
                                                     "/usr/include/jsoncpp/json/json.h"}).system,
                            paths=Paths(runtime_root=tmp_path))
    assert [d for d in svc.install_dep_gate("meshtastic", source="dev")["block"] if "jsoncpp" in d["install"]] == []


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("lane, missing", [
    ("pinned", ["sudo apt install -y ca-certificates curl", "sudo apt install -y libjsoncpp-dev"]),
    ("dev", ["sudo apt install -y ca-certificates curl", "sudo apt install -y libjsoncpp-dev"]),
])
def test_meshtastic_deps_report_asks_jsoncpp_only_on_its_lanes(tmp_path, monkeypatch, lane, missing):
    # The dependency report (deps_report, the stack page's System dependencies section and `lhpc doctor`) judges each
    # row on the recorded lane: every source lane builds against the system jsoncpp. Only curl and jsoncpp are absent
    # (the yaml-cpp set, every other command and the managed CLI are present); no radio in the hardware list, so no
    # backend=spi row.
    import shutil
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "curl" else "/usr/bin/" + n)
    cli = str(tmp_path / "build/tools/meshtastic-cli/.venv/bin/meshtastic")
    svc = ControllerService(system=FakeSystem(paths={"/usr/include/yaml-cpp/yaml.h", cli}).system,
                            paths=Paths(runtime_root=tmp_path))
    comps = [c for c in svc.stack("meshtastic").components if c.source]
    assert comps
    for c in comps:
        assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
            c.source.path, "", lane, "", ADOPTED_AT, "", (c.id,)))
        assert source_registry.recorded_selector(svc._paths, c.source.path) == lane
    svc.invalidate_snapshot()
    assert [d.install_cmd for d in svc.deps_report("meshtastic")["system"] if not d.satisfied] == missing


def test_no_dependency_surface_ever_advises_apt_install_systemd(tmp_path):
    # systemd is not installable by package: `apt install systemd` is nonsense on a non-systemd host.
    # No dependency surface may emit it, and the systemd controller-dep must name the real fallback.
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    sysd = next(d for grp in svc.controller_system_deps() for d in grp["deps"]
                if "systemd" in d["what"].lower())
    assert sysd["install"] == ""                               # never a copybox
    assert "lhpc web" in sysd["note"] and "self-update --repair-integration" in sysd["note"]
    # Every copybox INSTALL command across all dep surfaces — none may install systemd (a NOTE may
    # still mention "apt install systemd is not the fix"; that is guidance, not a command).
    installs = [d["install"] for grp in svc.controller_system_deps() for d in grp["deps"]]
    installs += [d.get("install", "") for sec in svc.dependency_overview()["sections"] for d in sec["deps"]]
    for s in svc.stacks():
        installs += [d["install"] for d in svc.system_deps(s.id)]
        installs += [d["install"] for lst in svc.install_dep_gate(s.id).values() for d in lst]
    # Match the rule's own stated intent — "none may INSTALL systemd", not "none may say the
    # word". A multi-line copybox legitimately explains itself, and the time-source one has to
    # mention systemd twice (the boot floor is a systemd mechanism, and gpsd cannot be started
    # where no systemd is running). Flag an apt/aptitude install that names a systemd package,
    # which is the thing that is actually nonsense on a non-systemd host.
    apt_install = re.compile(r"\b(?:apt|apt-get|aptitude)\b[^\n]*\binstall\b[^\n]*")
    pkg_systemd = re.compile(r"(?<![\w-])systemd(?![\w-])")
    offenders = []
    for c in installs:
        for line in (c or "").splitlines():
            if line.lstrip().startswith("#"):
                continue                       # an explanation is not a command
            for cmd in apt_install.findall(line):
                if pkg_systemd.search(cmd):
                    offenders.append(line.strip())
    assert not offenders, offenders


# --- `lhpc deps --script`: the bootstrap generator ----------------------------------------------

def test_render_bootstrap_merges_and_dedups_apt(tmp_path):
    from lhpc.core import deps
    script = deps.render_bootstrap_script([
        "sudo apt install -y cmake",
        "sudo apt install socat",                 # no -y -> still merged, non-interactively
        "sudo apt-get install -y cmake",          # dup pkg -> deduped
        "sudo apt install -y --no-install-recommends libssl-dev",   # flag dropped
    ], revision="deadbeef")
    # exactly one merged, non-interactive apt install line; packages sorted + unique; no flags leaked
    # into the PACKAGE LIST. The generator itself installs with --no-install-recommends (Recommends
    # are what dragged a desktop stack onto a headless image), so the flag appears on the install
    # line by design — but never as a token declared by a require.
    assert script.count("apt-get install -y --no-install-recommends") == 1
    body = script.split("apt-get install -y --no-install-recommends", 1)[1]
    assert "cmake" in body and body.count("cmake") == 1
    assert "socat" in body and "libssl-dev" in body
    pkg_block = body.split("\n\n", 1)[0]
    assert "--no-install-recommends" not in pkg_block
    assert "deadbeef" in script                   # revision in header
    import subprocess
    p = subprocess.run(["bash", "-n", "-c", script], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr


def test_render_bootstrap_preserves_multiline_blocks_verbatim(tmp_path):
    from lhpc.core import deps
    obs = ("echo deb ... | sudo tee /etc/apt/sources.list.d/x.list\n"
           "sudo apt update\nsudo apt install -y meshtasticd")
    script = deps.render_bootstrap_script(["sudo apt install -y git", obs, obs], revision="r")
    # a multi-line block is emitted verbatim (never merged out of order) and deduplicated
    assert script.count("sources.list.d/x.list") == 1
    assert "\napt install -y meshtasticd" in script          # kept AFTER the repo add, not merged up
    assert "| tee /etc/apt/sources.list.d/x.list" in script   # sudo dropped at command position too


def test_deps_script_service_has_every_category_and_no_venv_pip(tmp_path):
    svc = _svc(tmp_path)
    script = svc.deps_script()
    # every declared category is present
    assert "apt-get install -y" in script                    # merged apt packages
    # NO third-party apt repository: meshtasticd is built from the managed source now, so nothing
    # adds a repo or installs the OBS package (whose Depends dragged in a desktop stack).
    assert "sources.list.d" not in script and "opensuse" not in script
    assert "dtparam=spi=on" in script                        # SPI / config.txt
    assert "usermod -aG" in script                           # group grants
    assert "svc_disable meshtasticd.service" in script       # system-meshtasticd disable (the bounded call)
    # NOT a venv-level pip install, and no leaked absolute dev path
    assert "-m pip install" not in script
    assert "/home/" not in script
    import subprocess
    assert subprocess.run(["bash", "-n", "-c", script], capture_output=True).returncode == 0


def test_bootstrap_script_runs_no_sudo(tmp_path):
    """The script is root: `sudo` may survive only in comments and inside quoted (echoed) text."""
    import re
    lines = _svc(tmp_path).deps_script().splitlines()
    assert lines                                                      # something is checked
    for ln in lines:
        code = "" if ln.lstrip().startswith("#") else ln.split("#", 1)[0]
        assert "sudo" not in re.sub(r'"[^"]*"|\'[^\']*\'', "", code), ln


def test_bootstrap_script_never_advises_apt_install_systemd(tmp_path):
    # Same guardrail as the other dep surfaces: never advise removing/installing systemd via apt.
    assert "install systemd" not in _svc(tmp_path).deps_script()


def test_qemu_and_pio_are_managed_not_copyboxes(tmp_path):
    # qemu + PlatformIO are provisioned INTO the runtime root by the managed setup step, so the
    # pre-clone bootstrap no longer carries the $HOME qemu download or the pipx copybox. libslirp0 (a
    # genuine apt dependency) stays.
    script = _svc(tmp_path).deps_script()
    assert "espressif/qemu/releases" not in script and "qemu-xtensa" not in script
    assert "pipx" not in script
    assert "libslirp0" in script


def test_managed_tool_requires_verify_in_root_artifacts(tmp_path):
    # The qemu + pio requires verify the IN-ROOT artifact via a {runtime}-substituted check_file
    # (or the PATH `cmd` override); neither carries an install copybox anymore.
    svc = _svc(tmp_path)
    comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcom-qemu")
    reqs = {r.cmd: r for r in comp.requires if r.cmd in ("qemu-system-xtensa", "pio")}
    assert "{runtime}/build/tool-cache/qemu-xtensa" in reqs["qemu-system-xtensa"].check_file
    assert "{runtime}/build/tools/platformio" in reqs["pio"].check_file
    assert reqs["qemu-system-xtensa"].install == "" and reqs["pio"].install == ""   # managed, no copybox
    # the {runtime} token resolves to the runtime root (so the pre-check reads the real in-root path)
    life = svc._lifecycle()
    resolved = life._resolve_req_path(reqs["qemu-system-xtensa"].check_file)
    assert str(tmp_path) in resolved and "{runtime}" not in resolved


def test_qemu_param_default_points_at_the_in_root_binary(tmp_path):
    # The managed run passes --qemu <in-root binary> — the param default carries the
    # {runtime}-templated tool-cache path (expand_argv substitutes {runtime} at launch).
    svc = _svc(tmp_path)
    comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcom-qemu")
    qp = next(p for p in comp.run_params if p.name == "qemu")
    assert qp.arg == "--qemu"
    assert "{runtime}/build/tool-cache/qemu-xtensa" in qp.default and qp.default.endswith("qemu-system-xtensa")


def test_build_steps_provision_managed_tools_in_root(tmp_path):
    # The build's setup steps provision BOTH tools INSIDE the runtime root — a PlatformIO venv
    # and the source-built (headless, link-gated) qemu — and hand the managed pio to the build scripts
    # by absolute path.
    svc = _svc(tmp_path)
    comp = next(c for s in svc.stacks() for c in s.components if c.id == "meshcom-qemu")
    argvs = [" ".join(str(t) for t in st.get("argv", [])) for st in comp.build_steps]
    assert any("venv" in a and "build/tools/platformio" in a for a in argvs)                    # managed pio venv
    assert any("build-qemu.sh" in a and "build/tool-cache/qemu-xtensa" in a for a in argvs)     # managed qemu (source build)
    envs = [st.get("env", {}) for st in comp.build_steps]
    assert any(e.get("PIO", "").endswith("platformio/.venv/bin/pio") for e in envs)              # PIO by abs path


# --- GUI-only dependency taxonomy -------------------------------------------------------------------
# GUI availability is always SIMULATED here (FakeSystem / monkeypatched find_spec) — never inferred
# from the host, which would make these tests pass for the wrong reason on either kind of box.

def _scopes(svc):
    # (core, gui, gps) — GPS deps are a third, separately opt-in bucket
    # (`--with-gps`), because gpsd is only needed for a receiver on THIS box.
    # `_declared_dep_scopes` is the private split behind deps_script(); it is read directly
    # because the rendered script carries the buckets only as text, not as data.
    core, gui, _gps = svc._declared_dep_scopes()
    return core, gui


def test_gui_scope_is_exactly_what_the_manifest_declares(tmp_path):
    core, gui = _scopes(_svc(tmp_path))
    # EXACT invariants, not a denylist: a denylist rots and proves nothing about new deps.
    # The opt-in scope is GUI toolkits only. codec2/ALSA moved to core with the Voice
    # terminal variant (loraham-voice-cli): Voice is a first-class headless stack now, and
    # the CLI component's un-scoped requires win the core-wins merge over the GTK
    # component's gui-scoped copies — they are lean and pull no graphical chain.
    # python3-dev is GUI-scoped on purpose: only Sideband needs a compiler
    # (materialyoucolor has no aarch64 wheel). The node builds without one.
    # libx11-dev is Sideband's DISPLAY gate, not a build input: Kivy vendors its own SDL2, so
    # Sideband pulled no GUI apt dep at all and python3-dev was the only thing gating it — which a
    # headless build that installs python3-dev for other reasons satisfies, shipping a graphical
    # app on a headless image. See the manifest comment on the sideband require.
    assert sorted(gui) == ["sudo apt install -y libgtk-3-dev",
                           "sudo apt install -y libx11-dev",
                           "sudo apt install -y python3-dev"]
    assert not set(core) & set(gui)                 # a command lives in exactly one scope
    assert not any("gtk" in c for c in core)        # the graphical chain stays opt-in
    assert any("codec2" in c for c in core)         # Voice CLI variant -> core wins
    assert any("asound" in c for c in core)
    assert any("ncurses" in c for c in core)        # shared with chat -> core wins


def test_every_display_component_has_a_gui_gate():
    """A component that needs a DISPLAY must be excluded from headless installs.

    THE INVARIANT, not an inventory: exclusion is driven ENTIRELY by having at least one
    `gui = true` require, so a graphical component that declares none is silently installed on a
    headless box. That is not hypothetical — Sideband shipped on the Raspberry Pi OS *Lite* image
    exactly this way. Kivy vendors its own SDL2, so Sideband pulled no GUI apt package to gate on,
    and its only gui-scoped require was python3-dev — a COMPILER need that any build installing
    python3-dev for unrelated reasons (loraham-images does, for Reticulum's spidev/gpiod C
    extensions) satisfies. The literal GUI-scope assertion above could not catch that: it checks
    which install commands are gui-scoped, never whether a component that needs a display has one.

    "Has SOME gui = true require" is deliberately NOT the assertion — Sideband had one
    (python3-dev) throughout the bug, so that weaker form passes on the broken manifest and proves
    nothing. The gate must name a GRAPHICAL package: one a headless image can never legitimately
    acquire from lhpc. The pattern mirrors the fail-closed denylist the generated bootstrap script
    applies to its default transaction, so both ends agree on what "graphical" means.
    """
    import re
    import tomllib

    from lhpc.core.manifest import default_manifest_path

    # Same families as bootstrap-deps.sh's DRY_BAD denylist. python3-dev/build-essential and other
    # generic build tooling deliberately do NOT match: they are not evidence of a display.
    graphical = re.compile(r"\b(libgtk-|libgdk-|python3-tk|tk[0-9]|libsdl|libx11|libxcb|libxext|"
                           r"libwayland-|libegl|libgl[0-9x]|mesa-|xserver-|xwayland|libqt|kivy)")
    stacks = parse_manifest(tomllib.loads(default_manifest_path().read_text()))
    ungated = []
    for s in stacks:
        for c in getattr(s, "components", ()):
            env = " ".join(f"{k}={v}" for k, v in (c.run_env or ()))
            if "DISPLAY" not in f"{getattr(c, 'run', '') or ''} {env}":
                continue
            if not any(getattr(r, "gui", False) and graphical.search(getattr(r, "install", "") or "")
                       for r in (c.requires or ())):
                ungated.append(f"{s.id}/{c.id}")
    assert not ungated, (
        f"component(s) needing a DISPLAY with no GRAPHICAL `gui = true` require: {ungated}. "
        "They will be installed on a headless image. A generic build dep (python3-dev) is not a "
        "display gate — name a graphical package, as the sideband component does with libx11-dev."
    )


def test_default_script_body_is_exactly_the_core_scope(tmp_path):
    svc = _svc(tmp_path)
    _core, gui = _scopes(svc)
    script = svc.deps_script()
    # Drop the --dry-run guard first: it NAMES GUI packages in its denylist regex (to refuse them),
    # which must not be confused with installing them.
    body = script.split("# --- --dry-run", 1)[0] + script.split("exit 0\nfi", 1)[-1]
    head, _, tail = body.partition("--- GUI-only dependencies")
    for cmd in gui:                                  # GUI packages ONLY below the guard
        pkg = cmd.split()[-1]
        assert pkg not in head
        assert pkg in tail
    assert 'if [ -n "$WITH_GUI" ]' in tail


def test_moving_a_dep_between_scopes_changes_the_revision(tmp_path):
    # Same command SET, different scope: a revision that hashed commands alone would not move.
    # Two manifests declare the one command — first GUI-scoped, then core.
    as_gui = _svc_on(tmp_path, _synth(tmp_path / "gui.toml", [(True, False)]))
    as_core = _svc_on(tmp_path, _synth(tmp_path / "core.toml", [(False, False)]))
    assert sorted(sum(_scopes(as_gui), [])) == sorted(sum(_scopes(as_core), []))   # same set

    def _rev(s):
        return next(ln for ln in s.splitlines() if "dependency revision" in ln)
    assert _rev(as_gui.deps_script()) != _rev(as_core.deps_script())


def test_module_probe_uses_find_spec_and_is_honest(tmp_path, monkeypatch):
    import importlib.util

    from lhpc.core import lifecycle
    # Present-case on a module every interpreter ships — asserting tkinter here made the
    # test fail on any headless box (no python3-tk), where the probe is CORRECTLY False.
    assert lifecycle.module_present("json") is True
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert lifecycle.module_present("tkinter") is False
    def _boom(name):
        raise ImportError("no parent")
    monkeypatch.setattr(importlib.util, "find_spec", _boom)
    assert lifecycle.module_present("tkinter") is False


def test_dotted_module_names_are_rejected_at_parse():
    # find_spec("a.b") IMPORTS a — that would break the no-side-effect GET guarantee.
    from lhpc.core.manifest import _require_module
    for bad in ("a.b", "os.path", "", " x-y "):
        if bad.strip():
            with pytest.raises(ManifestError):
                _require_module(bad, "c")
    assert _require_module("tkinter", "c") == "tkinter"


@pytest.mark.parametrize("value, sources", [('["nightly"]', None), ("[]", ()), ('["stable", "dev"]', ("stable", "dev"))])
def test_require_sources_are_install_sources(tmp_path, value, sources):
    # `sources` names the install sources a require holds on (empty = every source): an unknown name is refused at
    # load, through the public loader, on the packaged manifest's jsoncpp require.
    from lhpc.core.manifest import load_manifest
    anchor = '    check_file = "/usr/include/jsoncpp/json/json.h"\n'
    text = (repo_paths.REPO / "lhpc/data/manifest.example.toml").read_text()
    text = re.sub(r"(?m)^    sources = .*\n(?=    install = \"sudo apt install -y libjsoncpp-dev\")", "", text)
    assert text.count(anchor) == 1 and "sources" not in text.split(anchor)[1].split("[[stack.component.require]]")[0]
    path = tmp_path / "manifest.toml"
    path.write_text(text.replace(anchor, anchor + f"    sources = {value}\n"))
    if sources is None:
        why = "meshtastic: require sources must be among pinned, stable, dev, binary, got 'nightly'"
        with pytest.raises(ManifestError, match=re.escape(why)):
            load_manifest(path)
        return
    req = next(r for s in load_manifest(path) for c in s.components for r in c.requires
               if r.check_file == "/usr/include/jsoncpp/json/json.h")
    assert req.sources == sources


def test_gui_deps_are_warn_not_block_in_the_install_gate(tmp_path):
    svc = _svc(tmp_path)                             # FakeSystem: no gtk headers
    gate = svc.install_dep_gate("voice")
    labels = lambda ds: [d["what"] for d in ds]
    assert any("GTK" in w for w in labels(gate["warn"]))
    assert not any("GTK" in w for w in labels(gate["block"]))
    # still VISIBLE — a GUI dep is opt-in, not hidden
    assert any("GTK" in d["what"] for d in svc.missing_system_deps("voice"))


# --- component-scoped skip (GUI absent) ------------------------------------------------------------

def _no_tkinter(monkeypatch):
    """Simulate a headless box with no python3-tk (this box HAS it)."""
    import importlib.util
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name: None if name == "tkinter" else real(name))


def test_meshcore_is_fully_headless_after_the_webui_migration(tmp_path, monkeypatch):
    # The MeshCore stack's GUI is now the browser-based meshcore-webui (no graphic dependency),
    # which replaced the Tk Node Manager. So MeshCore has NO gui-gated component: on a headless
    # box NOTHING is skipped — node, webui and CLI all install.
    svc = _svc(tmp_path)
    _no_tkinter(monkeypatch)
    st = svc.stack("meshcore")
    assert svc.gui_unavailable_components(st) == ()
    assert svc.gui_skipped_stack(st) is False
    work = next(w for s, w in svc._auto_install_scope() if s.id == "meshcore")
    assert work.skipped == ()
    ids = {c.id for c in work.source} | {c.id for c in work.build} | {c.id for c in work.test}
    assert "meshcore-webui" in ids and "meshcore-node" in ids


def test_voice_stack_stays_available_when_gtk_is_absent(tmp_path):
    # The GTK app is an OPTIONAL component since the terminal variant exists: without GTK
    # headers only that component is skipped — the stack itself is NOT gui-skipped and
    # installs/builds headless through loraham-voice-cli (the optional-GUI pattern).
    svc = _svc(tmp_path)                              # FakeSystem: no gtk headers
    st = svc.stack("voice")
    assert svc.gui_skipped_stack(st) is False
    assert svc.gui_unavailable_components(st) == ("loraham-voice",)
    scope = svc._auto_install_scope()
    assert len(scope) == len(svc.stacks())            # every stack still gets a ROW
    work = next(w for s, w in scope if s.id == "voice")
    assert "loraham-voice" in work.skipped            # the GTK component, not the stack
    assert "loraham-voice-cli" not in work.skipped


def _tree(root):
    """Every path under `root` with its mtime+size — a real zero-mutation fingerprint."""
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_direct_build_voice_drops_gtk_component_and_builds_the_terminal_variant(tmp_path):
    # Headless `lhpc build voice` no longer refuses: the GUI preflight drops the OPTIONAL
    # GTK component (never letting pkg-config fail mid-build) and the plan carries only the
    # -DNO_GTK terminal variant.
    svc = _svc(tmp_path)
    _seed_sources(svc, tmp_path, "voice")
    r = svc.build("voice", apply=False)
    assert r.ok is True
    assert any("loraham-voice-cli" in d for d in r.details)
    assert not any("[build] loraham-voice:" in d for d in r.details)


def test_direct_build_of_the_gtk_component_reports_no_work_not_success(tmp_path):
    # Asking for the OPTIONAL GTK component BY NAME on a headless box yields the typed
    # GUI no-work result (ok=True, built=0, explicitly 'skipped') — never a claimed
    # artifact, and never a step executed.
    svc = _svc(tmp_path)
    _seed_sources(svc, tmp_path, "voice")
    before = _tree(tmp_path)
    r = svc.build("loraham-voice", apply=True)
    assert r.ok is True
    assert r.data.get("built") == 0 and r.data.get("skipped") == ["loraham-voice"]
    assert "GUI dependencies not installed" in r.summary
    # Preflight decision: not one byte of state written — no marker, no log, no lock.
    assert _tree(tmp_path) == before


def test_direct_build_reticulum_skips_sideband_and_continues(tmp_path):
    svc = _svc(tmp_path)
    _seed_sources(svc, tmp_path, "reticulum")
    r = svc.build("reticulum", apply=False)
    assert r.ok is True
    assert not any("[build] sideband" in d for d in r.details)
    assert any("[skip] sideband" in d for d in r.details)


def test_skipped_is_a_valid_marker_status_and_not_a_failure(tmp_path):
    from lhpc.core import auto_install as ai
    assert "skipped" in ai.STACK_STATUSES


def test_direct_build_of_a_skipped_component_is_typed_no_work_not_success(tmp_path, monkeypatch):
    """`lhpc build loraham-voice` on a headless box where it IS installed: every requested
    component is skipped, so the result must be an explicit no-work/skipped outcome — never
    "succeeded"/"built" — and it must not execute a build step, mutate a marker or take a lock."""
    svc = _svc(tmp_path)
    _seed_sources(svc, tmp_path, "reticulum")
    before = _tree(tmp_path)
    r = svc.build("sideband", apply=True)
    assert "succeed" not in r.summary.lower() and "built" not in r.summary.lower()
    assert "Nothing to build" in r.summary
    assert r.data.get("skipped") == ["sideband"] and r.data.get("built") == 0
    assert _tree(tmp_path) == before                      # zero mutation


def test_direct_build_of_an_uninstalled_component_says_so(tmp_path, monkeypatch):
    """The same command when the component was never cloned. "Nothing to build" would hide the
    real reason behind the headless skip — the operator asked for THIS component by name, and
    the answer is that it is not installed. Checked BEFORE the GUI gate for exactly that."""
    svc = _svc(tmp_path)
    before = _tree(tmp_path)
    r = svc.build("sideband", apply=True)
    assert r.ok is False
    assert "not installed" in r.summary
    assert r.next_commands == ["lhpc install reticulum"]
    assert _tree(tmp_path) == before                      # zero mutation


def test_dry_run_build_of_a_skipped_component_reports_no_work(tmp_path):
    svc = _svc(tmp_path)
    _seed_sources(svc, tmp_path, "reticulum")
    r = svc.build("sideband", apply=False)
    assert "Nothing to build" in r.summary
    assert any("[skip] sideband" in d for d in r.details)


def test_partial_build_reports_succeeded_with_gui_skips(tmp_path, monkeypatch):
    """Headless work remains -> it is built AND the skip is preserved in the result."""
    svc = _svc(tmp_path)
    _seed_sources(svc, tmp_path, "reticulum")
    calls = []
    life = svc._lifecycle()
    class L:
        def build(self, comp, **kw):
            calls.append(comp.id)
            class R:
                ok, state, returncode, log_path, tail = True, type("S", (), {"value": "ok"})(), 0, "l", []
                cancelled = unsafe = False
                unsafe_scope = session_ident = ""
            return R()
        def __getattr__(self, n):
            return getattr(life, n)
    monkeypatch.setattr(svc, "_lifecycle", lambda: L())
    r = svc.build("reticulum", apply=True)
    assert r.ok is True
    assert "succeeded with GUI skips" in r.summary
    assert "sideband" in r.summary
    assert "sideband" not in calls                 # never built
    assert r.data.get("skipped") == ["sideband"]


# --- order-independent dedup + disjoint counters ---------------------------------------------------

def _synth(path, decls):
    """A one-stack manifest, written to `path`, whose components declare the SAME install command
    with the given (gui, optional) flags, in the given order. Returns `path`."""
    comps = []
    for i, (gui, optional) in enumerate(decls):
        comps.append(f'''
[[stack.component]]
id = "c{i}"
name = "C{i}"
kind = "service"
purpose = "p"
optional = {str(optional).lower()}
  [[stack.component.require]]
  gui = {str(gui).lower()}
  check_file = "/nonexistent/shared.h"
  install = "sudo apt install -y sharedpkg"
  note = "Shared header"
''')
    path.write_text('[[stack]]\nid = "syn"\nname = "Syn"\nsummary = "s"\nmain = "c0"\n' + "".join(comps))
    return path


def _svc_on(tmp_path, manifest):
    """A service reading `manifest` instead of the shipped one."""
    return ControllerService(manifest_path=manifest, system=FakeSystem().system,
                             paths=Paths(runtime_root=tmp_path))


@pytest.mark.parametrize("order", [
    [(True, False), (False, False)],       # GUI declared FIRST
    [(False, False), (True, False)],       # core declared FIRST
])
def test_core_declaration_wins_regardless_of_order(tmp_path, order):
    svc = _svc_on(tmp_path, _synth(tmp_path / "syn.toml", order))
    deps = svc.system_deps("syn")
    assert len(deps) == 1                                             # present ONCE
    assert deps[0]["gui"] is False                                    # core wins
    assert deps[0]["mandatory"] is True                               # normal semantics restored


def test_all_gui_declarations_stay_gui_only(tmp_path):
    svc = _svc_on(tmp_path, _synth(tmp_path / "syn.toml", [(True, False), (True, True)]))
    deps = svc.system_deps("syn")
    assert len(deps) == 1
    assert deps[0]["gui"] is True
    assert deps[0]["mandatory"] is False                              # GUI-only is never mandatory


def test_optional_and_gui_counters_are_disjoint(tmp_path):
    svc = _svc(tmp_path)
    ov = svc.dependency_overview()
    for sec in ov["sections"]:
        for d in sec["deps"]:
            if d.get("gui"):
                assert d["mandatory"] is False
    gui = [d for sec in ov["sections"] for d in sec["deps"]
           if not d["satisfied"] and d.get("gui")]
    opt = [d for sec in ov["sections"] for d in sec["deps"]
           if not d["satisfied"] and not d["mandatory"] and not d.get("gui")
           and not d.get("restart_pending")]
    assert ov["gui_missing"] == len(gui)
    assert ov["optional_missing"] == len(opt)
    assert not [d for d in gui if d in opt]                           # no dep counted twice


def _mesh(svc):
    # By ID, not by position: the stack also carries an optional GPS feed component, and
    # "the meshtasticd component" is what every caller here means.
    return next(c for c in svc.stack("meshtastic").components if c.id == "meshtastic")


# --- shipped build helpers: web assets follow the source; the link gate is fail-closed ------------
# Driven offline via LHPC_MESHTASTIC_WEB_TARBALL / fake readelf+ldd, so no network or real binary.

def _scripts():
    from lhpc.core.assets import asset_path
    return asset_path("scripts")


def _fake_tar(tmp_path, name="index.html", body="<html>ok</html>"):
    import subprocess
    import tarfile
    stage = tmp_path / "stage"; stage.mkdir()
    (stage / name).write_text(body)
    subprocess.run(["gzip", str(stage / name)], check=True)      # release ships gzipped members
    tar = tmp_path / "build.tar"
    with tarfile.open(tar, "w") as tf:
        tf.add(stage / f"{name}.gz", arcname=f"{name}.gz")
    import hashlib
    return tar, hashlib.sha256(tar.read_bytes()).hexdigest()


def _run_web(tmp_path, dest, tar, version="2.7.2", sha="", **env):
    import os
    import subprocess
    return subprocess.run(
        ["bash", str(_scripts() / "meshtastic-web-assets.sh"), str(dest), version, sha],
        env={**os.environ, "LHPC_MESHTASTIC_WEB_TARBALL": str(tar), **env},
        capture_output=True, text=True, timeout=60)


def test_web_client_is_verified_against_the_manifest_pin_and_recorded(tmp_path):
    dest = tmp_path / "web"
    tar, digest = _fake_tar(tmp_path)
    r = _run_web(tmp_path, dest, tar, sha=digest)
    assert r.returncode == 0, r.stderr
    assert "VERIFIED against the manifest pin" in r.stdout
    assert (dest / "index.html").read_text() == "<html>ok</html>"      # unpacked AND gunzipped
    prov = (dest.parent / "web.provenance").read_text()
    assert "web_version=2.7.2" in prov and f"web_sha256={digest}" in prov
    assert "pinned=yes" in prov and "source=lhpc-manifest" in prov


def test_the_web_client_is_taken_whole_out_of_the_containers_layer(tmp_path):
    """The layer has the client in the web server's folder, and there also the release's build.tar with the gzipped folder
    that it was packed from: neither is a file of the client."""
    import hashlib
    import tarfile
    html = tmp_path / "layer" / "usr" / "share" / "nginx" / "html"
    for name in ("index.html", "fonts/a.woff2", "sqlite3-x.wasm", "output/index.html.gz", "build.tar"):
        (html / name).parent.mkdir(parents=True, exist_ok=True)
        (html / name).write_text(name)
    layer = tmp_path / "layer.tar.gz"
    with tarfile.open(layer, "w:gz") as tf:
        tf.add(tmp_path / "layer" / "usr", arcname="usr")
    dest = tmp_path / "web"
    r = _run_web(tmp_path, dest, layer, sha=hashlib.sha256(layer.read_bytes()).hexdigest())
    assert r.returncode == 0, r.stderr
    assert {str(f.relative_to(dest)): f.read_text() for f in dest.rglob("*") if f.is_file()} == {
        name: name for name in ("index.html", "fonts/a.woff2", "sqlite3-x.wasm")}


WEB_COMMIT = "2.7.2.5-gabcdef12"          # a pin at a commit: the fifth after its release


@pytest.mark.requires_zstd
def test_the_web_client_of_a_commit_is_taken_whole_out_of_lhpcs_package(tmp_path):
    """The package has the client in the folder that it has on the box. Whatever is there is a file of the client, also under
    a name that a release's archives use for something else."""
    import hashlib
    import subprocess
    files = ("index.html", "fonts/a.woff2", "sqlite3-x.wasm", "notes.gz", "output/file.js", "build.tar")
    web = tmp_path / "pkg" / "build" / "tools" / "meshtastic-web" / "web"
    for name in files:
        (web / name).parent.mkdir(parents=True, exist_ok=True)
        (web / name).write_text(name)
    pkg = tmp_path / "pkg.tar.zst"
    subprocess.run(["tar", "--zstd", "-cf", str(pkg), "-C", str(tmp_path / "pkg"), "build"], check=True, timeout=60)
    dest = tmp_path / "web"
    digest = hashlib.sha256(pkg.read_bytes()).hexdigest()
    r = _run_web(tmp_path, dest, pkg, version=WEB_COMMIT, sha=digest)
    assert r.returncode == 0, r.stderr
    assert {str(f.relative_to(dest)): f.read_text() for f in dest.rglob("*") if f.is_file()} == {name: name for name in files}
    prov = (tmp_path / "web.provenance").read_text().splitlines()
    assert f"web_version={WEB_COMMIT}" in prov and f"web_sha256={digest}" in prov


@pytest.mark.requires_zstd
def test_a_releases_archive_is_refused_as_the_web_client_of_a_commit(tmp_path):
    """Its checksum is right and it has a start page: the label beside the checksum is the wrong one."""
    dest = tmp_path / "web"
    dest.mkdir(); (dest / "index.html").write_text("PREVIOUS")
    tar, digest = _fake_tar(tmp_path)
    r = _run_web(tmp_path, dest, tar, version=WEB_COMMIT, sha=digest)
    assert r.returncode == 3 and "VERIFIED" in r.stdout, r.stderr
    assert "build/tools/meshtastic-web/web" in r.stderr
    assert (dest / "index.html").read_text() == "PREVIOUS"
    assert not (tmp_path / "web.provenance").exists()


@pytest.mark.parametrize("version, rc, asked", [(WEB_COMMIT, 4, False), ("2.7.2", 7, True)])
def test_without_zstd_a_commits_web_client_is_refused_before_its_download(tmp_path, version, rc, asked):
    """The package could not be unpacked. A release does not need zstd: on the same box its download starts."""
    import shutil
    import subprocess
    bin_dir, dest = tmp_path / "bin", tmp_path / "web"
    bin_dir.mkdir()
    for tool in ("bash", "grep", "mktemp", "rm", "sha256sum", "cut", "tar", "find", "gunzip", "mkdir", "mv", "dirname", "cat", "cp"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    (bin_dir / "curl").write_text(f"#!/bin/bash\n: > '{tmp_path}/asked'\nexit 7\n")
    (bin_dir / "curl").chmod(0o755)
    dest.mkdir(); (dest / "index.html").write_text("PREVIOUS")
    r = subprocess.run([shutil.which("bash"), str(_scripts() / "meshtastic-web-assets.sh"), str(dest), version, "5a" * 32],
                       env={"PATH": str(bin_dir), "TMPDIR": str(tmp_path)}, capture_output=True, text=True, timeout=60)
    assert (r.returncode, (tmp_path / "asked").exists()) == (rc, asked), r.stderr
    assert asked or "sudo apt install -y zstd" in r.stderr
    assert (dest / "index.html").read_text() == "PREVIOUS"


@pytest.mark.parametrize("version", ["2.7.2", pytest.param(WEB_COMMIT, marks=pytest.mark.requires_zstd)])
def test_web_client_mismatch_fails_and_keeps_the_old_ui(tmp_path, version):
    dest = tmp_path / "web"
    dest.mkdir(); (dest / "index.html").write_text("PREVIOUS")
    tar, _digest = _fake_tar(tmp_path)
    r = _run_web(tmp_path, dest, tar, version=version, sha="0" * 64)
    assert r.returncode == 3
    assert "checksum mismatch" in r.stderr
    assert (dest / "index.html").read_text() == "PREVIOUS"            # never half-swapped


@pytest.mark.parametrize("files", [
    {"index.html.gz": gzip.compress(b"new"), "a.js.gz": gzip.compress(b"new" * 99)[:-9]},      # as when the disk is full
    {"srv/www/index.html": b"new"}, {"index.html": b""}], ids=["a file that does not unpack", "another folder", "empty"])
def test_a_web_client_that_does_not_come_whole_keeps_the_old_ui(tmp_path, files):
    """Its checksum is right: the archive itself, or the room to unpack it, is not."""
    import hashlib
    import io
    import tarfile
    dest, prov = tmp_path / "web", tmp_path / "web.provenance"
    dest.mkdir()
    (dest / "index.html").write_text("PREVIOUS")
    prov.write_text("web_version=2.7.1\n")
    tar = tmp_path / "web.tar"
    with tarfile.open(tar, "w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    r = _run_web(tmp_path, dest, tar, sha=hashlib.sha256(tar.read_bytes()).hexdigest())
    assert r.returncode != 0 and "VERIFIED" in r.stdout, r.stderr
    assert [f.name for f in dest.iterdir()] == ["index.html"] and (dest / "index.html").read_text() == "PREVIOUS"
    assert prov.read_text() == "web_version=2.7.1\n"


def _with_tool(tmp_path, tool, when, then):
    """The environment of a run whose `tool` does `then` when its arguments fit the shell pattern `when`."""
    import os
    import shutil
    own = tmp_path / "bin" / tool
    own.parent.mkdir()
    own.write_text(f"""#!/bin/bash
real() {{ {shutil.which(tool)} "$@"; }}
case "$*" in {when}) {then} ;; *) real "$@" ;; esac
""")
    own.chmod(0o755)
    return {"PATH": f"{own.parent}:{os.environ['PATH']}"}


@pytest.mark.parametrize("tool, when, then", [
    ("cat", "*", "exit 1"), ("mv", "*'web.new '*", "exit 1"), ("mv", "*web.old", 'real "$@"; kill -KILL $PPID')],
    ids=["no room for the record", "the new page is not moved", "stopped between the two moves"])
def test_a_web_client_that_is_not_put_in_place_keeps_the_old_ui(tmp_path, tool, when, then):
    """A stopped run leaves the old page aside; the next one puts it back before anything else."""
    page, record = tmp_path / "home" / "web", tmp_path / "home" / "web.provenance"
    page.mkdir(parents=True)
    (page / "index.html").write_text("PREVIOUS")
    record.write_text("web_version=2.7.1\n")
    tar, digest = _fake_tar(tmp_path)
    r = _run_web(tmp_path, page, tar, sha=digest, **_with_tool(tmp_path, tool, when, then))
    assert r.returncode != 0 and "VERIFIED" in r.stdout, r.stderr
    if "KILL" in then:
        assert _run_web(tmp_path, page, tar, sha="no sha").returncode == 2
    assert (page / "index.html").read_text() == "PREVIOUS" and record.read_text() == "web_version=2.7.1\n"
    assert _run_web(tmp_path, page, tar, sha=digest).returncode == 0
    assert sorted(str(f.relative_to(page.parent)) for f in page.parent.rglob("*")) == [
        "web", "web.provenance", "web/index.html"]
    assert record.read_text() == f"web_version=2.7.2\nweb_sha256={digest}\npinned=yes\nsource=lhpc-manifest\n"


def test_web_client_refuses_a_malformed_pin(tmp_path):
    # No sha, or a version that is neither a release's nor a commit's: nothing is fetched, nothing written. With a dash
    # before the count (as git describes it) LHPC would read the commit as older than its release.
    dest = tmp_path / "web"
    tar, digest = _fake_tar(tmp_path)
    assert _run_web(tmp_path, dest, tar, sha="notahash").returncode == 2
    for version in ("latest", "2.7.2-5-gabcdef12", "2.7.2.5", "2.7.2.5-gabc", "v2.7.2"):
        assert (version, _run_web(tmp_path, dest, tar, version=version, sha=digest).returncode) == (version, 2)
    assert not dest.exists()


def _run_gate(tmp_path, needed, ldd_out=None):
    """Run the link gate against a fake readelf/ldd reporting `needed`."""
    import os
    import subprocess
    fb = tmp_path / "fb"; fb.mkdir(exist_ok=True)
    lines = "".join(f"Shared library: [{n}]\n" for n in needed)
    (fb / "readelf").write_text(f"#!/usr/bin/env bash\ncat <<'E'\n{lines}E\n")
    (fb / "ldd").write_text("#!/usr/bin/env bash\ncat <<'E'\n"
                            + "".join(f"{n} => /lib/{n} (0x0)\n" for n in (ldd_out or needed))
                            + "E\n")
    for f in ("readelf", "ldd"):
        (fb / f).chmod(0o755)
    binary = tmp_path / "meshtasticd"; binary.write_text("x")
    return subprocess.run(["bash", str(_scripts() / "meshtastic-link-gate.sh"), str(binary)],
                          env={**os.environ, "PATH": f"{fb}:/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=60)


def test_link_gate_passes_a_server_only_binary(tmp_path):
    r = _run_gate(tmp_path, ["libyaml-cpp.so.0.8", "libuv.so.1", "libgpiod.so.3",
                             "libulfius.so.2.7", "libc.so.6"])
    assert r.returncode == 0, r.stderr
    assert "link gate OK" in r.stdout


@pytest.mark.parametrize("lib", ["libX11.so.6", "libSDL2-2.0.so.0", "libinput.so.10",
                                 "libxkbcommon.so.0", "libpulse.so.0", "libwayland-client.so.0"])
def test_link_gate_refuses_a_display_or_audio_dependency(tmp_path, lib):
    r = _run_gate(tmp_path, ["libc.so.6", lib])
    assert r.returncode == 3
    assert "forbidden libraries" in r.stderr and lib in r.stderr


def test_link_gate_catches_a_transitively_pulled_library(tmp_path):
    # Clean NEEDED, dirty closure: still fatal — the process would load it either way.
    r = _run_gate(tmp_path, ["libc.so.6"], ldd_out=["libc.so.6", "libpulse.so.0"])
    assert r.returncode == 3
    assert "transitive closure" in r.stderr


# --- generalized link gate (now also gates the source-built qemu-system-xtensa) --------------------
def _run_gate_ex(tmp_path, needed, ldd_out=None, label=None, readelf_fail=False, notfound=()):
    """Flexible gate driver: optional label arg, a forced readelf failure, `=> not found` closure lines."""
    import os
    import subprocess
    fb = tmp_path / "fbx"; fb.mkdir(exist_ok=True)
    if readelf_fail:
        (fb / "readelf").write_text("#!/usr/bin/env bash\necho 'readelf: Error: Not an ELF file' >&2\nexit 1\n")
    else:
        lines = "".join(f"Shared library: [{n}]\n" for n in needed)
        (fb / "readelf").write_text(f"#!/usr/bin/env bash\ncat <<'E'\n{lines}E\n")
    ldd_lines = "".join(f"{n} => /lib/{n} (0x0)\n" for n in (ldd_out or needed))
    ldd_lines += "".join(f"{n} => not found\n" for n in notfound)
    (fb / "ldd").write_text("#!/usr/bin/env bash\ncat <<'E'\n" + ldd_lines + "E\n")
    for f in ("readelf", "ldd"):
        (fb / f).chmod(0o755)
    binary = tmp_path / "artifact"; binary.write_text("x")
    argv = ["bash", str(_scripts() / "meshtastic-link-gate.sh"), str(binary)]
    if label is not None:
        argv.append(label)
    return subprocess.run(argv, env={**os.environ, "PATH": f"{fb}:/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=60)


def test_link_gate_labeled_failure_names_the_artifact_not_meshtasticd(tmp_path):
    # With a label the generic message is used — never the meshtasticd-specific remediation.
    r = _run_gate_ex(tmp_path, ["libc.so.6", "libGL.so.1"], label="qemu-system-xtensa (headless)")
    assert r.returncode == 3
    assert "qemu-system-xtensa (headless)" in r.stderr
    assert "meshtasticd" not in r.stderr


def test_link_gate_fails_closed_on_unresolved_library(tmp_path):
    # A `=> not found` in the closure is fatal — an unproven closure is not a pass.
    r = _run_gate_ex(tmp_path, ["libc.so.6"], notfound=["libfoo.so.1"])
    assert r.returncode == 2
    assert "unresolved shared libraries" in r.stderr and "libfoo.so.1" in r.stderr


def test_link_gate_fails_closed_when_readelf_cannot_inspect(tmp_path):
    # readelf that cannot inspect the binary is a failure, not a silent pass.
    r = _run_gate_ex(tmp_path, ["libc.so.6"], readelf_fail=True)
    assert r.returncode == 2
    assert "readelf could not inspect" in r.stderr


# --- non-source build inputs: the marker records the pins that are not commits ---------------
# The web client and the CLI are manifest VALUES compiled into the build, not git pins. Moving
# one leaves the checkout — and so the source-local marker — untouched, which is why the marker
# has to carry the values themselves.


def _mesh_svc_with(tmp_path, moved_text):
    """A service on `moved_text` (the real manifest with one build input moved, from the
    `manifest_with_moved_input` fixture), built and marked as of BEFORE the move. Returns
    (service, component)."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    built = _svc(tmp_path)
    comp = _mesh(built)
    src = tmp_path / "src" / "meshtastic-firmware"
    src.mkdir(parents=True, exist_ok=True)
    (src / comp.build_marker).write_text(
        BUILD_MARKER_TEXT + built._consumed_source_lines(comp))
    write_own_rev(built, comp)
    _stamp_inputs(built.build_inputs_path(comp), built.build_inputs_text(comp))
    assert built.is_built(_mesh(_svc(tmp_path))) is True, "the baseline must read built"
    moved = tmp_path / "moved-manifest.toml"
    moved.write_text(moved_text)
    svc = ControllerService(manifest_path=moved,
                            system=FakeSystem(commands=readable_heads(tmp_path)).system,
                            paths=Paths(runtime_root=tmp_path))
    return svc, _mesh(svc)


@pytest.mark.parametrize("name", ["meshtastic-cli", "meshtastic-decoder-crypto"])
def test_moving_one_input_alone_reads_not_built(tmp_path, manifest_with_moved_input, name):
    """The firmware pin has not moved, so the checkout and its marker are untouched. Before the
    marker recorded these values, the box kept serving the OLD client or running the OLD CLI and
    still said "built"."""
    text, _old = manifest_with_moved_input("meshtastic", name, "9.9.9")
    svc, comp = _mesh_svc_with(tmp_path, text)
    assert (name, "9.9.9") in comp.build_inputs
    assert svc.is_built(comp) is False


def test_a_rebuild_at_the_new_inputs_reads_built_again(tmp_path, manifest_with_moved_input):
    """The remedy has to actually resolve: rewriting the marker at the new values is what a
    rebuild does, and the stack must then read built rather than staying stuck."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    svc, comp = _mesh_svc_with(tmp_path, manifest_with_moved_input("meshtastic", "meshtastic-cli", "9.9.9")[0])
    marker = tmp_path / "src" / "meshtastic-firmware" / comp.build_marker
    marker.write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(comp))
    write_own_rev(svc, comp)
    _stamp_inputs(svc.build_inputs_path(comp), svc.build_inputs_text(comp))
    assert svc.is_built(comp) is True


@pytest.mark.parametrize("package", ["sbapp", "pillow", "urllib3"])
def test_a_moved_package_pin_makes_a_built_sideband_read_not_built(tmp_path, manifest_with_moved_input, package):
    """Sideband installs each from PyPI at a pinned version, a value no source sha carries. Before
    the pin was recorded, a bump left every built box saying Sideband was current while it ran the
    old version; a rebuild at the new pin must read built again."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT

    def sideband(svc):
        return next(c for c in svc.stack("reticulum").components if c.id == "sideband")

    def mark_built(svc, comp):
        marker = svc._lifecycle().source_dir(comp) / comp.build_marker
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(comp))
        write_own_rev(svc, comp)
        _stamp_inputs(svc.build_inputs_path(comp), svc.build_inputs_text(comp))

    built = _svc(tmp_path)
    mark_built(built, sideband(built))
    assert built.is_built(sideband(_svc(tmp_path))) is True, "the baseline must read built"
    moved = tmp_path / "moved-manifest.toml"
    moved.write_text(manifest_with_moved_input("sideband", package, "9.9.9")[0])
    svc = ControllerService(manifest_path=moved,
                            system=FakeSystem(commands=readable_heads(tmp_path)).system,
                            paths=Paths(runtime_root=tmp_path))
    comp = sideband(svc)
    assert (package, "9.9.9") in comp.build_inputs
    assert svc.is_built(comp) is False
    mark_built(svc, comp)
    assert svc.is_built(comp) is True


def test_the_recorded_inputs_are_the_literals_the_build_actually_uses(tmp_path, manifest_with_moved_input):
    """Two copies of one version can disagree. The marker would then record a value the build
    never used, so the manifest refuses to load rather than answering about the wrong thing."""
    from lhpc.core.manifest import load_manifest
    text, _old = manifest_with_moved_input("meshtastic", "meshtastic-cli", "9.9.9", drift=True)
    bad = tmp_path / "drifted.toml"
    bad.write_text(text)
    with pytest.raises(ManifestError, match="must be an argv token"):
        load_manifest(bad)


def test_an_artifact_that_records_inputs_still_reads_built_to_a_controller_without_them(tmp_path):
    """The reason the inputs are BESIDE the marker and not inside it.

    A published artifact is installed by whatever controller a box happens to run. If the
    recorded inputs lived in the marker, an artifact carrying them would read NOT built on every
    box that had not upgraded yet, and an artifact without them reads NOT built on every box that
    had — so neither publishing first nor releasing first was safe, and a release could not be
    ordered at all. This is that property: the marker a NEW build writes is byte-for-byte what an
    OLD controller expects.
    """
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    svc = _svc(tmp_path)
    c = _mesh(svc)
    src = tmp_path / "src" / "meshtastic-firmware"
    src.mkdir(parents=True, exist_ok=True)
    (src / c.build_marker).write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(c))
    write_own_rev(svc, c)
    _stamp_inputs(svc.build_inputs_path(c), svc.build_inputs_text(c))

    assert (src / c.build_marker).read_text() == BUILD_MARKER_TEXT, (
        "the marker gained content an older controller would not expect")
    assert svc.build_inputs_path(c).exists(), "the inputs were not recorded at all"
    assert svc.is_built(_mesh(_svc(tmp_path))) is True


def test_an_artifact_that_predates_the_recorded_inputs_reads_not_built(tmp_path):
    """The other half: a stale artifact says so, and the operator is told to reinstall it rather
    than to run a build the binary channel refuses."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    svc = _svc(tmp_path)
    c = _mesh(svc)
    src = tmp_path / "src" / "meshtastic-firmware"
    src.mkdir(parents=True, exist_ok=True)
    (src / c.build_marker).write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(c))
    assert svc.is_built(_mesh(_svc(tmp_path))) is False


# --- the time-source copybox on the dependency panel --------------------------------------------
# The other half of the NMEA policy. The standalone bootstrap keeps its own shell pre-flight
# because it may run before lhpc exists; the running controller does not re-derive any of that,
# it already knows its effective GPS source. One policy, two boundaries.
#
# The first implementation of this feature defined the copybox helper and never wired it to a
# caller, while the report claimed the surface was closed. These tests exist so that cannot
# recur silently.

def test_the_copybox_is_refused_on_a_direct_nmea_box():
    from lhpc.core import deps
    offer, text = deps.time_source_offer("nmea", "op")
    assert offer is False
    assert "apt install" not in text, "an installable command was handed to an NMEA box"
    assert "UBX" in text and "source to gpsd" in text     # names the reason and the way out


@pytest.mark.parametrize("source", ["gpsd", "auto", ""])
def test_the_copybox_is_offered_for_gpsd_and_auto(source):
    from lhpc.core import deps
    offer, text = deps.time_source_offer(source, "op")
    assert offer is True
    assert "apt install -y chrony gpsd" in text


def test_the_copybox_warns_before_it_installs_not_after():
    # Ordering is the whole point: gpsd with Debian's USBAUTO claims the receiver the moment it
    # is installed, and on a u-blox that is irreversible from software. A caution printed after
    # the apt line would be advice about something that already happened.
    from lhpc.core import deps
    text = deps.time_source_install_cmd("op")
    assert text.index("source = nmea") < text.index("apt install")


def test_the_dependency_panel_carries_the_time_source_entry(tmp_path):
    # The wiring the first round claimed and did not do.
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    groups = {g["title"]: g for g in svc.controller_system_deps()}
    assert "Time source" in groups
    dep = groups["Time source"]["deps"][0]
    assert dep["bootstrap"] is False      # it has its own scaffold; never fold it in twice
    assert not dep["required"]            # a box with another time daemon is not broken
    assert "apt install -y chrony gpsd" in dep["install"]


@pytest.mark.parametrize("arch, rtc, dropin, listed", [
    ("x86_64", True, False, False),
    ("x86_64", False, False, True),
    ("x86_64", True, True, True),         # set up by hand: its state and its repair stay in reach
    ("aarch64", True, False, True),       # a Pi 5 has a clock too
    ("", True, False, True),              # a machine that can't be read
], ids=["pc", "pc-no-clock", "pc-set-up", "pi5", "unknown"])
def test_the_time_source_is_not_listed_on_a_pc_with_a_hardware_clock(tmp_path, arch, rtc, dropin, listed):
    from lhpc.core import deps, platforms
    fake = FakeSystem(files={platforms.KERNEL_ARCH: arch},
                      paths={p for p, there in ((deps.RTC_DEV_PATH, rtc), (deps.CHRONY_DROPIN_PATH, dropin)) if there})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    in_doctor = any("clock discipline" in ln for ln in svc.doctor().details)
    in_console = any("clock discipline" in d["label"] for s in svc.dependency_overview()["sections"] for d in s["deps"])
    assert (in_doctor, in_console) == (listed, listed)


def test_an_unreadable_gps_config_refuses_the_copybox():
    """Uncertainty about receiver ownership fails safe here exactly as it does in the bootstrap
    pre-flight. The previous version returned "" for a failed read, which is the same value as an
    ABSENT [gps] section — legitimately `auto` — so it rendered an installable `apt install` for
    a box whose configuration it had just failed to read. The comment justifying that claimed the
    standalone script was an independent second guard; it is not, because the copybox runs apt
    directly rather than invoking the script."""
    from lhpc.core import deps
    offer, text = deps.time_source_offer(deps.TIME_SOURCE_SOURCE_UNKNOWN, "op")
    assert offer is False and "apt install" not in text
    assert "holds a wrong value" in text
    # and an ABSENT section is still the fresh-image case, still offered
    assert deps.time_source_offer("", "op")[0] is True


def test_a_failed_config_read_reaches_the_panel_as_unknown(tmp_path, monkeypatch):
    from lhpc.core import deps
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(type(svc), "config",
                        lambda self: (_ for _ in ()).throw(RuntimeError("unreadable")))
    assert svc._gps_source_for_offer() == deps.TIME_SOURCE_SOURCE_UNKNOWN


@pytest.mark.parametrize("saved, why", [
    ('[gps]\nsource = "nmea"\ndevice = "/dev/ttyACM0"\n[webserver\n', "holds a wrong value"),
    ('[gps]\nsource = "nmea"\n', "holds a wrong value"), ('gps = "nmea"\n', "holds a wrong value"),
    ('[gps]\nsource = "nmea"\ndevice = "/dev/ttyACM0"\n', "reads the receiver directly"), ('[gps]\nsource = "off"\n', "")],
    ids=["a broken line elsewhere", "no device", "no table", "in order", "off"])
def test_the_saved_gps_settings_decide_whether_gpsd_is_offered(tmp_path, saved, why):
    """gpsd takes the receiver from a box that reads it directly. Settings that cannot be read, or do not hold, say nothing."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text(saved)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    [text] = [d["install"] for g in svc.controller_system_deps() if g["title"] == "Time source" for d in g["deps"]]
    assert ("apt install" in text) is (not why) and why in text, text


def test_a_half_finished_setup_does_not_read_as_satisfied(tmp_path, monkeypatch):
    """The drop-in is written early. A setup that failed after that — chrony refusing to start,
    the prefer edit failing — would leave the file behind, and the panel would report the
    dependency satisfied and hide the copybox offering the repair. Both ends of the setup must be
    visible before it counts."""
    from lhpc.core import deps
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    seen = {deps.CHRONY_DROPIN_PATH}          # drop-in only: the half-finished state
    monkeypatch.setattr(type(svc._system.fs), "exists", lambda self, p: p in seen, raising=False)
    assert svc._time_source_present() is False
    seen.add(deps.CLOCK_EPOCH_PATH)           # the boot floor survives failed re-runs: NOT a witness
    assert svc._time_source_present() is False
    seen.add(deps.TIME_SOURCE_STAMP_PATH)     # the per-run witness, written only after the verdict
    # A box set up before fake-hwclock joined the time source (F-B1): drop-in and stamp present,
    # no LHPC fake-hwclock default -> NOT satisfied, so the panel offers the repair command.
    assert svc._time_source_present() is False
    seen.add(deps.FAKE_HWCLOCK_DEFAULT_PATH)
    assert svc._time_source_present() is True


def test_resolve_req_path_multiarch(tmp_path, monkeypatch):
    """The {multiarch} token resolves to the arch triple (a module constant, computed
    once): Pi -> the aarch64 literal (behavior unchanged), x86 -> truthful."""
    from lhpc.core.config import load_config
    from lhpc.core.lifecycle import Lifecycle
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    lc = Lifecycle(Paths(runtime_root=tmp_path), (), load_config(Paths(runtime_root=tmp_path)),
                   FakeSystem().system)
    for triple in ("aarch64-linux-gnu", "x86_64-linux-gnu"):
        monkeypatch.setattr(lcmod, "_MULTIARCH", triple)
        assert lc._resolve_req_path("/usr/lib/{multiarch}/libslirp.so.0") \
            == f"/usr/lib/{triple}/libslirp.so.0"
    assert lc._resolve_req_path("{runtime}/build/x") == f"{tmp_path}/build/x"
    # the module constant itself is a known triple (unknown arch -> aarch64 fallback)
    assert lcmod._MULTIARCH.endswith("-linux-gnu")
