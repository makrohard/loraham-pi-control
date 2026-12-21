"""Canonical updater units + the byte-exact integrity proof (lhpc.core.updater_units)."""

from pathlib import Path

import pytest

from lhpc.core import updater_units as U

import repo_paths

REPO = repo_paths.REPO
ROOT = "/home/op/loraham-pi-control"
CO, VENV = f"{ROOT}/src/loraham-pi-control", f"{ROOT}/venv/lhpc"


def _install(tmp_path, **units) -> Path:
    ud = tmp_path / ".config" / "systemd" / "user"
    ud.mkdir(parents=True)
    for name, text in units.items():
        (ud / name).write_text(text)
    return ud


# --- render / template parity ----------------------------------------------------------------

@pytest.mark.parametrize("kind,fname", [
    (U.WEB_UNIT, "lhpc-web.service"),
    (U.HELPER_UNIT, "lhpc-selfupdate.service"),
    (U.PATH_UNIT, "lhpc-selfupdate.path"),
    (U.NGINX_UNIT, "lhpc-nginx.service"),
    (U.RESTART_UNIT, "lhpc-nginx-restart.service"),
    (U.RESTART_PATH_UNIT, "lhpc-nginx-restart.path"),
    (U.BOOT_RESTORE_UNIT, "lhpc-boot-restore.service"),
    (U.UNIT_REPAIR_UNIT, "lhpc-unit-repair.service"),
])
def test_deploy_templates_are_exact_renders(kind, fname):
    r = "%h/loraham-pi-control"
    expected = U.render(kind, r, f"{r}/src/loraham-pi-control", f"{r}/venv/lhpc")
    assert (REPO / "deploy" / fname).read_text() == expected


def test_boot_restore_unit_canon():
    # The restore driver's stacks live in the unit's cgroup: KillMode=process +
    # RemainAfterExit=yes are load-bearing (control-group mode would slaughter every restored
    # stack on a later stop/restart/timeout). The sandbox is the _WEB posture: bus-blind and
    # WITHOUT MemoryDenyWriteExecute (QEMU maps W+X). Deployment identity travels in the unit.
    boot = U.render(U.BOOT_RESTORE_UNIT, ROOT, CO, VENV)
    assert "Type=oneshot" in boot
    assert "RemainAfterExit=yes" in boot
    assert "KillMode=process" in boot
    assert "TimeoutStartSec=1800" in boot
    assert "WantedBy=default.target" in boot
    assert f"Environment=LHPC_RUNTIME_ROOT={ROOT}" in boot
    assert f"WorkingDirectory={CO}" in boot
    assert f"ExecStart={VENV}/bin/lhpc autostart --run-service" in boot
    assert f"ConditionPathExists=!{ROOT}/.lhpc-uninstalling" in boot
    # assert on the DIRECTIVE — the template carries an explanatory comment naming it
    assert not [ln for ln in boot.splitlines() if ln.startswith("MemoryDenyWriteExecute")]    # rule-10: absence over a namespace; no value is compared by its prefix
    inaccessible = [ln for ln in boot.splitlines() if ln.startswith("InaccessiblePaths=")]
    assert inaccessible == ["InaccessiblePaths=%t/bus %t/systemd/private"]


def test_overwrite_variant_is_gone():
    assert not (REPO / "deploy" / "lhpc-selfupdate-overwrite.service").exists()


def test_render_unknown_kind_raises():
    with pytest.raises(ValueError):
        U.render("bogus.service", ROOT, CO, VENV)


def test_web_unit_allows_sd_notify_status_but_stays_type_simple():
    # The console pushes its reachable URL as the unit's Status: line. NotifyAccess=main is what
    # makes systemd accept it; Type MUST stay `simple` so there is no readiness handshake that a
    # missed/late notification could fail. The helper has no status to report.
    web = U.render(U.WEB_UNIT, ROOT, CO, VENV)
    assert "NotifyAccess=main" in web and "Type=simple" in web
    assert "Type=notify" not in web
    # the notify socket must NOT be walled off: assert on the DIRECTIVE, not the whole file
    # (a comment mentioning the path would otherwise satisfy a naive `not in web`).
    inaccessible = [ln for ln in web.splitlines() if ln.startswith("InaccessiblePaths=")]
    assert inaccessible == ["InaccessiblePaths=%t/bus %t/systemd/private"]
    assert all("notify" not in ln for ln in inaccessible)
    assert "AF_UNIX" in web                                   # the datagram needs it
    assert "NotifyAccess" not in U.render(U.HELPER_UNIT, ROOT, CO, VENV)


def test_web_and_helper_carry_the_bus_block_and_sandbox():
    web = U.render(U.WEB_UNIT, ROOT, CO, VENV)
    helper = U.render(U.HELPER_UNIT, ROOT, CO, VENV)
    for t in (web, helper):
        assert "InaccessiblePaths=%t/bus %t/systemd/private" in t
        assert "ProtectHome=read-only" in t and "ProtectSystem=strict" in t
    # Both grant only the runtime root and /tmp (the dead optional -%h/.meshcore_nm entry is gone).
    #
    # Sideband is NOT granted %h/.kivy: KIVY_HOME redirects its state into
    # {root}/state/sideband/kivy, which is already writable. Granting it here would
    # change the unit bytes and strand every installed box — see
    # tests/host/test_unit_templates_frozen.py.
    assert f"ReadWritePaths={ROOT} /tmp" in web
    assert f"ReadWritePaths={ROOT} /tmp" in helper
    assert "%h/.meshcore_nm" not in web + helper and "%h/.kivy" not in helper
    assert "%h/.kivy" not in web
    # helper: no QEMU -> W^X; no systemctl; declarative restart; refuse manual start
    assert "MemoryDenyWriteExecute=true" in helper
    assert "RefuseManualStart=yes" in helper
    for d in ("Conflicts=lhpc-web.service", "After=lhpc-web.service",
              "OnSuccess=lhpc-web.service", "OnFailure=lhpc-unit-repair.service lhpc-web.service"):
        assert d in helper.splitlines()
    for t in (web, helper):        # no systemctl in ANY active directive (comments may mention it)
        assert not any("systemctl" in ln for ln in t.splitlines() if not ln.lstrip().startswith("#"))    # rule-10: skips comment lines; no value is compared
    # web: pulls the watcher up + refuses restart mid-uninstall; keeps QEMU W+X (no MDWE)
    assert "Wants=network-online.target lhpc-selfupdate.path" in web
    assert f"ConditionPathExists=!{ROOT}/.lhpc-uninstalling" in web
    assert not any(ln.startswith("MemoryDenyWriteExecute") for ln in web.splitlines())    # rule-10: absence over a namespace; no value is compared by its prefix


# --- verify() class taxonomy -----------------------------------------------------------------

def _canon(tmp_path):
    return _install(tmp_path, **{k: U.render(k, ROOT, CO, VENV) for k in U.ALL_UNITS})


def test_verify_ok_and_integration_ok(tmp_path):
    ud = _canon(tmp_path)
    for k in U.ALL_UNITS:
        assert U.verify(ud, k, ROOT, CO, VENV) == U.OK
    assert U.integration(ud, ROOT)["status"] == "ok"


def test_verify_missing(tmp_path):
    ud = tmp_path / ".config" / "systemd" / "user"; ud.mkdir(parents=True)
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.MISSING
    assert U.integration(ud, ROOT)["status"] == "incomplete"


def test_verify_modified_ours_service_and_path(tmp_path):
    web = U.render(U.WEB_UNIT, ROOT, CO, VENV) + "\n# operator note\n"
    path = U.render(U.PATH_UNIT, ROOT, CO, VENV) + "\n# note\n"
    ud = _install(tmp_path, **{U.WEB_UNIT: web, U.PATH_UNIT: path,
                               U.HELPER_UNIT: U.render(U.HELPER_UNIT, ROOT, CO, VENV)})
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.MODIFIED_OURS
    assert U.verify(ud, U.PATH_UNIT, ROOT, CO, VENV) == U.MODIFIED_OURS
    assert U.integration(ud, ROOT)["status"] == "incomplete"


def test_verify_foreign_other_root(tmp_path):
    other = "/home/op/other-root"
    web = U.render(U.WEB_UNIT, other, f"{other}/src/loraham-pi-control", f"{other}/venv/lhpc")
    path = U.render(U.PATH_UNIT, other, f"{other}/src/loraham-pi-control", f"{other}/venv/lhpc")
    ud = _install(tmp_path, **{U.WEB_UNIT: web, U.PATH_UNIT: path})
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.FOREIGN
    assert U.verify(ud, U.PATH_UNIT, ROOT, CO, VENV) == U.FOREIGN
    assert U.integration(ud, ROOT)["status"] == "foreign"


def test_verify_ambiguous(tmp_path):
    ud = _install(tmp_path, **{U.WEB_UNIT: "[Service]\nExecStart=/usr/bin/other\n"})
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.AMBIGUOUS


def test_verify_overridden_by_dropin(tmp_path):
    ud = _canon(tmp_path)
    d = ud / f"{U.WEB_UNIT}.d"; d.mkdir()
    (d / "override.conf").write_text("[Service]\nExecStart=\nExecStart=/usr/bin/evil\n")
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.OVERRIDDEN
    assert U.integration(ud, ROOT)["status"] == "overridden"


@pytest.mark.parametrize("where", [
    ".config/systemd/user.control/lhpc-web.service.d/x.conf",   # systemctl --user set-property
    "run/systemd/transient/lhpc-web.service.d/x.conf",          # set-property --runtime
    "run/systemd/user/lhpc-web.service.d/x.conf",
    ".local/share/systemd/user/lhpc-web.service.d/x.conf",
    ".config/systemd/user/service.d/x.conf",                    # every service
    ".config/systemd/user/lhpc-.service.d/x.conf",              # every lhpc-*.service
    ".config/systemd/user.control/lhpc-web.service",            # a fragment that outranks ours
])
def test_an_override_anywhere_systemd_reads_marks_the_unit_overridden(tmp_path, monkeypatch, where):
    ud = _canon(tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    assert U.integration(ud, ROOT)["status"] == "ok"               # precondition: canonical
    f = tmp_path / where
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("[Service]\nProtectHome=no\n")
    assert U.integration(ud, ROOT)["status"] == "overridden"


def test_a_vendor_type_wide_dropin_is_not_an_operator_override(tmp_path, monkeypatch):
    ud = _canon(tmp_path)
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "usr/share"))
    for vendor in ("usr/lib/systemd/user", "usr/share/systemd/user"):   # /usr/lib, $XDG_DATA_DIRS
        f = tmp_path / vendor / "service.d/10-timeout-abort.conf"        # as Fedora ships it
        f.parent.mkdir(parents=True)
        f.write_text("[Service]\nTimeoutStopFailureMode=abort\n")
    assert U.integration(ud, ROOT)["status"] == "ok"
    f = ud / "service.d/10-timeout-abort.conf"                           # the same, by the operator
    f.parent.mkdir()
    f.write_text("[Service]\nTimeoutStopFailureMode=abort\n")
    assert U.integration(ud, ROOT)["status"] == "overridden"


@pytest.mark.parametrize("where", [
    "system:0/lhpc-web.service.d/x.conf",        # /etc/systemd/user (an admin's drop-in)
    "system:1/lhpc-web.service.d/x.conf",        # /run/systemd/user
    "system:0/service.d/x.conf",                 # an admin's type-wide drop-in
    "rt:generator/lhpc-web.service.d/x.conf",
    "rt:generator.early/lhpc-web.service.d/x.conf",
    "rt:generator.late/lhpc-web.service.d/x.conf",
    "rt:generator.early/lhpc-web.service",       # a generated fragment that outranks ours
])
def test_the_system_roots_and_generator_dirs_are_searched(tmp_path, monkeypatch, where):
    """The search reads `_SYSTEM_ROOTS` and the generator dirs (the conftest points both at
    temporary dirs): an operator drop-in there is FOUND, and with nothing there the unit is ok."""
    ud = _canon(tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    for base in (*U._SYSTEM_ROOTS, tmp_path / "run/systemd/generator",
                 tmp_path / "run/systemd/generator.early", tmp_path / "run/systemd/generator.late"):
        base.mkdir(parents=True)                                     # present, but empty
    assert U.integration(ud, ROOT)["status"] == "ok"                 # nothing under them
    kind, _, rest = where.partition(":")
    sub, _, rel = rest.partition("/")
    base = U._SYSTEM_ROOTS[int(sub)] if kind == "system" else tmp_path / "run/systemd" / sub
    f = base / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("[Service]\nProtectHome=no\n")
    assert U.integration(ud, ROOT)["status"] == "overridden"


def test_a_prefix_dropin_overrides_only_the_units_it_matches(tmp_path):
    # systemd applies `lhpc-nginx-.service.d` to lhpc-nginx-restart.service, but not to
    # lhpc-web.service, nor to lhpc-nginx.service (its name has no "lhpc-nginx-" prefix).
    ud = _canon(tmp_path)
    d = ud / "lhpc-nginx-.service.d"
    d.mkdir()
    (d / "x.conf").write_text("[Service]\nExecStart=\n")
    assert U.verify(ud, U.RESTART_UNIT, ROOT, CO, VENV) == U.OVERRIDDEN
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.OK
    assert U.verify(ud, U.NGINX_UNIT, ROOT, CO, VENV) == U.OK


def test_an_empty_dropin_dir_is_not_an_override(tmp_path, monkeypatch):
    # Only a `.conf` inside a drop-in dir changes the unit; an empty dir, or one holding
    # anything else, does not — wherever it is on the search path.
    ud = _canon(tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    for base in (ud, ud.parent / "user.control", tmp_path / "run/systemd/user.control",
                 tmp_path / "run/systemd/user", U._SYSTEM_ROOTS[0]):
        for name in ("lhpc-web.service.d", "lhpc-.service.d", "service.d"):
            (base / name).mkdir(parents=True)
        (base / "service.d" / "README").write_text("not a drop-in\n")
    assert U.integration(ud, ROOT)["status"] == "ok"


@pytest.mark.parametrize("where", [
    "run/systemd/user.control/lhpc-web.service.d/x.conf",   # set-property --runtime
    "run/systemd/user.control/lhpc-.service.d/x.conf",
    "run/systemd/user.control/lhpc-web.service",            # a runtime fragment that outranks ours
])
def test_the_runtime_user_control_dir_is_searched(tmp_path, monkeypatch, where):
    ud = _canon(tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    assert U.integration(ud, ROOT)["status"] == "ok"
    f = tmp_path / where
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("[Service]\nProtectHome=no\n")
    assert U.integration(ud, ROOT)["status"] == "overridden"


def test_verify_unsafe_symlinked_unit(tmp_path):
    ud = tmp_path / ".config" / "systemd" / "user"; ud.mkdir(parents=True)
    (ud / U.WEB_UNIT).symlink_to("/dev/null")            # a mask
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.UNSAFE


def test_verify_unsafe_symlinked_dir(tmp_path):
    real = tmp_path / "real"; real.mkdir()
    ud = tmp_path / ".config" / "systemd" / "user"
    ud.parent.mkdir(parents=True)
    ud.symlink_to(real)
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.UNSAFE


def test_verify_returns_unreadable_for_undecodable_bytes(tmp_path):
    ud = tmp_path / ".config" / "systemd" / "user"
    ud.mkdir(parents=True)
    (ud / U.WEB_UNIT).write_bytes(b"x\xff\n")
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.UNREADABLE
    assert U.integration(ud, ROOT)["per_unit"][U.WEB_UNIT] == U.UNREADABLE


# --- write_set() -----------------------------------------------------------------------------

def test_write_set_writes_missing_and_restores_modified(tmp_path):
    ud = _install(tmp_path, **{U.WEB_UNIT: U.render(U.WEB_UNIT, ROOT, CO, VENV) + "\n# edited\n"})
    actions = dict(U.write_set(ud, ROOT))
    assert actions[U.WEB_UNIT] == "restored" and actions[U.HELPER_UNIT] == "written"
    for k in U.ALL_UNITS:
        assert U.verify(ud, k, ROOT, CO, VENV) == U.OK


def test_write_set_idempotent_on_ok(tmp_path):
    ud = _canon(tmp_path)
    assert all(a == "unchanged" for _, a in U.write_set(ud, ROOT))


@pytest.mark.parametrize("bad", ["foreign", "ambiguous", "overridden"])
def test_write_set_refuses_non_ours(tmp_path, bad):
    ud = tmp_path / ".config" / "systemd" / "user"; ud.mkdir(parents=True)
    if bad == "foreign":
        other = "/home/op/other-root"
        (ud / U.WEB_UNIT).write_text(
            U.render(U.WEB_UNIT, other, f"{other}/src/loraham-pi-control", f"{other}/venv/lhpc"))
    elif bad == "ambiguous":
        (ud / U.WEB_UNIT).write_text("[Service]\nExecStart=/usr/bin/other\n")
    else:  # overridden
        for k in U.ALL_UNITS:
            (ud / k).write_text(U.render(k, ROOT, CO, VENV))
        d = ud / f"{U.HELPER_UNIT}.d"; d.mkdir()
        (d / "x.conf").write_text("[Service]\nExecStart=/bin/evil\n")
    with pytest.raises(ValueError, match="not provably this deployment"):
        U.write_set(ud, ROOT)


# --- %h (systemd home specifier) same-root recognition -----------------------------------------

def _pct_units(tail="loraham-pi-control"):
    web = (f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/{tail}\n"
           f"ExecStart=%h/{tail}/venv/lhpc/bin/lhpc web --host 127.0.0.1 --port 8770\n")
    helper = (f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/{tail}\n"
              f"ExecStart=%h/{tail}/venv/lhpc/bin/lhpc self-update --run-service\n")
    path = f"[Path]\nPathExists=%h/{tail}/state/selfupdate.request\nUnit=lhpc-selfupdate.service\n"
    nginx = (f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/{tail}\n"
             f"ExecStart=/usr/sbin/nginx -c %h/{tail}/config/nginx/lhpc.conf\n")
    restart = (f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/{tail}\n"
               f"ExecStart=%h/{tail}/venv/lhpc/bin/lhpc webserver --run-restart-service\n")
    restart_path = (f"[Path]\nPathExists=%h/{tail}/state/nginx-restart.request\n"
                    f"Unit=lhpc-nginx-restart.service\n")
    boot = (f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/{tail}\n"
            f"ExecStart=%h/{tail}/venv/lhpc/bin/lhpc autostart --run-service\n")
    repair = (f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/{tail}\n"
              f"ExecStart=%h/{tail}/venv/lhpc/bin/lhpc _units-repair --root %h/{tail}\n")
    return {U.WEB_UNIT: web, U.HELPER_UNIT: helper, U.PATH_UNIT: path, U.NGINX_UNIT: nginx,
            U.RESTART_UNIT: restart, U.RESTART_PATH_UNIT: restart_path,
            U.BOOT_RESTORE_UNIT: boot, U.UNIT_REPAIR_UNIT: repair}


def test_verify_pct_h_same_root_is_modified_ours(tmp_path):
    import os
    home = os.path.expanduser("~"); root = f"{home}/loraham-pi-control"
    _, co, venv = U.deployment_paths(root)
    ud = _install(tmp_path, **_pct_units())
    assert len(U.ALL_UNITS) == 8                                      # the canonical units
    for k in U.ALL_UNITS:
        assert U.verify(ud, k, root, co, venv) == U.MODIFIED_OURS, k


def test_verify_pct_h_different_root_is_foreign(tmp_path):
    import os
    home = os.path.expanduser("~"); root = f"{home}/loraham-pi-control"
    _, co, venv = U.deployment_paths(root)
    # %h/other-root expands to a DIFFERENT dir under the same home -> foreign
    ud = _install(tmp_path, **{U.WEB_UNIT: _pct_units("other-root")[U.WEB_UNIT],
                               U.PATH_UNIT: _pct_units("other-root")[U.PATH_UNIT]})
    assert U.verify(ud, U.WEB_UNIT, root, co, venv) == U.FOREIGN
    assert U.verify(ud, U.PATH_UNIT, root, co, venv) == U.FOREIGN


def test_integration_legacy_pct_h_no_path_is_incomplete_and_fixable(tmp_path):
    import os
    home = os.path.expanduser("~"); root = f"{home}/loraham-pi-control"
    u = _pct_units()
    ud = _install(tmp_path, **{U.WEB_UNIT: u[U.WEB_UNIT], U.HELPER_UNIT: u[U.HELPER_UNIT]})  # no .path
    integ = U.integration(ud, root)
    assert integ["status"] == "incomplete"
    assert all(v in (U.OK, U.MISSING, U.MODIFIED_OURS) for v in integ["per_unit"].values())


def test_write_set_overwrites_pct_h_modified_ours(tmp_path):
    import os
    home = os.path.expanduser("~"); root = f"{home}/loraham-pi-control"
    _, co, venv = U.deployment_paths(root)
    ud = _install(tmp_path, **{U.WEB_UNIT: _pct_units()[U.WEB_UNIT]})
    actions = dict(U.write_set(ud, root))
    assert actions[U.WEB_UNIT] == "restored"                 # %h modified_ours -> overwritten
    assert U.verify(ud, U.WEB_UNIT, root, co, venv) == U.OK  # now canonical literal


# --- nginx front-end unit --------------------------------------------------------------------

def test_nginx_unit_shape():
    n = U.render(U.NGINX_UNIT, ROOT, CO, VENV)
    assert f"Environment=LHPC_RUNTIME_ROOT={ROOT}" in n
    assert f"ExecStart=/usr/sbin/nginx -c {ROOT}/config/nginx/lhpc.conf" in n
    assert f"ExecReload=/usr/sbin/nginx -s reload -c {ROOT}/config/nginx/lhpc.conf" in n
    assert f"ConditionPathExists={ROOT}/config/nginx/lhpc.conf" in n     # no config -> no start
    assert "ProtectHome=read-only" in n and "ProtectSystem=strict" in n
    # no systemctl in any ACTIVE directive (declarative reloads use `nginx -s reload`)
    assert not any("systemctl" in ln for ln in n.splitlines() if not ln.lstrip().startswith("#"))    # rule-10: skips comment lines; no value is compared


def test_nginx_classify_ours_vs_foreign(tmp_path):
    import os
    home = os.path.expanduser("~"); root = f"{home}/loraham-pi-control"
    _, co, venv = U.deployment_paths(root)
    ours = "[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/loraham-pi-control\nExecStart=/usr/sbin/nginx\n"
    foreign = "[Service]\nEnvironment=LHPC_RUNTIME_ROOT=%h/other-root\nExecStart=/usr/sbin/nginx\n"
    ud = _install(tmp_path, **{U.NGINX_UNIT: ours})
    assert U.verify(ud, U.NGINX_UNIT, root, co, venv) == U.MODIFIED_OURS
    ud2 = _install(tmp_path / "b", **{U.NGINX_UNIT: foreign})
    assert U.verify(ud2, U.NGINX_UNIT, root, co, venv) == U.FOREIGN


# --- nginx-restart escape hatch units ---------------------------------------------------------

def test_restart_agent_is_declarative_and_sandboxed():
    # The restart agent must perform the restart via unit RELATIONSHIPS (Conflicts= stops nginx,
    # OnSuccess/OnFailure start a fresh one) — never systemctl — and stays bus-blind + rate-limited.
    t = U.render(U.RESTART_UNIT, "/r", "/c", "/v")
    assert "Conflicts=lhpc-nginx.service" in t
    assert "OnSuccess=lhpc-nginx.service" in t and "OnFailure=lhpc-nginx.service" in t
    assert "RefuseManualStart=yes" in t
    assert "ConditionPathExists=/r/state/nginx-restart.request" in t
    assert "StartLimitBurst=3" in t and "StartLimitIntervalSec=60" in t
    assert "InaccessiblePaths=%t/bus %t/systemd/private" in t     # the agent needs no bus either
    assert "ExecStart=/v/bin/lhpc webserver --run-restart-service" in t
    # no systemctl in ANY active directive (comments may mention it) — same rule as the helper
    assert not any("systemctl" in ln for ln in t.splitlines() if not ln.lstrip().startswith("#"))    # rule-10: skips comment lines; no value is compared


def test_restart_path_unit_watches_the_request_and_documents_startup_recovery():
    t = U.render(U.RESTART_PATH_UNIT, "/r", "/c", "/v")
    assert "PathExists=/r/state/nginx-restart.request" in t
    assert "Unit=lhpc-nginx-restart.service" in t
    assert "startup-recovery" in t                                 # the chosen-on-purpose semantics
    assert "WantedBy=default.target" in t


def test_web_unit_pulls_up_the_restart_watcher():
    t = U.render(U.WEB_UNIT, "/r", "/c", "/v")
    assert "lhpc-nginx-restart.path" in t                          # Wants= pull-up


def test_verify_and_integration_cover_the_restart_units(tmp_path):
    # Canonical -> OK for both; a missing restart unit degrades integration to `incomplete`;
    # a drop-in on the agent -> `overridden` (same contract as every other managed unit).
    ud = _canon(tmp_path)                                          # all six canonical
    assert U.verify(ud, U.RESTART_UNIT, ROOT, CO, VENV) == U.OK
    assert U.verify(ud, U.RESTART_PATH_UNIT, ROOT, CO, VENV) == U.OK
    assert U.integration(ud, ROOT)["status"] == "ok"
    (ud / U.RESTART_PATH_UNIT).unlink()
    assert U.integration(ud, ROOT)["status"] == "incomplete"
    (ud / U.RESTART_PATH_UNIT).write_text(U.render(U.RESTART_PATH_UNIT, ROOT, CO, VENV))
    dropin = ud / f"{U.RESTART_UNIT}.d"; dropin.mkdir()
    (dropin / "evil.conf").write_text("[Service]\nExecStart=\n")
    assert U.verify(ud, U.RESTART_UNIT, ROOT, CO, VENV) == U.OVERRIDDEN
    assert U.integration(ud, ROOT)["status"] == "overridden"


# --- the other releases' units (the unit migration: `compatible`) ------------------------------

# The units 0.14.7 changed (it dropped ProtectKernelModules=); the two .path units did not change.
_SERVICES = {U.WEB_UNIT, U.HELPER_UNIT, U.NGINX_UNIT, U.RESTART_UNIT, U.BOOT_RESTORE_UNIT}


def _next_set(root, co, venv):
    """The unit set as another release installs it: each unit's first released variant, the rest current."""
    return {k: U.render_compatible(k, root, co, venv) or U.render(k, root, co, venv) for k in U.ALL_UNITS}


@pytest.mark.parametrize("root", [
    ROOT,                                    # install.sh's default target, $HOME/loraham-pi-control
    "/srv/lhpc",                             # a custom --target outside $HOME
    "/tmp",                                  # a root that is also other text in the unit
])
def test_the_other_releases_units_read_compatible_for_any_root(tmp_path, root):
    co, venv = f"{root}/src/loraham-pi-control", f"{root}/venv/lhpc"
    ud = _install(tmp_path, **_next_set(root, co, venv))
    assert {k: U.verify(ud, k, root, co, venv) for k in U.ALL_UNITS} == {
        k: (U.COMPATIBLE if k in _SERVICES else U.OK) for k in U.ALL_UNITS}
    assert U.integration(ud, root)["status"] == "compatible"


_PKM = "ProtectKernelModules=true\n"
_PCG = "ProtectControlGroups=true\n"


def _with_pkm(root):
    """The unit set as 0.13.0..0.14.6 installed it: each unit's public render with
    `ProtectKernelModules=true` back after `ProtectControlGroups=true` (0.14.7 dropped it:
    Ubuntu 26.04 refuses it in a user unit), the helper starting only the console. The unit refresh
    came later: this version's."""
    units = {k: U.render(k, *U.deployment_paths(root)) for k in U.ALL_UNITS}
    units[U.HELPER_UNIT] = _helper_up_to_0_16_15(root)
    return {k: text if k == U.UNIT_REPAIR_UNIT else text.replace(_PCG, _PCG + _PKM) for k, text in units.items()}


def _helper_up_to_0_16_15(root):
    """Its failure line and the two comment lines above that are the whole difference."""
    lines = U.render(U.HELPER_UNIT, *U.deployment_paths(root)).splitlines(keepends=True)
    at = lines.index("OnFailure=lhpc-unit-repair.service lhpc-web.service\n")
    return "".join(lines[:at - 2] + ["OnFailure=lhpc-web.service\n"] + lines[at + 1:])


def test_a_box_updated_from_0_16_15_restores_at_boot_and_needs_the_repair_once(tmp_path):
    """Its helper reads as another release's and the unit refresh is missing; the web unit and boot restore's own
    are unchanged, so a reboot before the repair brings the stacks back."""
    units = {k: U.render(k, ROOT, CO, VENV) for k in U.ALL_UNITS if k != U.UNIT_REPAIR_UNIT}
    units[U.HELPER_UNIT] = _helper_up_to_0_16_15(ROOT)
    ud = _install(tmp_path, **units)
    integ = U.integration(ud, ROOT)
    assert {k: v for k, v in integ["per_unit"].items() if v != U.OK} == {
        U.HELPER_UNIT: U.COMPATIBLE, U.UNIT_REPAIR_UNIT: U.MISSING}
    assert U.boot_restore_runs(integ["per_unit"][U.WEB_UNIT])
    assert U.update_refusal(integ).split("`")[1] == "lhpc self-update --repair-integration"
    U.write_set(ud, ROOT)
    assert U.integration(ud, ROOT)["status"] == "ok"


def _directives(kind):
    return [ln for ln in U.render(kind, ROOT, CO, VENV).splitlines() if ln and ln[0] not in "#["]


def test_the_unit_refresh_is_the_helpers_sandbox_with_the_unit_folder_and_the_bus():
    """Started for a failed helper only, before the console, while the update's record is there, for 120 s at most."""
    assert _directives(U.UNIT_REPAIR_UNIT) == [
        "Description=LoRaHAM Pi Control unit refresh after a self-update",
        f"Documentation=file://{CO}/docs/deployment.md",
        "RefuseManualStart=yes", "Before=lhpc-web.service",
        f"ConditionPathExists={ROOT}/state/selfupdate.incomplete",
        "Type=oneshot", f"Environment=LHPC_RUNTIME_ROOT={ROOT}", f"WorkingDirectory={CO}",
        f"ExecStart={VENV}/bin/lhpc _units-repair --root {ROOT}", "TimeoutStartSec=120", "TimeoutStopSec=10",
        f"StandardOutput=append:{ROOT}/logs/lhpc-selfupdate.log",
        f"StandardError=append:{ROOT}/logs/lhpc-selfupdate.log", "SyslogIdentifier=lhpc-unit-repair",
        "NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=read-only",
        f"ReadWritePaths={ROOT} /tmp %h/.config/systemd/user", "PrivateTmp=false", "ProtectControlGroups=true",
        "ProtectKernelTunables=true", "RestrictAddressFamilies=AF_UNIX", "RestrictNamespaces=true",
        "LockPersonality=true", "MemoryDenyWriteExecute=true", "SystemCallArchitectures=native"]
    helper = _directives(U.HELPER_UNIT)
    assert [ln for ln in helper if "lhpc-unit-repair" in ln] == ["OnFailure=lhpc-unit-repair.service lhpc-web.service"]


def test_only_the_unit_refresh_and_nginx_reach_the_user_bus():
    """docs/deployment.md names these two as the ways out of the console's sandbox."""
    services = [k for k in U.ALL_UNITS if k.endswith(".service")]
    blocked = [k for k in services if "InaccessiblePaths=%t/bus %t/systemd/private" in _directives(k)]
    assert set(services) - set(blocked) == {U.UNIT_REPAIR_UNIT, U.NGINX_UNIT}


@pytest.mark.parametrize("root", [ROOT, "/srv/lhpc", "/tmp"])
def test_the_previous_releases_units_with_protectkernelmodules_read_compatible_for_any_root(tmp_path, root):
    paths = U.deployment_paths(root)
    units = _with_pkm(root)
    changed = {k for k in U.ALL_UNITS if units[k] != U.render(k, *paths)}
    assert changed == _SERVICES
    assert all(units[k].count(_PKM) == 1 for k in changed)            # the one line, once
    ud = _install(tmp_path, **units)
    assert {k: U.verify(ud, k, *paths) for k in U.ALL_UNITS} == {
        k: (U.COMPATIBLE if k in changed else U.OK) for k in U.ALL_UNITS}
    integ = U.integration(ud, root)
    assert integ["status"] == "compatible"
    assert "lhpc self-update --repair-integration" in U.update_refusal(integ)
    # control: this version's units hold no such line and read ok
    ud = _install(tmp_path / "now", **{k: U.render(k, *paths).replace(_PKM, "") for k in U.ALL_UNITS})
    assert U.integration(ud, root)["status"] == "ok"


def test_the_0_12_and_the_0_14_6_units_read_compatible_side_by_side(tmp_path):
    units = {k: U.render(k, ROOT, CO, VENV) for k in U.ALL_UNITS}
    units[U.WEB_UNIT] = U.render_compatible(U.WEB_UNIT, ROOT, CO, VENV)
    units[U.NGINX_UNIT] = _with_pkm(ROOT)[U.NGINX_UNIT]
    ud = _install(tmp_path, **units)
    assert [U.verify(ud, k, ROOT, CO, VENV) for k in (U.WEB_UNIT, U.NGINX_UNIT)] == [U.COMPATIBLE] * 2
    assert U.integration(ud, ROOT)["status"] == "compatible"


def test_a_changed_compatible_unit_is_modified_ours_and_a_dropin_still_overrides(tmp_path):
    ud = _install(tmp_path, **{U.WEB_UNIT: U.render_compatible(U.WEB_UNIT, ROOT, CO, VENV) + "# x\n"})
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.MODIFIED_OURS
    (ud / U.WEB_UNIT).write_text(U.render_compatible(U.WEB_UNIT, ROOT, CO, VENV))
    d = ud / f"{U.WEB_UNIT}.d"; d.mkdir()
    (d / "override.conf").write_text("[Service]\nExecStart=\nExecStart=/usr/bin/evil\n")
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.OVERRIDDEN


def test_a_broken_next_render_never_raises_in_verify(tmp_path, monkeypatch):
    ud = _install(tmp_path, **{U.WEB_UNIT: U.render_compatible(U.WEB_UNIT, ROOT, CO, VENV)})
    # Stubs the collaborator, the next template table: its web entry cannot be formatted.
    monkeypatch.setitem(U._COMPATIBLE_TEMPLATES, U.WEB_UNIT, ((U.RELEASED, "{no_such_field}"),))
    assert U.verify(ud, U.WEB_UNIT, ROOT, CO, VENV) == U.MODIFIED_OURS


def test_write_set_rewrites_a_compatible_set_to_this_versions_units(tmp_path):
    ud = _install(tmp_path, **_next_set(ROOT, CO, VENV))
    actions = dict(U.write_set(ud, ROOT))
    assert {k for k, a in actions.items() if a == "restored"} == _SERVICES
    assert U.integration(ud, ROOT)["status"] == "ok"


@pytest.mark.parametrize("k", [1, 2, 3])
def test_a_repair_interrupted_after_any_unit_leaves_a_set_that_restores_and_completes(
        tmp_path, monkeypatch, k):
    # The forward write: the repair replaces the units one at a time (atomic per unit). A failure on
    # the k-th replacement leaves the earlier units current and the rest the previous release's:
    # every unit still reads ok or compatible (boot restore runs), and a rerun completes the set.
    ud = _install(tmp_path, **_next_set(ROOT, CO, VENV))
    real, calls = U.os.replace, []

    def replace(src, dst):            # fails exactly the k-th unit replacement
        calls.append(dst)
        if len(calls) == k:
            raise OSError("injected")
        return real(src, dst)
    monkeypatch.setattr(U.os, "replace", replace)
    with pytest.raises(OSError, match="injected"):
        U.write_set(ud, ROOT)
    monkeypatch.setattr(U.os, "replace", real)
    changed = [u for u in U.ALL_UNITS if u in _SERVICES]
    assert [Path(d).name for d in calls] == changed[:k]          # the branch under test ran
    verdicts = {u: U.verify(ud, u, ROOT, CO, VENV) for u in changed}
    assert verdicts == {u: (U.OK if i < k - 1 else U.COMPATIBLE) for i, u in enumerate(changed)}
    assert U.integration(ud, ROOT)["status"] == "compatible"
    U.write_set(ud, ROOT)
    assert U.integration(ud, ROOT)["status"] == "ok"


@pytest.mark.parametrize("status, units, refused", [
    ("compatible", (U.COMPATIBLE, U.OK), True),
    ("incomplete", (U.COMPATIBLE, U.MISSING), True),       # beside a missing or changed unit too
    ("incomplete", (U.COMPATIBLE, U.MODIFIED_OURS), True),
    ("ok", (U.OK, U.OK), False), ("incomplete", (U.OK, U.MISSING), False), (None, (), False)])
def test_an_update_refuses_to_start_from_another_releases_units(status, units, refused):
    why = U.update_refusal({"status": status, "per_unit": dict(zip(("a", "b"), units))})
    assert (why is not None) is refused
    assert not refused or "lhpc self-update --repair-integration" in why


def test_verify_file_reads_one_file_as_verify_does(tmp_path):
    f = tmp_path / "lhpc-web.service.uninstall-staged"
    f.write_text(U.render_compatible(U.WEB_UNIT, ROOT, CO, VENV))
    assert U.verify_file(f, U.WEB_UNIT, ROOT) == U.COMPATIBLE
    f.write_text(U.render(U.WEB_UNIT, ROOT, CO, VENV))
    assert U.verify_file(f, U.WEB_UNIT, ROOT) == U.OK
    f.write_text(U.render(U.WEB_UNIT, ROOT, CO, VENV) + "# x\n")
    assert U.verify_file(f, U.WEB_UNIT, ROOT) == U.MODIFIED_OURS
    link = tmp_path / "link.service"
    link.symlink_to(f)
    assert U.verify_file(link, U.WEB_UNIT, ROOT) == U.UNSAFE
    assert U.verify_file(tmp_path / "absent", U.WEB_UNIT, ROOT) == U.MISSING


def test_the_module_cli_verifies_a_compatible_unit_file(tmp_path, capsys):
    f = tmp_path / "u"
    f.write_text(U.render_compatible(U.NGINX_UNIT, ROOT, CO, VENV))
    capsys.readouterr()
    assert U._main(["x", "verify-file", U.NGINX_UNIT, str(f), ROOT]) == 0
    assert capsys.readouterr().out == "compatible\n"
