"""Properties of the SUITE itself, so a test can only pass here for the reason it passes in CI.

CI and the local lane both run `python -m pytest`, because `-m` puts the working directory on
`sys.path` and so makes the imported tree and the `--cov=lhpc` measured tree the same one; the
console script imports the installed package and coverage of the checkout collapses. That is a
deliberate change from the older arrangement, where CI used the console script and a module
reaching outside CI's import surface collected locally and died there with
`ModuleNotFoundError: No module named 'tests'`.

The properties below are what now stands in for that runner difference. They hold whichever
launcher is used, so the suite cannot quietly regrow a dependency on the repo root being
importable — which is the real invariant, and the reason this module did not go away with the
runner change.
"""
from __future__ import annotations

import ast
import re

import pytest

import repo_paths

TESTS_DIR = repo_paths.TESTS
# EVERY module in the suite, at any depth — the tests live in per-owner subdirectories, so a
# non-recursive glob would quietly check nothing and still report green.
MODULES = sorted(p for p in TESTS_DIR.rglob("*.py")
                 if p.name != "conftest.py" and "__pycache__" not in p.parts)


def _imported_roots(tree):
    """Every top-level module name the file imports, from both import forms."""
    roots = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.append(node.module.split(".")[0])
    return roots


@pytest.mark.parametrize("path", MODULES, ids=lambda p: str(p.relative_to(TESTS_DIR)))
def test_no_test_module_imports_another_test_module(path):
    """Shared helpers belong in `conftest.py` (a fixture), not in a sibling test module.

    `from tests.test_gps import ...` needs the repo root importable; `from test_gps import ...`
    needs the tests directory importable and silently re-imports a module pytest also collects.
    Neither is guaranteed, and the failure mode is a collection error in CI only.

    The two plain helper modules at the root of `tests/` (`repo_paths`, `htmlq`) are NOT test
    modules and are fine to import: pytest puts `tests/` on `sys.path` for its conftest, so they
    resolve from every subdirectory under both lanes.
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    offenders = {r for r in _imported_roots(tree) if r == "tests" or r.startswith("test_")}
    assert not offenders, (
        f"{path.name} imports {sorted(offenders)}. Move the shared helper into tests/conftest.py "
        f"and take it as a fixture — see fake_gpsd.")


@pytest.mark.parametrize("path", MODULES, ids=lambda p: str(p.relative_to(TESTS_DIR)))
def test_no_test_module_needs_a_browser(path):
    """`tests/` must run on a machine with no browser at all.

    Chromium belongs to the testlab browser lane, which is opt-in and skips with a reason when
    the browser is missing. A single import here would make the ordinary suite — the one that
    runs on a Pi and on every developer box — uncollectable without it.
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    browsers = {r for r in _imported_roots(tree) if r in {"playwright", "selenium", "pyppeteer"}}
    assert not browsers, (
        f"{path.name} imports {sorted(browsers)}. Browser tests live in testlab/tests/browser, "
        f"which is gated on LHPC_BROWSER=1 and a usable Chromium.")


def test_a_process_running_on_the_host_is_invisible_to_the_suite(monkeypatch, tmp_path):
    """tests/README rule 4: no test may depend on what happens to run on the developer's machine.
    A process that LOOKS like a running stack (here the MeshCom emulator, `qemu-system-xtensa`,
    which a developer box may well be running) must not reach a test through the real process
    table. It did (R12): the GPS monitor test's `lhpc gps --source fixed` was refused "in use
    by: meshcom-qemu" whenever an emulator ran on the box."""
    import subprocess
    import sys

    from lhpc.adapters.cli.main import main
    host = subprocess.Popen(["qemu-system-xtensa", "-c", "import time; time.sleep(30)"],
                            executable=sys.executable)                          # argv[0] only
    try:
        assert main(["gps", "--source", "fixed", "--lat", "51.5", "--lon", "-0.1"]) == 0
    finally:
        host.kill()
        host.wait(5)


def test_a_unit_running_on_the_host_is_invisible_to_the_suite(monkeypatch, tmp_path):
    """The same for a systemd unit: here a `systemctl` that reports every unit active, as on a developer box whose
    daemon runs as a unit. The real unit probe must read "not found"."""
    from lhpc.core.model import SystemdScope
    from lhpc.core.probes import backends, systemd
    (tmp_path / "systemctl").write_text("#!/bin/sh\necho LoadState=loaded\necho ActiveState=active\n")
    (tmp_path / "systemctl").chmod(0o755)
    monkeypatch.setitem(backends._FIXED_ENV, "PATH", f"{tmp_path}:/usr/bin:/bin")
    for scope in SystemdScope:
        probe = systemd.probe_unit(backends.RealSystem(), "loraham-daemon@433.service", scope)
        assert probe.state is systemd.UnitState.NOT_FOUND, (scope, probe)


def test_a_fake_spawn_pid_never_names_a_host_process(tmp_path, monkeypatch):
    """tests/README rule C12: `Lifecycle` records a spawn's identity from the HOST's /proc whatever System is
    injected, so a fake spawn that returned a possible pid (4321) recorded a host process as LHPC's own on a host
    running that pid. conftest's `_no_fake_spawn_of_a_host_pid` fails such a pid where it is captured; a real
    child of the test keeps its identity. No signal is sent: `record_launch` is a spy that reports success."""
    import os
    import subprocess
    import sys

    from lhpc.core import procident
    from lhpc.core.config import Config, OperatorConfig
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.model import Component, ComponentKind, Stack
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem

    stack = Stack(id="s", name="s", main="c")
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE, run_argv=("true",))
    idents = []

    def life(pid):
        lc = Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()), FakeSystem().system,
                       spawn=lambda argv, log, cwd=None, env=None: pid)
        lc.OBSERVE_TIMEOUT_S = 0.0
        monkeypatch.setattr(lc, "record_launch", lambda *a, ident=None, **k: idents.append(ident) or True)
        return lc

    with pytest.raises(pytest.fail.Exception, match="NO_PID"):
        life(os.getppid()).start(stack, comp)               # a live process that is not the test's child
    assert idents == []
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        assert life(child.pid).start(stack, comp).ok         # the test's own child: captured as it is
        assert [i["starttime"] for i in idents] == [procident.proc_identity(child.pid)["starttime"]]
    finally:
        child.stdin.close()
        child.wait(5)


def test_the_hosts_sshd_config_is_invisible_to_the_suite(monkeypatch, tmp_path, capsys):
    """tests/README rule 4: a box without saved open ports seeds its SSH rows from sshd's `Port` lines.
    Through a CLI `main()` that read went to the developer's own /etc/ssh, so a host sshd on 2222
    changed the rows a test saw. Any host read now fails this test (the conftest pin answers for "/")."""
    from lhpc.adapters.cli.main import main
    from lhpc.core import open_ports

    def no_host_files(*_a):
        raise AssertionError("the suite read the host's /etc/ssh")
    monkeypatch.setattr(open_ports, "Path", no_host_files)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    assert main(["bootstrap", "--yes"]) == 0
    capsys.readouterr()
    assert main(["firewall", "open-port", "list"]) == 0
    assert "SSH" in capsys.readouterr().out


# Written with a character class so this module does not cite them itself.
_ABSENT_PLAN_CITATION = re.compile(rb"plans/PLAN[-]")


def test_no_file_cites_a_plan_file_the_repository_does_not_ship():
    """Plan files live outside the repository; a comment that cites one points a
    maintainer at nothing. Cite the shipped doc (docs/maintenance.md, docs/test-matrix.md)."""
    hits = []
    for top in ("lhpc", "testlab", "tests", "deploy", "docs", ".github"):
        for p in sorted((repo_paths.REPO / top).rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts \
                    and _ABSENT_PLAN_CITATION.search(p.read_bytes()):
                hits.append(str(p.relative_to(repo_paths.REPO)))
    assert hits == []


def _rewrites_under_an_open_page(path) -> list:
    """`<file>:<line>` of each write or removal of the radio list (`radios.toml`) that a browser test makes after its
    `flask_page(...)` call, in the same function."""
    out = []
    for fn in (n for n in ast.walk(ast.parse(path.read_text(), filename=str(path))) if isinstance(n, ast.FunctionDef)):
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        opened = [c.lineno for c in calls if isinstance(c.func, ast.Name) and c.func.id == "flask_page"]
        out += [f"{path.name}:{c.lineno}" for c in calls
                if opened and c.lineno > min(opened) and isinstance(c.func, ast.Attribute)
                and c.func.attr in ("write_text", "write_bytes", "unlink") and "radios.toml" in ast.unparse(c.func.value)]
    return out


def test_no_browser_test_rewrites_the_radio_list_under_an_open_page():
    """A browser test changes the radio list of an open page only through the `set_radios` fixture, which leaves the
    page first: a radio column polls /api/daemon/<rid> every 3 s, and a poll landing between a rewrite and a reload is
    a 404 for a radio no longer listed (a console error that fails the test, by timing: the x86 lab lane met it)."""
    browser = repo_paths.REPO / "testlab" / "tests" / "browser"
    hits = [h for p in sorted(browser.glob("test_*.py")) for h in _rewrites_under_an_open_page(p)]
    assert len(sorted(browser.glob("test_*.py"))) > 20 and hits == [], hits


def test_the_ci_test_step_names_its_failed_and_errored_tests():
    """CI's `Tests` step reports failures (`f`) and errors (`E`) in the short summary, so a red run names its test ids.
    pytest's `-r` replaces the default `fE`: a bare `-rs` prints the skips and no FAILED line at all."""
    lines = (repo_paths.REPO / ".github" / "workflows" / "ci.yml").read_text().splitlines()
    at = next(i for i, line in enumerate(lines) if line.strip() == "- name: Tests (with branch coverage)")
    run = next(line.strip() for line in lines[at + 1:] if line.strip().startswith("run: "))
    flags = [a[2:] for a in run.split() if a.startswith("-r") and len(a) > 2]
    assert len(flags) == 1 and "f" in flags[0] and "E" in flags[0], run


# Written with a character class so this module does not match itself.
_WAITRESS_SERVER = re.compile(r"\bcreate_server[(]")


def test_a_real_waitress_server_in_a_test_is_served_through_one_helper():
    """One literal construction site of a real Waitress server, in test_console_offline.py (its `_served`): closing
    the server's sockets from the test thread races its loop's select() (EBADF in that thread, reported on another
    test). A line scan, so it does not tell a call moved elsewhere in that file, a comment or `create_server (` apart.
    A second user reuses `_served` (moved to a shared module), never a copy."""
    hits = []
    for top in ("tests", "testlab", "demo"):
        for p in sorted((repo_paths.REPO / top).rglob("*.py")):
            if "__pycache__" not in p.parts:
                hits += [f"{p.relative_to(repo_paths.REPO)}:{n}"
                         for n, line in enumerate(p.read_text().splitlines(), 1) if _WAITRESS_SERVER.search(line)]
    assert [h.rsplit(":", 1)[0] for h in hits] == ["tests/web/test_console_offline.py"], hits   # the helper's one


_ADMIT_BOUND = re.compile(r"LHPC_WEB_ADMIT_TIMEOUT_S['\"]\s*,\s*['\"]([^'\"]*)")


def test_no_test_raises_the_web_admission_bound():
    """A test whose web Start spawns the real `lhpc _stack-start` child waits for the child's decision through
    the `web_admission_waits_for_the_child` fixture (tests/conftest.py), never by raising the parent's 3 s
    admission bound: a bound wide enough for a busy machine still decides by time alone. Lowering it (a fake
    child that is meant to render `pending`) stays allowed. A line scan of each value a test sets the variable to;
    the scan is anchored on a known lowering (tests/web/test_webjob.py, 0.2), so a scan that finds nothing fails."""
    seen = []
    for top in ("tests", "testlab"):
        for p in sorted((repo_paths.REPO / top).rglob("*.py")):
            if "__pycache__" not in p.parts:
                seen += [(str(p.relative_to(repo_paths.REPO)), n, m.group(1))
                         for n, line in enumerate(p.read_text().splitlines(), 1)
                         for m in _ADMIT_BOUND.finditer(line)]
    assert any(path == "tests/web/test_webjob.py" and value == "0.2" for path, _n, value in seen), seen
    assert [s for s in seen if float(s[2]) >= 3.0] == [], seen


def test_the_pyodide_probe_refuses_a_host_python_before_it_changes_the_process(monkeypatch):
    """demo/tests/probe.py is the script of the headless Pyodide gate (demo/tests/boot.mjs), not a test. A pytest
    run that names it imports it, and the LHPC_SYSTEM_PROVIDER it sets then hands the demo's simulated host to a
    later ControllerService built without `system=` or `manifest_path=` in that process. On a host Python it
    refuses before it changes the environment, sys.path or the disk."""
    import os
    import runpy
    import sys
    monkeypatch.setenv("LHPC_SYSTEM_PROVIDER", "kept")
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", "kept")
    path0 = list(sys.path)
    monkeypatch.setattr(sys, "path", list(path0))
    monkeypatch.setattr(os, "makedirs", lambda *a, **k: pytest.fail("the probe wrote to the host"))
    monkeypatch.setitem(sys.modules, "lhpc_demo.app", None)       # importing the demo app fails here
    with pytest.raises(RuntimeError, match="Pyodide"):
        runpy.run_path(str(repo_paths.REPO / "demo" / "tests" / "probe.py"))
    assert os.environ["LHPC_SYSTEM_PROVIDER"] == os.environ["LHPC_RUNTIME_ROOT"] == "kept"
    assert sys.path == path0


_PROCESS_EFFECT = re.compile(r"os\.(environ|putenv|makedirs|chdir)\b|sys\.path\.(insert|append)\b")   # also `_os.`


def _import_time(body):
    """Walk import-time statement bodies, including classes; skip functions. A block header (an if/with/for test,
    a match subject) is not scanned."""
    for n in body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        blocks = [b for f in ("body", "orelse", "finalbody", "handlers", "cases")
                  for b in getattr(n, f, [])]
        yield from _import_time(blocks) if blocks else (n,)


def test_no_script_under_a_tests_dir_changes_the_process_when_imported_but_the_probe():
    """A script under a tests/ dir that is not a test_*.py or conftest.py runs its import-time code in the pytest
    process when a run names it, as demo/tests/probe.py did. The probe is the one such script (its guard: the test
    above); a new one does that work in a function. Anchored on the probe, so a scan that finds nothing fails."""
    hits = set()
    for top in ("tests", "testlab", "demo", "lhpc"):
        for p in sorted((repo_paths.REPO / top).rglob("*.py")):
            rel = p.relative_to(repo_paths.REPO)
            if "tests" in rel.parts[:-1] and not p.name.startswith("test_") and p.name != "conftest.py":
                src = p.read_text()
                if any(_PROCESS_EFFECT.search(ast.get_source_segment(src, n))
                       for n in _import_time(ast.parse(src).body)):
                    hits.add(str(rel))
    assert hits == {"demo/tests/probe.py"}, hits
