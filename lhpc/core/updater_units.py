"""Canonical systemd user units for the managed web console + one-click self-update, and the
authoritative proof that a deployment's installed units are exactly the vetted ones.

ONE source of truth (`render`) feeds: the shipped `deploy/*.service`/`*.path` templates (with
`%h/...` paths), the per-target units `install.sh`/the repair op write (literal paths), and the
integrity proof (`verify`). Because the one-click updater executes checkout code with elevated
reach, "is this the unit we vetted?" is a security question — so the fixed units are proven
BYTE-EXACT (a customized web unit could otherwise silently drop the sandbox / bus block).

The trigger has NO user-systemd bus path: the web writes an in-root request marker, a static
`.path` unit starts the sandboxed helper, and web stop/restart is declarative
(`Conflicts=/After=/OnSuccess=/OnFailure=`). Neither the web nor the helper calls `systemctl`;
`InaccessiblePaths=%t/bus %t/systemd/private` makes the user bus unreachable to both (verified:
`systemctl --user`, `systemd-run --user`, and `--machine=@.host` all fail). New unit files are installed
outside that sandbox, by `lhpc-unit-repair.service`, after a one-click update that could not refresh them.
"""

from __future__ import annotations

import errno as _errno
import os
import stat as _stat
from pathlib import Path

# --- unit names (fixed canonical set: web console, self-update helper+watcher, nginx front-end) ---
WEB_UNIT = "lhpc-web.service"
HELPER_UNIT = "lhpc-selfupdate.service"
UNIT_REPAIR_UNIT = "lhpc-unit-repair.service"
PATH_UNIT = "lhpc-selfupdate.path"
NGINX_UNIT = "lhpc-nginx.service"
RESTART_UNIT = "lhpc-nginx-restart.service"
RESTART_PATH_UNIT = "lhpc-nginx-restart.path"
BOOT_RESTORE_UNIT = "lhpc-boot-restore.service"
ALL_UNITS = (WEB_UNIT, HELPER_UNIT, PATH_UNIT, NGINX_UNIT, RESTART_UNIT, RESTART_PATH_UNIT,
             BOOT_RESTORE_UNIT, UNIT_REPAIR_UNIT)

# On-disk log files the controller units append to (StandardOutput/StandardError below). These are
# the controller's OWN process logs — read by the GUI controller-logs page (the box's user journal
# is not always populated, so file logging is the reliable source). Owned here beside the units.
WEB_LOG_REL = ("logs", "lhpc-web.log")
HELPER_LOG_REL = ("logs", "lhpc-selfupdate.log")
BOOT_RESTORE_LOG_REL = ("logs", "lhpc-boot-restore.log")
# The controller's long-lived logs the console's pass caps like a start log: the four unit logs
# (every `append:` path of the units here and in deploy/*.service) and nginx's two (`webserver._ERR_LOG`
# and `_ACC_LOG`; a test keeps both lists in step). A FIXED list: it can never pick up an RF or job log.
CONTROLLER_LOGS = ("lhpc-web.log", "lhpc-selfupdate.log", "lhpc-boot-restore.log",
                   "lhpc-nginx-restart.log", "nginx-error.log", "nginx-access.log")

# in-root request-transaction paths (relative to the runtime root)
REQUEST_REL = ("state", "selfupdate.request")
INFLIGHT_REL = ("state", "selfupdate.inflight")
# The named state an applied self-update left (`venv-unsynced` / `units-stale`,
# service_selfupdate.self_update_incomplete); cleared by the one command that resolves it.
SELFUPDATE_INCOMPLETE_REL = ("state", "selfupdate.incomplete")
# nginx-restart escape hatch: the web console (bus-blind by design) requests a front-end restart by
# creating this marker; lhpc-nginx-restart.path consumes it. Same claim discipline as self-update.
NGINX_RESTART_REQUEST_REL = ("state", "nginx-restart.request")
NGINX_RESTART_INFLIGHT_REL = ("state", "nginx-restart.inflight")
UNINSTALL_GUARD = ".lhpc-uninstalling"
ROOT_MARKER = ".lhpc-root"

_MAX_UNIT_BYTES = 64 * 1024


# --------------------------------------------------------------------------- canonical render
#
# CHANGING ANY BYTE BELOW — INCLUDING A COMMENT — IS A BREAKING CHANGE.
#
# These strings ARE the unit files. `verify()` compares byte-for-byte, and an installed unit that
# no longer matches is not canonical, which makes boot restore REFUSE: the box comes back from a
# power cycle with nothing running. An update installs the new bytes with the new
# checkout's `lhpc _units-repair`: from a shell itself, after the one-click helper by `_UNIT_REPAIR`.
# But that can fail or be cut off, and then the box keeps the old units.
#
# A changed unit ships in two releases (docs/maintenance.md, *Changing a unit*): first the release
# that ACCEPTS the new bytes, then the release that ships them and accepts the previous ones
# (`_COMPATIBLE_EDITS` below: `verify` reads them `compatible`, and boot restore runs on them).
# Outside such a migration these strings stay as they are. If a stack needs a new writable path, redirect it into {root} with an environment
# variable instead — that is why Sideband's Kivy state goes to KIVY_HOME={root}/state/sideband/kivy
# rather than ~/.kivy.
#
# tests/host/test_unit_templates_frozen.py enforces this.

_WEB = """\
# LoRaHAM Pi Control web console — CANONICAL managed unit (generated; do not hand-edit).
# Rendered by lhpc.core.updater_units; the one-click updater proves this file BYTE-EXACT.
# Restore with `lhpc self-update --repair-integration` after any change.
[Unit]
Description=LoRaHAM Pi Control web console (loopback-only)
Documentation=file://{checkout}/docs/deployment.md
After=network-online.target
Wants=network-online.target {path_unit} {restart_path_unit}
# Refuse to (re)start mid-uninstall — the updater's OnFailure= must not resurrect the console
# while a teardown is removing this deployment.
ConditionPathExists=!{root}/{guard}
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
# INTENTIONAL: kill only the main console process, never its control group. LHPC identity-tracks and
# lifecycle-manages the LoRaHAM stacks and detached build/test jobs it starts; a web restart or a
# self-update must NOT tear those workloads down. Controller uninstall is the ONE path that stops and
# verifies them explicitly. The default KillMode=control-group would kill them on every web restart.
KillMode=process
Environment=LHPC_RUNTIME_ROOT={root}
WorkingDirectory={checkout}
ExecStart={venv}/bin/lhpc web --socket
Restart=on-failure
RestartSec=3
StandardOutput=append:{root}/logs/lhpc-web.log
StandardError=append:{root}/logs/lhpc-web.log
SyslogIdentifier=lhpc-web
# The console pushes its reachable URL as the unit's Status: line (sd_notify STATUS=).
# Type stays `simple` -> NO readiness handshake: a missed notification can never fail or
# delay startup. %t/systemd/notify is NOT in InaccessiblePaths below, so the sandbox allows it.
NotifyAccess=main
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
# runtime root + /tmp for lhpc itself.
ReadWritePaths={root} /tmp
Environment=PLATFORMIO_CORE_DIR={root}/build/tool-cache/platformio
Environment=IDF_TOOLS_PATH={root}/build/tool-cache/espressif
Environment=XDG_CACHE_HOME={root}/build/tool-cache/cache
Environment=PIP_CACHE_DIR={root}/build/tool-cache/pip
# Close the user-systemd escape: checkout code runs in this process, so deny it the user bus.
# (systemctl --user / systemd-run --user / --machine=@.host all fail; AF_UNIX + journald stay.)
InaccessiblePaths=%t/bus %t/systemd/private
PrivateTmp=false
ProtectControlGroups=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK AF_BLUETOOTH
RestrictNamespaces=true
LockPersonality=true
# MemoryDenyWriteExecute is OMITTED here — QEMU's TCG JIT (meshcom) needs W+X. The updater
# helper (no QEMU) DOES set it.
SystemCallArchitectures=native

[Install]
WantedBy=default.target
"""

_HELPER = """\
# LoRaHAM Pi Control self-update helper — CANONICAL managed unit (generated; do not hand-edit).
# Started ONLY by lhpc-selfupdate.path when the web writes a request marker. Parameter-free:
# the normal/overwrite mode is read from the claimed request. No systemctl calls anywhere.
[Unit]
Description=LoRaHAM Pi Control self-update (stop console, update, restart)
Documentation=file://{checkout}/docs/deployment.md
# Only the .path may start this; a manual `systemctl start` is refused (protects the console
# from an errant Conflicts= stop).
RefuseManualStart=yes
# Declarative console stop/restart — the helper never calls systemctl. Conflicts+After stops
# the console (freeing its shared controller-runtime lock) BEFORE the update; OnSuccess/OnFailure
# brings it back on EVERY terminal state (success, failure, timeout, kill).
Conflicts=lhpc-web.service
After=lhpc-web.service
OnSuccess=lhpc-web.service
# A failure also starts the unit refresh, which runs before the console, and only when this update
# left its unfinished record: this sandbox cannot write units.
OnFailure=lhpc-unit-repair.service lhpc-web.service
# Belt-and-braces: never run without a request present.
ConditionPathExists={root}/state/selfupdate.request

[Service]
Type=oneshot
Environment=LHPC_RUNTIME_ROOT={root}
WorkingDirectory={checkout}
ExecStart={venv}/bin/lhpc self-update --run-service
TimeoutStartSec=900
# A Zero 2W's SDIO Wi-Fi firmware (brcmfmac) can drop the interface when CPU and wireless I/O
# spike together — exactly an update's profile (git fetch over Wi-Fi + pip reinstall at full
# tilt), which takes the box off the very network the update was requested over. Run the helper
# below interactive priority and cap it to ~1.5 cores; the update runs slower, the link stays
# up. (`cpu` is delegated to user units on the target images, so CPUQuota= is enforced.)
Nice=10
CPUQuota=150%
IOSchedulingClass=best-effort
IOSchedulingPriority=7
StandardOutput=append:{root}/logs/lhpc-selfupdate.log
StandardError=append:{root}/logs/lhpc-selfupdate.log
SyslogIdentifier=lhpc-selfupdate
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={root} /tmp
Environment=PIP_CACHE_DIR={root}/build/tool-cache/pip
InaccessiblePaths=%t/bus %t/systemd/private
PrivateTmp=false
ProtectControlGroups=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=true
LockPersonality=true
# The helper runs only git/pip/CPython (no QEMU) — W^X memory is enforced.
MemoryDenyWriteExecute=true
SystemCallArchitectures=native
"""

_PATH = """\
# LoRaHAM Pi Control self-update request watcher — CANONICAL managed unit (generated).
# Pulled up by lhpc-web.service (Wants=), so a running console always has an active watcher.
[Unit]
Description=LoRaHAM Pi Control self-update request watcher
Documentation=file://{checkout}/docs/deployment.md

[Path]
PathExists={root}/state/selfupdate.request
Unit=lhpc-selfupdate.service

[Install]
WantedBy=default.target
"""

_NGINX = """\
# LoRaHAM Pi Control nginx TLS front-end — CANONICAL managed unit (generated; do not hand-edit).
# Rootless USER service: terminates HTTPS/mTLS on the configured high port (default 8443) and
# reverse-proxies to the Waitress unix socket. LHPC GENERATES + VALIDATES the config; runtime
# reloads use `nginx -s reload` (never systemctl). Install/enable/start happen in OPERATOR
# context only (installer / --repair-integration / CLI) — the web process never starts it.
[Unit]
Description=LoRaHAM Pi Control nginx TLS front-end
Documentation=file://{checkout}/docs/webserver.md
After=network-online.target lhpc-web.service
Wants=network-online.target lhpc-web.service
# Do not run until LHPC has generated a proxy config (webserver apply/init writes it).
ConditionPathExists={root}/config/nginx/lhpc.conf

[Service]
Type=forking
Environment=LHPC_RUNTIME_ROOT={root}
PIDFile={root}/state/run/nginx.pid
ExecStartPre=/usr/sbin/nginx -t -c {root}/config/nginx/lhpc.conf
# Managed-firewall boot gate: when the firewall is installed and the desired config exposes a
# remote listener, this refuses to bind that listener ahead of a verified current-boot firewall
# receipt — regenerating the active config LOOPBACK-ONLY instead (recovery via SSH tunnel; the
# desired remote intent in local.toml is untouched and never marked applied). No-op when the
# firewall is absent or nothing remote is desired. Exits non-zero (nginx then does not
# start) only when that loopback-only config cannot be established.
ExecStartPre={venv}/bin/lhpc webserver --firewall-boot-gate
ExecStart=/usr/sbin/nginx -c {root}/config/nginx/lhpc.conf
ExecReload=/usr/sbin/nginx -s reload -c {root}/config/nginx/lhpc.conf
ExecStop=/usr/sbin/nginx -s quit -c {root}/config/nginx/lhpc.conf
Restart=on-failure
RestartSec=3
StandardOutput=journal
StandardError=journal
SyslogIdentifier=lhpc-nginx
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={root} /tmp
ProtectControlGroups=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=true
LockPersonality=true
SystemCallArchitectures=native

[Install]
WantedBy=default.target
"""

_NGINX_RESTART = """\
# LoRaHAM Pi Control nginx front-end restart agent — CANONICAL managed unit (generated).
# Started ONLY by lhpc-nginx-restart.path when the (bus-blind) web console writes a restart request:
# a listener BIND change needs a stop/start (reload cannot rebind a held socket), and the console's
# sandbox deliberately denies it the user bus. The restart is DECLARATIVE — no systemctl anywhere:
# Conflicts= stops lhpc-nginx when this oneshot starts; OnSuccess/OnFailure start a FRESH lhpc-nginx
# afterwards, which rebinds the already-validated, already-promoted config.
[Unit]
Description=LoRaHAM Pi Control nginx front-end restart agent
Documentation=file://{checkout}/docs/webserver.md
# Only the .path may start this; a manual `systemctl start` is refused.
RefuseManualStart=yes
Conflicts=lhpc-nginx.service
After=lhpc-nginx.service
OnSuccess=lhpc-nginx.service
OnFailure=lhpc-nginx.service
# Belt-and-braces: never run without a request present (the ExecStart claim is the braces).
ConditionPathExists={root}/state/nginx-restart.request
# Rate-limit restart storms: a compromised console can at worst bounce nginx a few times a minute.
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=oneshot
Environment=LHPC_RUNTIME_ROOT={root}
WorkingDirectory={checkout}
ExecStart={venv}/bin/lhpc webserver --run-restart-service
TimeoutStartSec=30
StandardOutput=append:{root}/logs/lhpc-nginx-restart.log
StandardError=append:{root}/logs/lhpc-nginx-restart.log
SyslogIdentifier=lhpc-nginx-restart
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={root} /tmp
# This agent needs NO bus either — systemd's unit relationships above perform the restart.
InaccessiblePaths=%t/bus %t/systemd/private
PrivateTmp=false
ProtectControlGroups=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_UNIX
RestrictNamespaces=true
LockPersonality=true
# Only CPython runs here — W^X memory is enforced.
MemoryDenyWriteExecute=true
SystemCallArchitectures=native
"""

_NGINX_RESTART_PATH = """\
# LoRaHAM Pi Control nginx restart request watcher — CANONICAL managed unit (generated).
# Pulled up by lhpc-web.service (Wants=), so a running console always has an active watcher.
# DELIBERATE startup-recovery semantics: PathExists= fires the moment this unit is enabled, so a
# stale request surviving a crash (or a failed apply) triggers ONE nginx restart at boot/enable —
# marker consumed, fresh nginx serving the validated config: self-healing, chosen on purpose. The
# service's rate limit bounds the pathological case.
[Unit]
Description=LoRaHAM Pi Control nginx restart request watcher
Documentation=file://{checkout}/docs/webserver.md

[Path]
PathExists={root}/state/nginx-restart.request
Unit=lhpc-nginx-restart.service

[Install]
WantedBy=default.target
"""

_BOOT_RESTORE = """\
# LoRaHAM Pi Control boot restore — CANONICAL managed unit (generated; do not hand-edit).
# Rendered by lhpc.core.updater_units; the one-click updater proves this file BYTE-EXACT.
# Restore with `lhpc self-update --repair-integration` after any change.
[Unit]
Description=LoRaHAM Pi Control boot restore (restart the stacks that were running)
Documentation=file://{checkout}/docs/deployment.md
# Ordering only. The USER-manager network-online.target is DECORATIVE (reached immediately; it
# does not track NetworkManager the way the system target does) — nothing in the restore path may
# rely on the network being up; restored stacks tolerate late network via their normal start
# paths. Do not "fix" a race by leaning on this line.
After=network-online.target lhpc-web.service
Wants=network-online.target
# Defense in depth: never fire mid-uninstall. Admission stays authoritative.
ConditionPathExists=!{root}/{guard}
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=oneshot
# The unit stays ACTIVE after the run: a later `systemctl --user start` is a no-op (ExecStart is
# not re-invoked); an explicit `restart` re-runs the driver, which then finds consumed evidence.
RemainAfterExit=yes
# INTENTIONAL (same contract as lhpc-web.service): the stacks this driver restores live in THIS
# unit's control group. KillMode matters when the unit is STOPPED, RESTARTED or TIMES OUT — the
# default control-group mode would kill every restored stack then. (A successful ExecStart exit
# does not itself stop the unit.) Only the driver process may ever be killed.
KillMode=process
# The runtime root is deliberately configurable via LHPC_RUNTIME_ROOT — without it a non-default
# installation would run the correct binary against the default root.
Environment=LHPC_RUNTIME_ROOT={root}
WorkingDirectory={checkout}
ExecStart={venv}/bin/lhpc autostart --run-service
# Generous: a full restore waits out real readiness gates (meshcom alone allows 600 s). A timeout
# SIGTERMs ONLY the driver (KillMode=process) — already-restored stacks survive, un-attempted
# evidence remains restorable via an explicit restart.
TimeoutStartSec=1800
StandardOutput=append:{root}/logs/lhpc-boot-restore.log
StandardError=append:{root}/logs/lhpc-boot-restore.log
SyslogIdentifier=lhpc-boot-restore
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
# Same write set as lhpc-web.service: the restored stacks are the SAME workloads.
ReadWritePaths={root} /tmp
Environment=PLATFORMIO_CORE_DIR={root}/build/tool-cache/platformio
Environment=IDF_TOOLS_PATH={root}/build/tool-cache/espressif
Environment=XDG_CACHE_HOME={root}/build/tool-cache/cache
Environment=PIP_CACHE_DIR={root}/build/tool-cache/pip
# Bus-blind like the console: the driver only spawns processes and reads files.
InaccessiblePaths=%t/bus %t/systemd/private
PrivateTmp=false
ProtectControlGroups=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK AF_BLUETOOTH
RestrictNamespaces=true
LockPersonality=true
# MemoryDenyWriteExecute is OMITTED — restored stacks include QEMU (TCG JIT needs W+X).
SystemCallArchitectures=native

[Install]
WantedBy=default.target
"""


_UNIT_REPAIR = """\
# LoRaHAM Pi Control unit refresh — CANONICAL managed unit (generated; do not hand-edit).
# Started ONLY by a one-click update that did not succeed. While that update's record is there it installs the
# new version's units, which the sandboxed helper cannot write.
[Unit]
Description=LoRaHAM Pi Control unit refresh after a self-update
Documentation=file://{checkout}/docs/deployment.md
RefuseManualStart=yes
# Ordering only: the console waits for this and starts from the new unit file; it also starts when this
# fails, runs out of time or is missing.
Before=lhpc-web.service
ConditionPathExists={root}/state/selfupdate.incomplete

[Service]
Type=oneshot
Environment=LHPC_RUNTIME_ROOT={root}
WorkingDirectory={checkout}
ExecStart={venv}/bin/lhpc _units-repair --root {root}
TimeoutStartSec=120
# A refresh that ignores SIGTERM would hold the console for systemd's default stop time.
TimeoutStopSec=10
StandardOutput=append:{root}/logs/lhpc-selfupdate.log
StandardError=append:{root}/logs/lhpc-selfupdate.log
SyslogIdentifier=lhpc-unit-repair
# The helper's sandbox with three differences: the unit folder is writable, the user bus is reachable
# (daemon-reload, enable), and the process opens no network connection.
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={root} /tmp %h/.config/systemd/user
PrivateTmp=false
ProtectControlGroups=true
ProtectKernelTunables=true
RestrictAddressFamilies=AF_UNIX
RestrictNamespaces=true
LockPersonality=true
MemoryDenyWriteExecute=true
SystemCallArchitectures=native
"""

_TEMPLATES = {WEB_UNIT: _WEB, HELPER_UNIT: _HELPER, PATH_UNIT: _PATH, NGINX_UNIT: _NGINX,
              RESTART_UNIT: _NGINX_RESTART, RESTART_PATH_UNIT: _NGINX_RESTART_PATH,
              BOOT_RESTORE_UNIT: _BOOT_RESTORE, UNIT_REPAIR_UNIT: _UNIT_REPAIR}

# --------------------------------------------------------------------------- other releases' units
# The units of the releases on the other side of a unit migration, as marked variants of exact edits
# of the templates above (old, new). RELEASED: a variant a release shipped, so a box can carry it
# (here 0.12.0/0.12.1's units, 0.13.0..0.14.6's, which hold ProtectKernelModules=; Ubuntu 26.04
# refuses it in a user unit; and 0.14.7..0.16.15's helper, which starts no unit refresh). STAGED: a variant the next release will ship, never shipped yet (none
# today).
# An installed unit equal to any variant's render for this deployment reads `compatible`: boot restore
# runs on it, so a box updated from or to that release restores before `lhpc self-update
# --repair-integration` rewrites this version's. No replacement text contains a brace (the template
# is formatted after the edits), and each edit matches its template exactly once; a variant whose
# edit does not is left out of `_COMPATIBLE_TEMPLATES` here, never raised, and
# tests/host/test_unit_templates_frozen.py fails on it.
RELEASED = "released"
STAGED = "staged"
# 0.13.0..0.14.6's service units: today's plus the ProtectKernelModules= line 0.14.7 dropped.
_WITH_PKM = (("ProtectControlGroups=true\n", "ProtectControlGroups=true\nProtectKernelModules=true\n"),)
# The helper up to 0.16.15 starts only the console.
_WITHOUT_REFRESH = ((
    "# A failure also starts the unit refresh, which runs before the console, and only when this update\n"
    "# left its unfinished record: this sandbox cannot write units.\n"
    "OnFailure=lhpc-unit-repair.service lhpc-web.service\n", "OnFailure=lhpc-web.service\n"),)
_COMPATIBLE_EDITS = {
    WEB_UNIT: ((RELEASED, (
        ("# runtime root + /tmp for lhpc itself.\n",
         "# runtime root + /tmp for lhpc itself; %h/.meshcore_nm because a stack GUI started under "
         "this\n# unit (meshcore-nodegui) keeps its sessions/settings/favourites there. %h expanded "
         "by systemd.\n"),
        (" /tmp\n", " -%h/.meshcore_nm /tmp\n"), *_WITH_PKM)), (RELEASED, _WITH_PKM)),
    HELPER_UNIT: ((RELEASED, _WITHOUT_REFRESH), (RELEASED, (*_WITHOUT_REFRESH, *_WITH_PKM))),
    NGINX_UNIT: ((RELEASED, (
        ("# firewall is absent or nothing remote is desired. Exits non-zero (nginx then does not\n"
         "# start) only when that loopback-only config cannot be established.\n",
         "# firewall is absent or nothing remote is desired. Always exits 0 so nginx still starts.\n"),
        *_WITH_PKM)), (RELEASED, _WITH_PKM)),
    RESTART_UNIT: ((RELEASED, _WITH_PKM),),
    BOOT_RESTORE_UNIT: ((RELEASED, ((" /tmp\n", " -%h/.meshcore_nm /tmp\n"), *_WITH_PKM)),
                        (RELEASED, _WITH_PKM)),
}


def _edited(kind: str, edits):
    """The template for `kind` with `edits` applied, or None (no template or edits, an edit that
    does not match its template exactly once, or a replacement with a brace)."""
    text = _TEMPLATES.get(kind)
    if text is None or not edits:
        return None
    for old, new in edits:
        if text.count(old) != 1 or "{" in new or "}" in new:
            return None
        text = text.replace(old, new)
    return text


_COMPATIBLE_TEMPLATES = {kind: tuple((mark, t) for mark, edits in variants
                                     if (t := _edited(kind, edits)) is not None)
                         for kind, variants in _COMPATIBLE_EDITS.items()}


def _format(tmpl: str, root: str, checkout: str, venv: str) -> str:
    return tmpl.format(root=root, checkout=checkout, venv=venv,
                       path_unit=PATH_UNIT, restart_path_unit=RESTART_PATH_UNIT,
                       guard=UNINSTALL_GUARD)


def render_variants(kind: str, root: str, checkout: str, venv: str) -> list[tuple[str, str]]:
    """Every other release's unit text for `kind` (as `render`) with its mark, RELEASED or STAGED;
    empty when there is none."""
    return [(mark, _format(tmpl, root, checkout, venv))
            for mark, tmpl in _COMPATIBLE_TEMPLATES.get(kind, ())]


def render_compatible(kind: str, root: str, checkout: str, venv: str):
    """The released other release's unit text for `kind` (as `render`), or None when there is none."""
    tmpl = next((t for mark, t in _COMPATIBLE_TEMPLATES.get(kind, ()) if mark == RELEASED), None)
    return None if tmpl is None else _format(tmpl, root, checkout, venv)


def _is_compatible(kind: str, text: str, root: str, checkout: str, venv: str) -> bool:
    """`text` is another release's unit for this deployment (any variant). Never raises: any
    problem with those renders reads as no match (the caller then classifies it as a mismatch)."""
    try:
        return any(text == other for _mark, other in render_variants(kind, root, checkout, venv))
    except Exception:
        return False


def render(kind: str, root: str, checkout: str, venv: str) -> str:
    """The canonical unit text for `kind` (one of ALL_UNITS). `root`/`checkout`/`venv` may be
    literal absolute paths (installed units) or `%h/...` specifiers (shipped templates)."""
    tmpl = _TEMPLATES.get(kind)
    if tmpl is None:
        raise ValueError(f"unknown unit kind {kind!r}")
    return _format(tmpl, root, checkout, venv)


def transient_unit_args(kind: str, root: str, home: str) -> tuple[list[str], list[str]]:
    """`(properties, command)` of `kind`'s [Service] section as `render` writes it for `root`, for `systemd-run
    -p <property> ... -- <command>`: comment and blank lines dropped, `ExecStart=` is the command, not a property,
    and `%h` is `home` (a transient unit's property takes no specifier)."""
    import shlex
    _r, checkout, venv = deployment_paths(root)
    text = render(kind, root, checkout, venv).replace("%h", home)
    service = text.split("\n[Service]\n", 1)[1].split("\n[", 1)[0]
    props, command = [], []
    for line in (ln.strip() for ln in service.splitlines()):
        if not line or line.startswith("#"):
            continue
        if line.startswith("ExecStart="):
            command = shlex.split(line[len("ExecStart="):])
        else:
            props.append(line)
    return props, command


def deployment_paths(root: str) -> tuple[str, str, str]:
    """Canonical (root, checkout, venv) for a self-hosted deployment rooted at `root`."""
    return root, f"{root}/src/loraham-pi-control", f"{root}/venv/lhpc"


# --------------------------------------------------------------------------- verify / classes

# verify() verdicts (exactly one per unit)
OK = "ok"                 # byte-exact canonical, no drop-in, no symlinked dir
MISSING = "missing"
MODIFIED_OURS = "modified_ours"   # not byte-exact but carries THIS root's provenance
COMPATIBLE = "compatible"  # byte-exact another release's unit for this deployment (_COMPATIBLE_EDITS)
# The one line every surface prints for a `compatible` set (boot restore, doctor, status).
BOOT_RESTORE_RUNS = "boot restore runs on them"
COMPATIBLE_NOTE = (f"units-compatible: the managed units are another release's — {BOOT_RESTORE_RUNS}; "
                   "`lhpc self-update --repair-integration` rewrites this version's")
FOREIGN = "foreign"       # provenance names another runtime root
AMBIGUOUS = "ambiguous"   # neither clearly ours nor clearly foreign
OVERRIDDEN = "overridden"  # a <unit>.d/ drop-in exists somewhere in the search path
UNSAFE = "unsafe"         # unit file or a unit/drop-in dir is a symlink
UNREADABLE = "unreadable"


def _read_unit(unit_path: Path) -> str:
    """Read a unit file no-follow, bounded. RAISES on absent (FileNotFoundError), on a symlinked /
    non-regular leaf, and on oversized — it never returns None. Callers must distinguish absence
    from unreadability themselves (`verify` -> MISSING vs UNSAFE/UNREADABLE)."""
    fd = os.open(str(unit_path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if st.st_size > _MAX_UNIT_BYTES:
            raise OSError("unit file too large")
        return os.read(fd, _MAX_UNIT_BYTES + 1).decode("utf-8")
    finally:
        os.close(fd)


def _dir_is_symlink(p: Path) -> bool:
    try:
        return _stat.S_ISLNK(os.lstat(str(p)).st_mode)
    except OSError:
        return False


# the system-wide user-unit dirs an OPERATOR writes (admin config, runtime); a tuple so the tests
# point it at tmp_path and never read the host's
_SYSTEM_ROOTS = (Path("/etc/systemd/user"), Path("/run/systemd/user"))


def _search_dirs(user_dir: Path) -> tuple:
    """The operator-writable part of systemd.unit(5)'s user unit search path as (dirs that outrank
    `user_dir`, dirs below it). `user_dir` is ~/.config/systemd/user; the per-user dirs derive from
    it, the runtime ones from $XDG_RUNTIME_DIR, the system ones are `_SYSTEM_ROOTS`. The vendor
    dirs (/usr/lib, /usr/local/lib, the XDG data dirs) are not searched: a distro-shipped type-wide
    drop-in applies to every service alike and is not an operator override. File reads only: the
    console has no bus to ask systemd."""
    home = user_dir.parents[2]
    rt = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "systemd"
    above = [user_dir.parent / "user.control", rt / "user.control", rt / "transient",
             rt / "generator.early"]
    below = [*_SYSTEM_ROOTS, rt / "user", rt / "generator", home / ".local/share/systemd/user",
             rt / "generator.late"]
    return above, below


def _dropin_names(name: str) -> list:
    """Every drop-in dir name systemd reads for `name`: `lhpc-web.service.d`, the prefix
    `lhpc-.service.d` and the type-wide `service.d`."""
    stem, _, kind = name.rpartition(".")
    parts = stem.split("-")
    return [f"{name}.d", *(f"{'-'.join(parts[:i])}-.{kind}.d" for i in range(1, len(parts))),
            f"{kind}.d"]


def _has_dropin(user_dir: Path, name: str) -> bool:
    """A drop-in dir systemd reads for `name` in any dir of the user search path, or a same-named
    fragment in a dir that outranks `user_dir` → the loaded unit is NOT solely our file."""
    above, below = _search_dirs(user_dir)
    if any(os.path.lexists(str(base / name)) for base in above):
        return True                                          # our fragment is shadowed
    for d in (base / dn for base in (*above, user_dir, *below) for dn in _dropin_names(name)):
        try:
            if _stat.S_ISLNK(os.lstat(str(d)).st_mode):
                return True                                  # a symlinked drop-in dir is unsafe too
            if _stat.S_ISDIR(os.stat(str(d)).st_mode):  # noqa: SIM102
                # only count it if it actually holds a .conf
                if any(f.endswith(".conf") for f in os.listdir(str(d))):
                    return True
        except OSError:
            continue
    return False


def _expand_h(value: str, home: str) -> str:
    """Expand a LEADING systemd `%h` specifier (the user's home) in a single provenance VALUE, so
    a `%h`-spelled unit is recognized as this deployment's. Only the specific provenance fields are
    passed here — never the whole unit text."""
    return home + value[2:] if value.startswith("%h") else value


def _classify_mismatch(kind: str, text: str, root: str) -> str:
    """A non-byte-exact unit: clearly OURS (this runtime root — literal OR a `%h` spelling that
    expands to it), clearly FOREIGN (a DIFFERENT expanded root), or AMBIGUOUS (no/partial
    provenance). Only three provenance fields are `%h`-normalized for comparison —
    `Environment=LHPC_RUNTIME_ROOT=`, `ExecStart=.../venv/lhpc/bin/lhpc `, and (`.path`)
    `PathExists=.../state/selfupdate.request` — the rest of the unit is matched literally."""
    home = os.path.expanduser("~")
    lines = text.splitlines()
    # BOTH path units carry their provenance in the watched request path; each has its own request
    # suffix + target unit (selfupdate vs the nginx-restart escape hatch).
    _PATH_PROVENANCE = {PATH_UNIT: ("/state/selfupdate.request", "Unit=lhpc-selfupdate.service"),
                        RESTART_PATH_UNIT: ("/state/nginx-restart.request",
                                            "Unit=lhpc-nginx-restart.service")}
    if kind in _PATH_PROVENANCE:
        _SUF, _unit_line = _PATH_PROVENANCE[kind]
        watched = [ln[len("PathExists="):] for ln in lines
                   if ln.startswith("PathExists=") and ln.endswith(_SUF)]
        ours = (_unit_line in lines
                and any(_expand_h(v[:-len(_SUF)], home) == root for v in watched))
        if ours:
            return MODIFIED_OURS
        if watched:                                      # a request-watch naming ANOTHER root
            return FOREIGN
        return AMBIGUOUS
    if kind == NGINX_UNIT:
        # The nginx unit's ExecStart is the system nginx binary (not the venv lhpc), so its
        # provenance is proven by the runtime-root env alone (normalized for a `%h` spelling).
        envs = [ln[len("Environment=LHPC_RUNTIME_ROOT="):] for ln in lines
                if ln.startswith("Environment=LHPC_RUNTIME_ROOT=")]
        if any(_expand_h(v, home) == root for v in envs):
            return MODIFIED_OURS
        if any(_expand_h(v, home) != root for v in envs):
            return FOREIGN
        return AMBIGUOUS
    # web / helper services
    envs = [ln[len("Environment=LHPC_RUNTIME_ROOT="):] for ln in lines
            if ln.startswith("Environment=LHPC_RUNTIME_ROOT=")]
    execs = [ln[len("ExecStart="):] for ln in lines if ln.startswith("ExecStart=")]
    root_ours = any(_expand_h(v, home) == root for v in envs)
    exec_ours = any(_expand_h(v, home).startswith(f"{root}/venv/lhpc/bin/lhpc ") for v in execs)
    if root_ours and exec_ours:
        return MODIFIED_OURS
    if any(_expand_h(v, home) != root for v in envs):    # names a DIFFERENT expanded root
        return FOREIGN
    return AMBIGUOUS


def verify(user_dir: Path, kind: str, root: str, checkout: str, venv: str) -> str:
    """Classify the installed `kind` unit under `user_dir` against the canonical render for this
    deployment. Returns exactly one verdict constant."""
    unit_path = user_dir / kind
    if _dir_is_symlink(user_dir):
        return UNSAFE
    try:
        text = _read_unit(unit_path)
    except FileNotFoundError:
        return MISSING
    except UnicodeDecodeError:                            # not UTF-8 → not ours to parse
        return UNREADABLE
    except OSError as exc:
        # ELOOP / symlink leaf (e.g. a mask → /dev/null) is O_NOFOLLOW-rejected → unsafe;
        # other read errors → unreadable.
        return UNSAFE if getattr(exc, "errno", None) == _errno.ELOOP else UNREADABLE
    if _has_dropin(user_dir, kind):
        return OVERRIDDEN
    if text == render(kind, root, checkout, venv):
        return OK
    if _is_compatible(kind, text, root, checkout, venv):
        return COMPATIBLE
    return _classify_mismatch(kind, text, root)


def verify_file(path: Path, kind: str, root: str) -> str:
    """The verdict for ONE unit file at `path` (e.g. a staged copy uninstall.sh restores), read
    no-follow and bounded like `verify`; drop-ins are not looked up (the file is not installed)."""
    _r, checkout, venv = deployment_paths(root)
    try:
        text = _read_unit(path)
    except FileNotFoundError:
        return MISSING
    except UnicodeDecodeError:
        return UNREADABLE
    except OSError as exc:
        return UNSAFE if getattr(exc, "errno", None) == _errno.ELOOP else UNREADABLE
    if text == render(kind, root, checkout, venv):
        return OK
    if _is_compatible(kind, text, root, checkout, venv):
        return COMPATIBLE
    return _classify_mismatch(kind, text, root)


def integration(user_dir: Path, root: str) -> dict:
    """Aggregate one-click integration status for the deployment rooted at `root`. FILE READS
    ONLY (GET-safe; no subprocess, no bus). `status` is `ok` only when EVERY canonical unit is `ok`."""
    _, checkout, venv = deployment_paths(root)
    per = {k: verify(user_dir, k, root, checkout, venv) for k in ALL_UNITS}
    if any(v in (FOREIGN, OVERRIDDEN, UNSAFE) for v in per.values()):
        status = "foreign" if FOREIGN in per.values() else \
                 ("overridden" if OVERRIDDEN in per.values() else "unsafe")
    elif all(v == OK for v in per.values()):
        status = "ok"
    elif all(v in (OK, COMPATIBLE) for v in per.values()):
        status = "compatible"             # another release's units: boot restore runs on them
    else:
        status = "incomplete"
    return {"status": status, "per_unit": per}


def boot_restore_runs(web_verdict: str) -> bool:
    """THE boot-restore gate on the web unit (`_web_integration_proven`): this release's unit or
    another release's."""
    return web_verdict in (OK, COMPATIBLE)


def boot_restore_effect(detail: str) -> str:
    """What boot restore does with the units a `verify-set` line names (`<unit>: <verdict>; ...`; a unit
    not named is ok): it runs while the web unit passes its gate and its own unit is this deployment's.
    A detail without verdicts (the verifier did not run) cannot say."""
    import re
    verdicts = dict(re.findall(r"(lhpc-[\w-]+\.(?:service|path)): (\w+)", detail))
    if not verdicts:
        return "boot restore may be skipped until this is repaired (`lhpc doctor` names the units)"
    if (boot_restore_runs(verdicts.get(WEB_UNIT, OK))
            and verdicts.get(BOOT_RESTORE_UNIT, OK) in (OK, COMPATIBLE, MODIFIED_OURS)):
        return f"{BOOT_RESTORE_RUNS} until then"
    return "boot restore is skipped until this is repaired"


def none_installed(per_unit: dict) -> bool:
    """No unit of the set is on disk: an install without the service (`install.sh --no-service`), which nothing
    but the operator's repair command gives units."""
    return set(per_unit.values()) == {MISSING}


def update_refusal(integ: dict):
    """Why an operator update may not start from this `integration()` result, or None. Units of
    another release (`compatible`, alone or beside missing / changed ones) are repaired first: a
    later release that changes a unit accepts only this release's units and the 0.12.0/0.12.1 ones
    (docs/maintenance.md, *Changing a unit*), and every release keeps this rule."""
    if integ.get("status") == COMPATIBLE or COMPATIBLE in (integ.get("per_unit") or {}).values():
        return ("the managed units are another release's (compatible) — run `lhpc self-update "
                "--repair-integration` first, then update")
    return None


def write_set(user_dir: Path, root: str) -> list[tuple[str, str]]:
    """Write/refresh the canonical unit set (repair op). Overwrites ONLY `missing`/`modified_ours`
    units; REFUSES the WHOLE set if ANY unit is `foreign`/`ambiguous`/`overridden`/`unsafe`/
    `unreadable` (never overwrite a unit we cannot prove is safely ours). Returns [(name, action)];
    raises ValueError(typed) on refusal. Caller does the daemon-reload."""
    _, checkout, venv = deployment_paths(root)
    verdicts = {k: verify(user_dir, k, root, checkout, venv) for k in ALL_UNITS}
    blocking = {k: v for k, v in verdicts.items()
                if v in (FOREIGN, AMBIGUOUS, OVERRIDDEN, UNSAFE, UNREADABLE)}
    if blocking:
        detail = ", ".join(f"{k}: {v}" for k, v in blocking.items())
        raise ValueError(f"refusing to write updater units — existing unit(s) are not "
                         f"provably this deployment's: {detail}. Resolve them manually first.")
    import tempfile
    user_dir.mkdir(parents=True, exist_ok=True)
    actions = []
    changed = False
    for kind in ALL_UNITS:
        if verdicts[kind] == OK:
            actions.append((kind, "unchanged"))
            continue
        text = render(kind, root, checkout, venv)
        # Stage to a UNIQUE, exclusive temp name (mkstemp -> O_EXCL, no collision/race), flush+fsync
        # the bytes, then atomically replace. On ANY failure the temp is removed so no partial unit
        # is left behind.
        fd, tmp = tempfile.mkstemp(dir=str(user_dir), prefix=f".{kind}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, str(user_dir / kind))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        changed = True
        actions.append((kind, "written" if verdicts[kind] == MISSING else "restored"))
    # fsync the unit DIRECTORY so the renames survive a crash (durable, not just atomic).
    if changed:
        try:
            dfd = os.open(str(user_dir), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    return actions


# --------------------------------------------------------------------------- CLI (install.sh)

def _main(argv: list[str]) -> int:
    # `python -m lhpc.core.updater_units render <kind> <root> <checkout> <venv>` — install.sh
    # emits the exact canonical unit through the fresh venv (no heredoc duplication).
    if len(argv) == 6 and argv[1] == "render":
        import sys
        sys.stdout.write(render(argv[2], argv[3], argv[4], argv[5]))
        return 0
    # `... verify-file <kind> <file> <root>` — the verdict for one unit file (uninstall.sh).
    if len(argv) == 5 and argv[1] == "verify-file":
        import sys
        from pathlib import Path
        sys.stdout.write(verify_file(Path(argv[3]), argv[2], argv[4]) + "\n")
        return 0
    # `... verify-set <root>` — is EVERY managed unit byte-for-byte canonical?
    # Run as a SUBPROCESS after an update so the check uses the NEW checkout's
    # templates: an in-process check runs the pre-update code already imported into
    # the running interpreter and cheerfully approves the old units.
    if len(argv) == 3 and argv[1] == "verify-set":
        import os
        import sys
        from pathlib import Path
        root = argv[2]
        _r, checkout, venv = deployment_paths(root)
        user_dir = Path(os.path.expanduser("~")) / ".config" / "systemd" / "user"
        bad = {k: verify(user_dir, k, root, checkout, venv) for k in ALL_UNITS}
        bad = {k: v for k, v in bad.items() if v != OK}
        if bad:
            sys.stdout.write("; ".join(f"{k}: {v}" for k, v in sorted(bad.items())) + "\n")
            return 1
        sys.stdout.write("ok\n")
        return 0
    import sys
    sys.stderr.write("usage: python -m lhpc.core.updater_units "
                     "render <kind> <root> <checkout> <venv> | verify-file <kind> <file> <root> | "
                     "verify-set <root>\n")
    return 2


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv))
