"""5.2 — supported local web deployment: loopback-only serving + a hardened, NON-installed
user systemd unit template. lhpc never installs/enables/starts it (static checks only)."""

import os

import pytest

from lhpc.adapters.web.app import run_server

import repo_paths

_ROOT = repo_paths.REPO
_UNIT = _ROOT / "deploy" / "lhpc-web.service"


def test_unit_template_exists():
    assert _UNIT.is_file()


def test_unit_serves_unix_socket_no_tcp_bind():
    # Productive topology: the managed web unit serves the protected Unix socket (behind nginx),
    # exposing NO TCP listener at all (strictly stronger than the former loopback-TCP bind).
    t = _UNIT.read_text()
    assert "lhpc web --socket" in t
    assert "--host" not in t and "--port" not in t
    assert "0.0.0.0" not in t


def test_unit_has_bounded_restart_and_journald():
    t = _UNIT.read_text()
    assert "Restart=on-failure" in t and "StartLimitBurst=" in t and "RestartSec=" in t
    # The controller logs to an on-disk file (read by the GUI controller-logs page) — the box's
    # user journal is not reliably populated.
    assert "StandardOutput=append:%h/loraham-pi-control/logs/lhpc-web.log" in t
    assert "StandardError=append:%h/loraham-pi-control/logs/lhpc-web.log" in t


def _active_directives(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def test_no_user_unit_holds_protectkernelmodules():
    # Ubuntu 26.04 refuses ProtectKernelModules= in a user unit (218/CAPABILITIES: its AppArmor
    # restricts unprivileged user namespaces), and in a user manager it guards nothing (no
    # CAP_SYS_MODULE there). 0.14.7 dropped it from every unit; neither a render nor a deploy/ copy
    # may bring it back.
    from lhpc.core import updater_units as U
    paths = U.deployment_paths("%h/loraham-pi-control")
    for kind in U.ALL_UNITS:
        for text in (U.render(kind, *paths), (_ROOT / "deploy" / kind).read_text()):
            keys = {d.split("=", 1)[0] for d in _active_directives(text)}
            assert "ProtectKernelModules" not in keys, kind
            assert kind.endswith(".path") or "NoNewPrivileges" in keys, kind


def test_unit_has_least_privilege_hardening():
    active = _active_directives(_UNIT.read_text())
    for directive in ("NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=read-only",
                      "RestrictNamespaces=true", "PrivateTmp=false"):
        assert directive in active, directive
    assert "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK AF_BLUETOOTH" in active
    # Writable areas: the runtime root and /tmp ONLY — never broad $HOME or /var.
    rw = [ln for ln in active if ln.startswith("ReadWritePaths=")]
    assert len(rw) == 1 and "%h/loraham-pi-control" in rw[0] and "/tmp" in rw[0]
    assert "%h/.meshcore_nm" not in rw[0]
    assert "/var" not in rw[0] and "%h " not in rw[0] and not rw[0].rstrip().endswith("%h")


def test_unit_redirects_tool_caches_into_runtime_root():
    # Build-tool caches point INTO the runtime root, never ~/.platformio / ~/.espressif / ~/.cache.
    active = _active_directives(_UNIT.read_text())
    envs = {ln.split("=", 2)[1]: ln.split("=", 2)[2]
            for ln in active if ln.startswith("Environment=") and ln.count("=") >= 2}
    for var in ("PLATFORMIO_CORE_DIR", "IDF_TOOLS_PATH", "XDG_CACHE_HOME", "PIP_CACHE_DIR"):
        assert var in envs, var
        assert envs[var] == "%h/loraham-pi-control/build/tool-cache/" + {
            "PLATFORMIO_CORE_DIR": "platformio", "IDF_TOOLS_PATH": "espressif",
            "XDG_CACHE_HOME": "cache", "PIP_CACHE_DIR": "pip"}[var], (var, envs[var])
    # No ACTIVE directive points at an unrelated user-home cache (comments may name them).
    assert not any(p in ln for ln in active for p in ("/.platformio", "/.espressif", "/.cache"))


def test_unit_address_families_cover_stack_children():
    """Stack processes run as children of the web service and inherit its sandbox. meshtasticd
    autodetects its node MAC from the Pi's Bluetooth adapter (AF_BLUETOOTH HCI socket) — without
    it, it aborts with 'Blank MAC Address' and its API port (4403) never opens (live finding).
    AF_NETLINK covers interface enumeration (getifaddrs) used by common tooling."""
    rw = next(ln for ln in _active_directives(_UNIT.read_text())
              if ln.startswith("RestrictAddressFamilies="))
    fams = set(rw.split("=", 1)[1].split())
    assert {"AF_INET", "AF_INET6", "AF_UNIX", "AF_NETLINK", "AF_BLUETOOTH"} <= fams, fams


def test_unit_omits_memory_deny_write_execute_for_qemu():
    # The single documented exception: QEMU TCG JIT needs W+X, so MemoryDenyWriteExecute is off.
    active = _active_directives(_UNIT.read_text())
    assert not any(ln.startswith("MemoryDenyWriteExecute") for ln in active)    # rule-10: absence over a namespace; no value is compared by its prefix


def test_job_runner_forwards_tool_cache_env_to_build_children():
    """The unit's Environment= tool-cache vars only help if the job runner forwards them to build
    subprocesses (it uses a curated _FIXED_ENV, not the full os.environ). Verify in a fresh
    interpreter so the module-level _FIXED_ENV is built with the vars set."""
    import json
    import subprocess
    import sys

    env = {**os.environ,
           "PLATFORMIO_CORE_DIR": "/rt/build/tool-cache/platformio",
           "IDF_TOOLS_PATH": "/rt/build/tool-cache/espressif",
           "XDG_CACHE_HOME": "/rt/build/tool-cache/cache",
           "PIP_CACHE_DIR": "/rt/build/tool-cache/pip"}
    code = ("from lhpc.core.probes import backends as b; import json;"
            "print(json.dumps({k: b._FIXED_ENV.get(k) for k in "
            "['PLATFORMIO_CORE_DIR','IDF_TOOLS_PATH','XDG_CACHE_HOME','PIP_CACHE_DIR']}))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip()) == {
        "PLATFORMIO_CORE_DIR": "/rt/build/tool-cache/platformio",
        "IDF_TOOLS_PATH": "/rt/build/tool-cache/espressif",
        "XDG_CACHE_HOME": "/rt/build/tool-cache/cache",
        "PIP_CACHE_DIR": "/rt/build/tool-cache/pip"}


def test_unit_is_user_service_not_system():
    t = _UNIT.read_text()
    assert "WantedBy=default.target" in t      # user target, not multi-user.target
    assert "\nUser=" not in t                   # runs as the invoking user, no root


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.5", "::", "192.168.1.10"])
def test_run_server_refuses_non_loopback(host, capsys, monkeypatch):
    from lhpc.adapters.web import app
    monkeypatch.setattr(app, "create_app", lambda *a, **kw: pytest.fail("a console would have been started"))
    rc = run_server(host=host, port=8770)       # must NOT bind; returns 1
    assert rc == 1
    out = capsys.readouterr().out
    assert "refusing to bind" in out and "lhpc webserver expose" in out, out


# --- one-click self-update units (canonical, sandboxed, escape-proof) -------------------------
# (deploy/*.service|.path byte-equality with the renderer is covered by test_updater_units.py.)

def test_helper_unit_is_sandboxed_declarative_no_systemctl():
    """The helper: sandboxed at web parity + W^X + bus block; declarative console stop/restart
    (Conflicts/After/OnSuccess/OnFailure) with NO systemctl; refuses manual start."""
    active = _active_directives((_ROOT / "deploy" / "lhpc-selfupdate.service").read_text())
    assert "Type=oneshot" in active and "TimeoutStartSec=900" in active
    assert "ExecStart=%h/loraham-pi-control/venv/lhpc/bin/lhpc self-update --run-service" in active
    for d in ("RefuseManualStart=yes", "Conflicts=lhpc-web.service", "After=lhpc-web.service",
              "OnSuccess=lhpc-web.service", "OnFailure=lhpc-unit-repair.service lhpc-web.service",
              "ProtectSystem=strict", "ProtectHome=read-only", "MemoryDenyWriteExecute=true",
              "InaccessiblePaths=%t/bus %t/systemd/private"):
        assert d in active, d
    assert not any("systemctl" in ln for ln in active)
    assert not any(ln.startswith("ExecStopPost") for ln in active)    # rule-10: absence over a namespace; no value is compared by its prefix


def test_web_unit_blocks_bus_and_pulls_watcher():
    active = _active_directives((_ROOT / "deploy" / "lhpc-web.service").read_text())
    assert "InaccessiblePaths=%t/bus %t/systemd/private" in active
    assert "Wants=network-online.target lhpc-selfupdate.path lhpc-nginx-restart.path" in active
    assert "ConditionPathExists=!%h/loraham-pi-control/.lhpc-uninstalling" in active
    assert not any("systemctl" in ln for ln in active)   # web never calls systemctl


def test_path_unit_watches_request_marker():
    active = _active_directives((_ROOT / "deploy" / "lhpc-selfupdate.path").read_text())
    assert "PathExists=%h/loraham-pi-control/state/selfupdate.request" in active
    assert "Unit=lhpc-selfupdate.service" in active


def test_update_check_interval_clamps_and_disables(tmp_path, monkeypatch):
    """[web] update_check_hours: default 12h, clamped 1..168, 0 = disabled, junk -> default."""
    from lhpc.adapters.web import app as web_app
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    cfg = tmp_path / "config"
    cfg.mkdir()
    def with_value(v):
        cfg.joinpath("local.toml").write_text(f"[web]\nupdate_check_hours = {v}\n")
        return web_app.update_check_interval_s()
    assert web_app.update_check_interval_s() == 12 * 3600.0     # no local.toml -> default
    assert with_value(6) == 6 * 3600.0
    assert with_value(0) == 0.0                                  # disabled
    assert with_value(100000) == 168 * 3600.0                    # clamped high
    assert with_value(-3) == 1 * 3600.0                          # clamped low
    assert with_value('"junk"') == 12 * 3600.0                   # wrong type -> default
    assert with_value("true") == 12 * 3600.0                     # bool is not an int here


class _WatchSvc:
    """Stand-in for ControllerService in the watchdog pass: records what the pass called."""

    def __init__(self, *, ap_box, apply_pending=False, heal_raises=False,
                 normalise_pending=False):
        self.ap_box, self.apply_pending, self.heal_raises = ap_box, apply_pending, heal_raises
        self.normalise_pending = normalise_pending
        self.calls = []

    def pki_clock_normalise(self):
        self.calls.append("clock-normalise")
        return "noop"

    def pki_normalise_pending(self):
        return self.normalise_pending

    def webserver_apply_complete_pending(self):
        self.calls.append("apply-complete")

    def crl_refresh_if_expired(self):
        self.calls.append("crl-heal")
        if self.heal_raises:
            raise RuntimeError("boom")
        return True

    def _net_watched(self):
        return self.ap_box

    def webserver_apply_pending(self):
        return self.apply_pending

    def _network_watch_tick(self):
        self.calls.append("tick")


def test_network_watch_pass_heals_crl_on_every_box():
    """LIVE-FOUND (box B, 2026-09-13): the CRL heal lived only in the AP-box tick and the
    WLAN-join path, so a non-AP box (Desktop image on cable) that outlived its CRL's 30-day
    nextUpdate had nginx refuse every client cert with nothing revoked, and no watchdog pass
    ever healed it. The pass must run the heal on BOTH box kinds, before the AP tick."""
    from lhpc.adapters.web.app import network_watch_pass
    non_ap = _WatchSvc(ap_box=False)
    assert network_watch_pass(non_ap) == 300.0                  # non-AP: probe rarely...
    assert "crl-heal" in non_ap.calls and "tick" not in non_ap.calls    # heal ran, no tick
    ap = _WatchSvc(ap_box=True)
    assert network_watch_pass(ap) == 60.0
    assert ap.calls.index("crl-heal") < ap.calls.index("tick")           # before the tick
    owed = _WatchSvc(ap_box=False, apply_pending=True)
    assert network_watch_pass(owed) == 60.0                     # an owed Apply keeps the fast cadence
    # A PKI minted under an unverified clock is owed a normalisation: same fast cadence, so a
    # Desktop box (no AP) normalises within a minute of getting time, not within five.
    marked = _WatchSvc(ap_box=False, normalise_pending=True)
    assert network_watch_pass(marked) == 60.0


def test_network_watch_pass_survives_a_failing_heal():
    """Every unit of the pass is its own try/except: a heal that raises must not starve the
    AP tick, and the interval is still returned."""
    from lhpc.adapters.web.app import network_watch_pass
    svc = _WatchSvc(ap_box=True, heal_raises=True)
    assert network_watch_pass(svc) == 60.0
    assert svc.calls.index("crl-heal") < svc.calls.index("tick")       # the tick still ran


def test_devcontainer_no_sudo_boundary_fails_closed():
    """The lab's no-sudo boundary is one RUN chain (unprivileged user, sudoers drop-ins removed,
    vscode out of sudo). Only the optional `deluser` may tolerate failure — a bare trailing
    `|| true` would let a failed useradd or sudoers removal build a layer that claims the boundary."""
    text = (repo_paths.REPO / ".devcontainer" / "Dockerfile").read_text()
    chain = next(b for b in text.split("\nRUN ") if b.startswith("useradd")).split("\n\n", 1)[0]
    assert "&& rm -f /etc/sudoers.d/*" in chain
    assert chain.count("|| true") == 1 and "&& (deluser vscode sudo 2>/dev/null || true)" in chain

