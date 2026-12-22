"""The demo's DemoService (and every other demo class) overrides lhpc methods. When lhpc adds a parameter, an override
that lacks it breaks the demo at run time only (a TypeError in the browser), never at import. Test 1 is the generic
guard: every method of a demo class that overrides an `lhpc.*` method takes all of the parent's parameter names (or
**kwargs). Test 2 runs the real public caller, `install_dep_gate`, for every demo stack; test 3 opens every demo stack's
System dependencies menu page and Install › Dependencies through the demo app; then Home's port rows and Webserver box, the IPv6 shim.

Importing the demo sets LHPC_FW_PATH_PREFIX and installs its shims at import (demo/lhpc_demo/app.py), so all demo
imports run in ONE child interpreter per module, with its own runtime root, HOME and TMPDIR: this test process changes
no sys.path, os.environ or sys.modules. An import error in the child is a non-zero exit, never a skip."""
import json
import os
import subprocess
import sys

import htmlq
import pytest
import repo_paths

REPO = repo_paths.REPO
DEMO_PKG = REPO / "demo" / "lhpc_demo"

_CHILD = r'''
import inspect, importlib, json, pkgutil
import lhpc_demo.app                     # the demo's own import-time setup first (env default + shims)
import lhpc_demo
from lhpc_demo.service import DemoService

modules, pairs, offenders = [], [], []           # modules = the ones imported and scanned
for modname in ["lhpc_demo"] + ["lhpc_demo." + m.name for m in pkgutil.iter_modules(lhpc_demo.__path__)]:
    mod = importlib.import_module(modname)
    modules.append(modname)
    for _cname, cls in inspect.getmembers(mod, inspect.isclass):
        if cls.__module__ != modname:
            continue
        for name, fn in vars(cls).items():
            if isinstance(fn, (staticmethod, classmethod)):
                fn = fn.__func__
            if name.startswith("__") or not callable(fn):
                continue
            for base in cls.__mro__[1:]:
                if name not in vars(base) or not base.__module__.startswith("lhpc."):
                    continue
                parent = vars(base)[name]
                if isinstance(parent, (staticmethod, classmethod)):
                    parent = parent.__func__
                own = inspect.signature(fn).parameters
                override = f"{modname}.{cls.__qualname__}.{name}"
                pairs.append([override, f"{base.__module__}.{base.__qualname__}.{name}"])
                missing = set(inspect.signature(parent).parameters) - set(own)
                if missing and not any(p.kind is p.VAR_KEYWORD for p in own.values()):
                    offenders.append(f"{override} lacks {sorted(missing)}")
                break

svc = DemoService()
gates = {}
for st in svc.stacks():
    try:
        gates[st.id] = svc.install_dep_gate(st.id, source="")["block"]
    except Exception as e:  # reported per stack, so one run shows every failing stack
        gates[st.id] = f"{type(e).__name__}: {e}"
from lhpc_demo.app import build_app
app, _svc = build_app(svc)
app.config["SESSION_COOKIE_SECURE"] = False
client = app.test_client()
panels = {}                              # each stack's System dependencies menu page, as the browser gets it
for st in svc.stacks():
    r = client.get(f"/stacks/{st.id}/menu/stack-install-{st.id}--system-dependencies")
    panels[st.id] = [r.status_code, r.get_data(as_text=True)]
r = client.get("/stacks/controller/menu/controller-system-deps")      # Install › Dependencies
panels["controller"] = [r.status_code, r.get_data(as_text=True)]
sections = {}                            # each stack's fold state as the level gets it: (missing, urgent, unmet rows)
for st in svc.stacks():
    try:
        sec = svc.dependency_section(st.id)
        sections[st.id] = [sec["missing"], sec["urgent"], sum(1 for d in sec["deps"] if not d["satisfied"])]
    except Exception as e:  # reported per stack, like the gates
        sections[st.id] = f"{type(e).__name__}: {e}"
from lhpc.core import radios
assert radios.save(svc._paths, [radios.Radio("r1", "low", "loraham", "433")]) == []
svc = DemoService()                      # a fresh one: the requests above left their own state
pill = DemoService().security_pill()
svc._d("kiss").update(installed=True, built=True, running=True)
ports = [[r["sid"], r["owner_unknown"], r["foreign"]] for r in svc.dashboard_webservers()
         if r["kind"] == "port" and r["live_scope"] in ("loopback", "exposed")]
print(json.dumps({"modules": modules, "pairs": pairs, "offenders": offenders, "gates": gates, "panels": panels,
                  "sections": sections, "ports": ports, "pill": pill},
                 default=str))
'''


@pytest.fixture(scope="module")
def scan(tmp_path_factory):
    # Module scope runs before the function-scoped runtime-root/HOME isolation of tests/conftest.py, so the child gets
    # its own runtime root, HOME and TMPDIR here (never the worker's home, never a live deployment's root).
    tmp = tmp_path_factory.mktemp("demo_overrides")
    for d in ("fw", "root", "home", "tmp"):
        (tmp / d).mkdir()
    env = {**os.environ, "PYTHONPATH": f"{REPO}{os.pathsep}{REPO / 'demo'}",
           "LHPC_FW_PATH_PREFIX": str(tmp / "fw"), "LHPC_SYSTEM_PROVIDER": "lhpc_demo.provider:build",
           "LHPC_RUNTIME_ROOT": str(tmp / "root"), "HOME": str(tmp / "home"), "TMPDIR": str(tmp / "tmp")}
    r = subprocess.run([sys.executable, "-B", "-c", _CHILD], env=env, cwd=tmp, capture_output=True, text=True, check=False,
                       timeout=120)
    assert r.returncode == 0, f"demo scan child failed (rc {r.returncode}):\n{r.stderr[-3000:]}"
    lines = r.stdout.strip().splitlines()
    assert lines, f"demo scan child printed no JSON:\n{r.stderr[-3000:]}"
    return json.loads(lines[-1])


def test_every_demo_override_takes_the_parent_parameters(scan):
    on_disk = {"lhpc_demo" if p.stem == "__init__" else f"lhpc_demo.{p.stem}" for p in DEMO_PKG.glob("*.py")}
    assert set(scan["modules"]) == on_disk                       # every demo module was imported and scanned
    assert ["lhpc_demo.service.DemoService.system_deps",
            "lhpc.core.service_deps.DepsGatesMixin.system_deps"] in scan["pairs"]
    assert ["lhpc_demo.service.DemoService.dependency_section",
            "lhpc.core.service_maintenance.MaintenanceOpsMixin.dependency_section"] in scan["pairs"]
    assert scan["offenders"] == []


def test_the_demo_blocks_no_install_through_the_real_gate(scan):
    assert scan["gates"], "the demo offers no stack"
    assert {sid: block for sid, block in scan["gates"].items() if block != []} == {}


def test_the_demo_stack_panels_read_satisfied(scan):
    badges = []
    for sid, (status, body) in scan["panels"].items():
        if sid == "controller":
            continue
        assert status == 200, sid
        doc = htmlq.parse(body)
        panel = doc.by_id(f"stack-install-{sid}--system-dependencies")
        badges += [(sid, b.text) for b in doc.within(panel).find("span", class_="badge")]
    assert badges, "no demo stack shows a dependency row"
    assert [b for b in badges if b[1] not in ("satisfied", "GUI-only — opt-in")] == []


def test_the_demo_dependency_folds_count_their_rows_and_none_is_urgent(scan):
    # every demo stack's section counts its satisfied rows (a fold of an installed stack), none is urgent
    assert {sid: v for sid, v in scan["sections"].items() if v[0] != v[2] or v[1]} == {}
    status, body = scan["panels"]["controller"]
    assert status == 200
    doc = htmlq.parse(body)
    level = doc.within(doc.by_id("controller-system-deps"))
    folds = level.find("details", class_="dep-fold")
    assert folds and not [f for f in folds if f.has_attr("open")]
    assert not level.find("span", class_="badge-failed")
    for f in folds:                                  # each fold's count is its rows' (the demo's GUI-only ones)
        fold = doc.within(f)
        unmet = sum(1 for li in fold.find("li")
                    if fold.within(li).find("span", class_="badge")[0].text != "satisfied")
        summary = fold.within(fold.find("summary")[0]).find("span", class_="badge")[0].text
        assert summary == (f"{unmet} not satisfied" if unmet else "all satisfied ✓"), summary


def test_a_running_demo_stacks_port_is_its_own(scan):
    assert "kiss" in [sid for sid, _unknown, _foreign in scan["ports"]]
    assert [p for p in scan["ports"] if p[1] or p[2]] == []


def test_a_fresh_demos_webserver_box_is_green(scan):
    assert (scan["pill"]["level"], scan["pill"]["hints"]) == ("ok", [])


_SHIM_CHILD = r'''
import socket, sys
real = socket.inet_pton
socket.has_ipv6 = False                          # as in the browser's Python
from lhpc_demo import shims
shims.install()
assert socket.inet_pton is not real
for text in sys.argv[1:]:
    answers = []
    for pton in (real, socket.inet_pton):
        try:
            answers.append(pton(socket.AF_INET6, text))
        except OSError:
            answers.append("refused")
    assert answers[0] == answers[1], (text, answers)
assert socket.inet_pton(socket.AF_INET, "192.0.2.1") == real(socket.AF_INET, "192.0.2.1")
'''


def test_the_browsers_ipv6_shim_reads_and_refuses_what_the_real_function_does():
    r = subprocess.run([sys.executable, "-B", "-c", _SHIM_CHILD, "::", "2001:db8::1", "::xyz", "fe80::1%wlan0", ""],
                       capture_output=True, text=True, timeout=60, cwd=REPO / "demo")
    assert r.returncode == 0, r.stderr


_ACCOUNT_CHILD = r'''
import os, sys
sys.modules["pwd"] = None                        # as in the browser's Python: the import fails, and no geteuid
del os.geteuid
from lhpc_demo import shims
shims.install()
from lhpc.core import radio_start, usb_flow
assert usb_flow._account_ok(radio_start._account())
'''


def test_the_demo_without_the_account_database_still_names_an_account_for_the_usb_setup():
    """With a USB radio in the list the hardware and daemon pages offer the USB setup for this account."""
    r = subprocess.run([sys.executable, "-B", "-c", _ACCOUNT_CHILD], capture_output=True, text=True, timeout=60,
                       cwd=REPO / "demo", env={**os.environ, "PYTHONPATH": str(REPO)})
    assert r.returncode == 0, r.stderr
