"""Controller self-update orchestration + updater integration (helper units, markers, promote).

Mixin of ControllerService (state/constants on the facade). Adapters import lhpc.core.services only."""
from __future__ import annotations

import contextlib
import json
import os
from os.path import exists as _op_exists
from os.path import join as _op_join
from typing import ClassVar

from . import proxy_rerender, reslock, stackupdates
from .paths import ENV_RUNTIME_ROOT, PathContainmentError
from .service_base import ActionResult, _proc_ceased, _proc_start_time, _StopRun
from .snapshot_memo import invalidates_snapshot

_RETRY = "lhpc self-update --apply"
# The transient unit nginx's pre-start runs the unit repair in; a fixed name, so a second start while one runs is
# refused by systemd.
_REPAIR_START_UNIT = "lhpc-unit-repair-start"
_WRITABLE = " is group/other-writable"


class _FWAbort(Exception):
    """A refusal before the checkout moves (firewall preflight, the console stop, a follow-up marker)."""
    def __init__(self, result):
        self.result = result


def _with_origin(res: ActionResult, line: str) -> ActionResult:
    """`res` with where updates come from (`selfupdate.origin_info`'s line) as its last detail."""
    import dataclasses as _dc
    return _dc.replace(res, details=[*res.details, line]) if line else res


def _identity_remedy(reason: str, root, spec) -> tuple[list[str], list[str]]:
    """(next_commands, details) for an unsafe controller identity, chosen by the cause
    `controller_identity_live` names in `reason`. Text only: the refusal does not change."""
    from .selfupdate import redact_url
    checkout = f"{root}/src/loraham-pi-control"
    # The official URL is shown (in the command too) without its userinfo, as everywhere.
    branch, remote = getattr(spec, "branch", "main"), redact_url(getattr(spec, "remote", ""))
    if reason == "checkout is in detached HEAD" or reason.startswith("checkout branch "):
        return ([f"git -C {checkout} switch {branch}", _RETRY],
                [f"  the checkout is off its branch {branch}; git refuses the switch while it "
                 "would overwrite a change in the checkout — the box's operator commits or "
                 "removes that change first"])
    if reason == "checkout has no origin remote":
        return ([f"git -C {checkout} remote add origin {remote}", _RETRY],
                [f"  the checkout has no origin; lhpc updates from {remote}"])
    if reason.endswith(_WRITABLE):
        label = reason[:-len(_WRITABLE)]
        path = {"runtime root": f"{root}", "src": f"{root}/src"}.get(label, checkout)
        return [f"chmod go-w {path}", _RETRY], []
    return [], [f"  nothing to run here — {reason}: not the layout install.sh makes; the box's "
                f"operator restores that layout (install.sh again), then runs `{_RETRY}`"]


def _linger_user() -> str:
    """This user's name for `loginctl enable-linger`; "" when it cannot be resolved."""
    import getpass
    try:
        return getpass.getuser()
    except Exception:
        return ""


def linger_command() -> str:
    """The command that lets this user's units start at boot without a login (`$USER` when the name is unknown)."""
    return f"loginctl enable-linger {_linger_user() or '$USER'}"


class SelfUpdateOpsMixin:

    # ============================================================================================
    # One-click self-update — ESCAPE-PROOF trigger. The running console cannot mutate its own code
    # (it holds the controller-runtime lock SHARED), and it has NO user-systemd bus (its unit
    # InaccessiblePaths=%t/bus %t/systemd/private). So the web writes an in-root request marker
    # under EXCLUSIVE admission; a static lhpc-selfupdate.path unit starts the sandboxed helper;
    # web stop/restart is declarative (Conflicts/After/OnSuccess/OnFailure). NOTHING here calls
    # systemctl except the OPERATOR-shell ops and the unit repair (also lhpc-unit-repair.service). See updater_units.py.
    # ============================================================================================
    _PIP_SYNC_TIMEOUT_S = 600.0
    _LOCK_WAIT_S = 30.0

    def controller_log_tail(self, source: str = "web", lines: int = 300):
        """Raw (path, lines) for the controller's OWN process logs — the lhpc-web / lhpc-selfupdate
        units log to on-disk FILES under logs/ (StandardOutput=append:), so the GUI reads them
        the same way as the nginx logs (the box's user journal is not reliably populated). `source`
        selects the file: 'web', 'selfupdate' or 'boot-restore'; any other source yields ("", []). Same
        containment-safe, O_NOFOLLOW, bounded read as `webserver_log_tail`; never raises into GET."""
        from . import runtime_fs, updater_units
        # EXPLICIT immutable source map — an unknown source is rejected (empty result), never
        # silently aliased to the web log.
        const = {"web": updater_units.WEB_LOG_REL,
                 "selfupdate": updater_units.HELPER_LOG_REL,
                 "boot-restore": updater_units.BOOT_RESTORE_LOG_REL}.get(source)
        if const is None:
            return "", []
        try:
            n = max(1, min(int(lines), 5000))                 # clamp to a sane bounded range
        except (TypeError, ValueError):
            n = 300
        try:
            p = self._paths.under(*const)
        except PathContainmentError:
            return "", []
        if p.is_symlink() or (p.exists() and not p.is_file()):
            return str(p), []
        return str(p), runtime_fs.tail(self._paths, p, n)

    # ---- self-update (lhpc's own version/head/upstream) ----------------------

    def self_update_status(self) -> dict:
        """Cached, NETWORK-FREE self-update view for the footer/pages (reads the state marker only —
        never git, never network, safe for GET). A one-click run that could only not refresh the units shows
        its own failure while a state is recorded, and its outcome without that failure once none is: only a
        successful repair clears `units-stale`."""
        from . import selfupdate
        view = selfupdate.status_view(self._paths)
        if (last := view["last_apply"]) and last.get("after_units") and not self.self_update_incomplete()[0]:
            view["last_apply"] = {**last, **last["after_units"]}
        return view

    def controller_status(self) -> dict | None:
        """Cached-only presentation of the controller (its OWN checkout) as a distinct
        NON-stack row for CLI status + the dashboard. Returns None if no controller is
        declared. Reads the cached self-update envelope ONLY — NO git, NO network, NO live
        identity check, NO blocking read (safe for GET). Points to `lhpc self-update`."""
        spec = self.controller()
        if spec is None:
            return None
        from . import selfupdate
        view = selfupdate.status_view(self._paths)        # cached envelope only
        return {
            "id": spec.id,
            "display_name": spec.display_name,
            "branch": spec.branch,
            "version": view.get("version", ""),
            "head_short": view.get("head_short", ""),
            "update_available": bool(view.get("update_available", False)),
            "identity": view.get("identity"),             # {ok, reason, checked_at} or None
            "origin_line": view.get("origin_line", ""),   # where updates come from (sanitized)
            "self_update_cmd": "lhpc self-update",
        }

    def controller_system_deps(self) -> list[dict]:
        """LHPC's OWN system/runtime dependencies (git, nginx, systemd, install-time tools, venv deps),
        grouped, each with presence + install command. The SINGLE source of truth for both the
        controller System-dependencies panel (/stacks) and `lhpc doctor`, so the two never drift.
        GET-SAFE: presence probes only — `shutil.which` / `System.fs.exists` / `importlib.util.find_spec`
        — never a subprocess (git/nginx/systemctl are NOT executed). ONE documented exception:
        the Power-controls entry consults the CACHED logind verdict (bounded busctl, at most
        one probe per minute — see its comment; a file probe cannot work there)."""
        import getpass as _getpass
        import importlib.util
        import shutil
        import sys

        from . import deps as _deps_mod
        from . import webserver as _ws
        # Python venv deps must be (re)installed into the SAME interpreter that runs LHPC — never a bare
        # `pip install` (wrong env / PEP-668). Version floors mirror pyproject.toml.
        _pipi = f"{sys.executable} -m pip install"
        fs = self._system.fs

        def have_cmd(cmd: str, *fallbacks: str) -> bool:
            # PATH first (a managed unit's PATH can be narrower than a shell), then safe absolute-path
            # fallbacks via the injectable fs.exists — NEVER executes the binary. No subprocess.
            return shutil.which(cmd) is not None or any(fs.exists(p) for p in fallbacks)

        def have_mod(mod: str) -> bool:
            try:
                return importlib.util.find_spec(mod) is not None
            except (ImportError, ValueError):
                return False

        return [
            {"title": "System packages (apt)", "deps": [
                {"what": "git", "required": True,
                 "satisfied": have_cmd("git", "/usr/bin/git", "/usr/local/bin/git"),
                 "install": "sudo apt install -y git",
                 "purpose": "self-update fast-forward, initial clone, source adoption"},
                {"what": "dbus-user-session", "required": True,
                 "satisfied": _deps_mod.user_bus_installed(fs),
                 "install": "sudo apt install -y dbus-user-session",
                 "purpose": "the user D-Bus the console's units need (without it they fail 226/NAMESPACE); "
                            "takes effect after a reboot or a new login"},
                {"what": "nginx", "required": False,
                 "satisfied": have_cmd("nginx", "/usr/sbin/nginx", "/usr/bin/nginx"),
                 "install": _ws.NGINX_INSTALL_CMD,
                 "purpose": "HTTPS + mTLS front-end — the console runs over loopback without it; "
                            "exposed/HTTPS access needs it"},
                {"what": "zstd", "required": False,
                 "satisfied": have_cmd("zstd", "/usr/bin/zstd", "/bin/zstd"),
                 "install": "sudo apt install -y zstd",
                 # OPTIONAL controller capability: without it the binary CHANNEL cannot unpack a
                 # published artifact (the source channels are unaffected), so its absence
                 # degrades one install path rather than blocking the controller.
                 "purpose": "unpack prebuilt binary artifacts (binary install channel)"},
                {"what": "nftables", "required": False,
                 "satisfied": have_cmd("nft", "/usr/sbin/nft", "/sbin/nft"),
                 "install": "sudo apt install -y nftables",
                 # OPTIONAL controller capability: absence degrades ONLY the managed firewall
                 # feature (its dashboard row reads "nftables not present"); no unrelated lhpc
                 # operation depends on it. Preinstalled on Raspberry Pi OS trixie.
                 "purpose": "managed firewall — closes stack ports lhpc cannot gate "
                            "(meshtasticd 4403/9443); the feature is unavailable without it"},
                {"what": "iw", "required": False,
                 "satisfied": have_cmd("iw", "/usr/sbin/iw", "/sbin/iw"),
                 "install": "sudo apt install -y iw",
                 # OPTIONAL: the AP watchdog retries the preferred Wi-Fi only when the AP
                 # provably has no associated station (iw station dump). Without it the
                 # automatic retry stays deferred; the console's Retry still works.
                 "purpose": "AP client detection — the automatic preferred-Wi-Fi retry runs "
                            "only while no client is connected to the box's AP"},
                {"what": "gpg", "required": False,
                 "satisfied": (have_cmd("gpg", "/usr/bin/gpg", "/bin/gpg")
                               and have_cmd("gpg-agent", "/usr/bin/gpg-agent", "/bin/gpg-agent")),
                 "install": "sudo apt install -y gpg gpg-agent",
                 # OPTIONAL: only a backup or restore with a password runs gpg. gpg-agent is only a
                 # Recommends of gpg, and without it gpg refuses the password (exit 2).
                 "purpose": "a backup with a password (lhpc backup --password)"},
                {"what": "systemd (systemctl, loginctl)", "required": False,
                 "satisfied": (have_cmd("systemctl", "/usr/bin/systemctl", "/bin/systemctl")
                               and have_cmd("loginctl", "/usr/bin/loginctl", "/bin/loginctl")),
                 # NOT installable by command: if systemctl/loginctl are absent this host is not systemd,
                 # and `apt install systemd` is not the fix. Explain instead of offering nonsense advice.
                 "install": "",
                 "note": "managed-service mode is unavailable here — provide systemd (boot the OS with "
                         "systemd / enable the `systemctl --user` session), or run without it: `lhpc web` "
                         "in the foreground now, then `lhpc self-update --repair-integration` once systemd "
                         "is available.",
                 "purpose": "the managed --user service + boot linger (only for managed-service mode)"},
            ]},
            {"title": "Install-time", "deps": [
                {"what": "python3 (>= 3.11)", "required": True,
                 "satisfied": have_cmd("python3", "/usr/bin/python3", "/usr/local/bin/python3"),
                 "install": "sudo apt install -y python3", "purpose": "the controller runtime"},
                {"what": "python3-venv", "required": True,
                 "satisfied": have_mod("venv") and have_mod("ensurepip"),
                 "install": "sudo apt install -y python3-venv",
                 "purpose": "builds the LHPC virtualenv (venv + ensurepip)"},
                {"what": "pip", "required": True, "satisfied": have_mod("pip"),
                 "install": "sudo apt install -y python3-pip",
                 "purpose": "editable install + venv sync on self-update"},
            ]},
            {"title": "Python venv dependencies (pip, in venv/lhpc)", "deps": [
                {"what": "flask", "required": True, "satisfied": have_mod("flask"),
                 "install": f"{_pipi} 'flask>=3,<4'", "purpose": "web console"},
                {"what": "waitress", "required": True, "satisfied": have_mod("waitress"),
                 "install": f"{_pipi} 'waitress>=3,<4'",
                 "purpose": "production WSGI server (no dev-server fallback)"},
                {"what": "cryptography", "required": True, "satisfied": have_mod("cryptography"),
                 "install": f"{_pipi} 'cryptography>=42'", "purpose": "all PKI (CA / cert / PKCS#12 / CRL)"},
            ]},
            # Network controls: emitted ONLY on AP-managed boxes (the lhpc-ap capability
            # gate) — a desktop never sees the entry at all. Same bootstrap:False leak
            # exclusion and cached-verdict probe rationale as the power entry below.
            *([{"title": "Network controls", "deps": [
                {"what": "Wi-Fi join authorization (polkitd + polkit rule)",
                 "required": False, "bootstrap": False,
                 "satisfied": self._network_authorized(),
                 "install": _deps_mod.network_rule_install_cmd(_getpass.getuser()),
                 "purpose": "the Apps page's Network panel (join Wi-Fi with AP fallback; "
                            "actions stay refused until this is installed)"},
            ]}] if self.network_supported() else []),
            # Time source: the copybox for an existing box (not on every PC). `bootstrap: False` for the same
            # reason as the rules below — it has its own (default-on) scaffold in
            # bootstrap-deps.sh and must never be folded into the generated script twice.
            # The NMEA refusal lives in `deps.time_source_offer`, not here, so every surface
            # that renders this inherits it; the controller already knows its own GPS source,
            # so nothing re-parses the config.
            *([{"title": "Time source", "deps": [
                {"what": "clock discipline (chrony + gpsd)",
                 "required": False, "bootstrap": False,
                 "satisfied": self._time_source_present(),
                 # the dependency row (dep_row) renders this command only when NOT satisfied, so what keeps
                 # the repair reachable is the per-run stamp: a setup that failed partway leaves
                 # the row unsatisfied and the command visible. The command itself is idempotent,
                 # and re-running it IS the documented repair.
                 "install": _deps_mod.time_source_offer(
                     self._gps_source_for_offer(), _getpass.getuser())[1],
                 "purpose": "a Pi has no battery-backed clock; chrony sets it from NTP, or from "
                            "GPS when nothing better is reachable. Re-running the command below "
                            "is also the repair when setup failed partway"},
            ]}] if _deps_mod.time_source_wanted(self._system.fs) else []),
            {"title": "Power controls", "deps": [
                # `bootstrap: False` — this copybox embeds THIS box's username and has its own
                # dedicated (opt-out) scaffold in bootstrap-deps.sh, so `_declared_dep_scopes`
                # must never fold it into the generated script. `satisfied` is the CACHED
                # logind CanReboot verdict (see `_power_authorized`) — the ONE deliberate
                # exception to this method's no-subprocess rule (bounded busctl, at most one
                # per minute while unauthorized, cached permanently once yes): a file-presence
                # probe CANNOT work here — Debian ships /etc/polkit-1/rules.d 0750 root:polkitd,
                # unreadable to this process even when the rule is correctly installed.
                {"what": "reboot/shutdown authorization (polkitd + polkit rule)",
                 "required": False, "bootstrap": False,
                 "satisfied": self.power_supported(),
                 "install": _deps_mod.power_rule_install_cmd(_getpass.getuser()),
                 "purpose": "Home's Reboot / Shut down buttons (logind authorization; "
                            "buttons stay hidden until this is installed)"},
            ]},
            {"title": "Clock controls", "deps": [       # as the Power row above: polkit's verdict, cached
                {"what": "time sync and clock authorization (polkitd + polkit rule + save unit)",
                 "required": False, "bootstrap": False,
                 "satisfied": self.clock_supported(),
                 "install": _deps_mod.clock_rule_install_cmd(_getpass.getuser()),
                 "purpose": "the Time page's buttons: switch NTP/GPS on or off and set the clock "
                            "(buttons stay hidden until this is installed)"},
            ]},
        ]

    def _gps_source_for_offer(self) -> str:
        """The configured GPS source, for the copybox decision only. Defensive because this
        method is also called in contexts that have no real runtime root (the README drift
        check builds one from a plain string), and a dependency LISTING must never be the thing
        that raises.

        A failure returns the UNKNOWN sentinel, not "". Those are different states: "" is an
        absent [gps] section, which legitimately means `auto` and is the fresh-image case;
        unknown means ownership cannot be determined, and `time_source_offer` refuses to render
        an installable command for it."""
        from . import deps as _d
        try:
            return self.config().gps.source or ""
        except Exception:
            return _d.TIME_SOURCE_SOURCE_UNKNOWN

    def _time_source_present(self) -> bool:
        """Are the time source's own files on this box? File reads only, no subprocess.

        The witness is `TIME_SOURCE_STAMP_PATH`, which the setup REMOVES before it touches
        anything and writes only after its verdict passes — so it means "the most recent run
        completed", not "a run once completed". /usr/lib/clock-epoch cannot serve here: it is a
        persistent boot floor by design, so after one good install it survives every later failed
        re-run, and re-running bootstrap is the documented recovery path. Reporting satisfied then
        hides the repair copybox (the dependency row, dep_row, renders it only when NOT satisfied), which
        is exactly when the operator needs it.

        A chrony installed by someone else, without our refclock, is still NOT this feature.
        Whether the daemons are actually healthy is `lhpc doctor`'s question and the setup's own
        loud nonzero exit; this row only says whether the files are there.
        """
        from . import deps as _deps_mod
        try:
            fs = self._system.fs
            # The fake-hwclock default is LHPC's own file, written by the same setup: a box without
            # it gets the repair offered in its row.
            return (fs.exists(_deps_mod.CHRONY_DROPIN_PATH)
                    and fs.exists(_deps_mod.FAKE_HWCLOCK_DEFAULT_PATH)
                    and fs.exists(_deps_mod.TIME_SOURCE_STAMP_PATH))
        except Exception:
            return False

    def _official_remote(self) -> str:
        """The manifest's `[controller].remote` (the official repo), "" when no controller is declared."""
        return getattr(self.controller(), "remote", "") or ""

    @invalidates_snapshot
    def self_update_check(self) -> ActionResult:
        """Explicit upstream freshness check (NETWORK: `git fetch`) — refreshes the cached marker so
        the footer/pages reflect it. Serialized with apply through the self-update lock: if an apply is
        in progress it DEFERS (nonfatal) with the last cached status instead of racing its refs/cache.
        Fail-soft. Every answer ends with where updates come from (the cached `origin_line`)."""
        res = self._self_update_check()
        return _with_origin(res, (res.data or {}).get("origin_line", ""))

    def _self_update_check(self) -> ActionResult:
        from . import selfupdate
        try:
            with selfupdate.update_lock(self._paths):
                # Embed the LIVE controller-identity verdict into the SAME atomic envelope
                # write (a separate field could be dropped by a later refresh). GET/status
                # then renders the cached verdict only.
                identity = self.controller_identity_live() if self.controller() else None
                view = selfupdate.refresh_cache(self._system, self._paths, identity=identity,
                                                official=self._official_remote())
        except selfupdate.SelfUpdateBusy:
            view = selfupdate.status_view(self._paths)        # no fetch, no cache write
            return ActionResult(True, "A self-update is in progress — showing the last known status.",
                                data={**view, "deferred": True})
        except selfupdate.UpdateLockError:
            return ActionResult(False, "Could not check upstream (unsafe runtime state).",
                                data=selfupdate.status_view(self._paths),
                                details=["  nothing to run here — lhpc could not open its lock "
                                         "file under state/locks/: a filesystem error, or a path "
                                         "there that is a symlink or escapes the runtime root; "
                                         "the box's operator checks state/locks/, then retries"])
        if not view["is_git"]:
            return ActionResult(False, "Self-update is unavailable (lhpc is not a git checkout).",
                                data=view,
                                details=["  nothing to run here — lhpc is installed without git "
                                         "(a copied folder or a package); only an install made by "
                                         "install.sh can self-update — the box's operator "
                                         "reinstalls it that way"])
        if not view["have_upstream"]:
            return ActionResult(False, f"Could not reach upstream: {view.get('upstream_error', '')}.",
                                data=view,
                                next_commands=["lhpc self-update"])
        if view["update_available"]:
            msg = (f"Update available — upstream {view['upstream_head_short']}"
                   f" (v{view['upstream_version'] or '?'}).")
            if view.get("ff_blocked"):
                msg += (" — local HEAD is not an ancestor of the current upstream; a normal "
                        "fast-forward update will be REFUSED. Review the divergence, then use "
                        "`--overwrite` (or the web confirmation) to reset onto upstream.")
            return ActionResult(True, msg, data=view)
        if (behind := selfupdate.venv_unsynced(selfupdate.repo_root())):
            msg = ("The checkout is up to date, but the venv could not be verified against it — "
                   "`lhpc self-update --apply` re-syncs it." if behind == selfupdate.VENV_UNKNOWN
                   else f"The checkout is up to date, but the venv is not synced to it ({behind}).")
            return ActionResult(True, msg, data={**view, "venv_unsynced": True},
                                next_commands=["lhpc self-update --apply"])
        return ActionResult(True, "Up to date.", data=view)

    @invalidates_snapshot
    def self_update_apply(self, *, force: bool = False, stop_console=None) -> ActionResult:
        """Apply the update as ONE serialized, fail-closed transaction (the interprocess self-update
        lock covers fetch/ref resolution, merge/reset/clean and cache writes). BLOCKED while an lhpc
        job is active; a concurrent apply returns 'busy' with zero mutation. A DIRTY tree is refused
        unless `force=True`. Saved configuration is never changed: a value saved equal to an old
        default keeps that value. Cleanup failure on force is a truthful partial."""
        from . import reslock, selfupdate
        from .service_base import AdmissionRefused, admission_refusal
        # LOCK ORDER: (1) task admission FIRST — held across the WHOLE mutation so no task can be
        # reserved/spawned/started while the checkout + venv are changing; (2) controller-runtime +
        # self-update locks. `_admission_guard`'s strict check ALSO enforces "direct/operator apply
        # requires the request state ABSENT" (a pending/in-flight/malformed request blocks) and refuses
        # during an uninstall — with zero mutation. An already-admitted task -> typed busy.
        try:
            with self._admission_guard("self-update-apply"):
                # Re-run ALL authoritative blocker checks AFTER admission is held (nothing can have
                # started a job/auto-install/HMAC in the acquisition window).
                blk = self._self_update_blockers()
                if blk:
                    return ActionResult(False, f"Self-update blocked: {blk[0]} — resolve it before "
                                        "self-updating.", data={f"blocked_by_{blk[1]}": True},
                                        details=["  wait for that work to finish (or recover it "
                                                 "on its page in the console), then retry"],
                                        next_commands=["lhpc self-update --apply"])
                # LIVE identity gate (recomputed here, NEVER trusting the cache): only a genuinely
                # UNSAFE self-hosted checkout blocks apply before any mutation.
                if self.controller() is not None:
                    idv = self.controller_identity_live()
                    if idv.get("status") == "unsafe":
                        cmds, why = _identity_remedy(idv["reason"], self._paths.runtime_root,
                                                     self.controller())
                        return ActionResult(False, f"Self-update blocked: unsafe controller identity "
                                            f"({idv['reason']}). No changes were made.",
                                            data={"identity_unsafe": True, "identity": idv},
                                            next_commands=cmds, details=why)
                # controller-runtime EXCLUSIVE (so the running web server, holding it SHARED, can never
                # have its source mutated underneath it), THEN the self-update lock. Both non-blocking.
                if stop_console is None:
                    with (selfupdate.controller_runtime_lock(self._paths, exclusive=True),
                          selfupdate.update_lock(self._paths)):
                        return self._self_update_locked(force)
                # The operator flow: `stop_console` stops a running console and takes the lock EXCLUSIVE into the
                # flow's own stack only right before the first change (`_self_update_locked`'s hook), so a refusal or
                # a no-op leaves the console alone. Lock order here: self-update, then controller-runtime — both
                # non-blocking (busy, never a deadlock), and the held admission already excludes the one-click helper.
                with selfupdate.update_lock(self._paths):
                    return self._self_update_locked(force, before_advance=stop_console)
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except reslock.ResourceBusy as busy:
            return ActionResult(False, busy.message("A task is starting right now — try the "
                                "update again shortly."), data={"contended": True},
                                next_commands=["lhpc self-update --apply"])
        except selfupdate.ControllerRuntimeBusy:
            return ActionResult(
                False, "lhpc-web.service is running — stop it, update, then start it again.",
                details=["(or just click 'Update now' in the web console — it does all this)"],
                next_commands=["systemctl --user stop lhpc-web",
                               "lhpc self-update --apply",
                               "systemctl --user start lhpc-web"],
                data={"web_running": True})
        except selfupdate.ControllerRuntimeLockError:
            return ActionResult(False, "Could not acquire the controller-runtime lock (unsafe runtime "
                                "state) — aborting without changes.", data={"lock_error": True},
                                details=["  nothing to run here — lhpc could not open its lock "
                                         "file under state/locks/: a filesystem error, or a path "
                                         "there that is a symlink or escapes the runtime root; "
                                         "the box's operator checks state/locks/, then retries"])
        except selfupdate.SelfUpdateBusy:
            return ActionResult(False, "A self-update is already in progress — try again shortly.",
                                data={"busy": True},
                                next_commands=["lhpc self-update --apply"])
        except selfupdate.UpdateLockError:
            return ActionResult(False, "Could not acquire the self-update lock (unsafe runtime state) "
                                "— aborting without changes.", data={"lock_error": True},
                                details=["  nothing to run here — lhpc could not open its lock "
                                         "file under state/locks/: a filesystem error, or a path "
                                         "there that is a symlink or escapes the runtime root; "
                                         "the box's operator checks state/locks/, then retries"])

    _UNITS_REPAIRED = "systemd units installed again: "      # the detail of a refresh that repaired them
    _UNITS_CHECKED = "units not canonical: "                 # the check's own list of verdicts

    def _refresh_units_post_update(self):
        """The managed units after an update, judged and repaired by the NEW checkout in its own process: the
        running interpreter still holds the PRE-update `updater_units`. Returns (ok, detail).

        Units that are not provably this deployment's are someone else's files: left alone, and the update is
        not blamed for them. No unit at all (`install.sh --no-service`): none is added. Right units with no state
        recorded: nothing is written. Else an operator's shell records `units-stale` FIRST, so a crash leaves it
        visible, and starts `lhpc _units-repair` under its own admission (the held lock's descriptor passed on);
        only its success clears that record. The one-click helper cannot write units: it ends `units-stale`, and
        `lhpc-unit-repair.service` runs that command next. A record nobody can read is kept, nothing repaired."""
        import subprocess
        import sys as _sys

        from . import selfupdate, updater_units
        try:
            integ = self.updater_integration()
            if not all(v in (updater_units.OK, updater_units.COMPATIBLE, updater_units.MISSING,
                             updater_units.MODIFIED_OURS) for v in (integ.get("per_unit") or {}).values()):
                return True, "units not this deployment's — left untouched"
            if updater_units.none_installed(integ.get("per_unit") or {}):
                return True, "no units installed (an install without the service): none added"
        except Exception as exc:
            return True, f"integration state unavailable ({type(exc).__name__}) — units left untouched"
        root = str(self._paths.runtime_root)
        _r, _checkout, venv = updater_units.deployment_paths(root)
        py = _op_join(venv, "bin", "python")
        if not _op_exists(py):
            py = _sys.executable
        stale = ""
        try:                                              # held to the helper's budget, like every step
            chk = selfupdate.run_within([py, "-m", "lhpc.core.updater_units", "verify-set", root], 60)
            if chk.returncode != 0:                       # its verdicts whole (eight units at most): all are judged
                out = (chk.stdout or chk.stderr or "").strip()
                stale = self._UNITS_CHECKED + ((out if chk.stdout else out[:140]) or "no answer")
        except (OSError, subprocess.SubprocessError) as exc:
            stale = f"unit verification could not run: {exc}"[:160]
        state, _what = self.self_update_incomplete()
        if not stale and state in ("", "recovery-required"):
            return True, "units canonical"
        stale = stale or f"an earlier update ended {state}"
        if state == "recovery-required" or integ.get("request") == "in_flight":
            return False, stale                           # `_incomplete_outcome` names it; the helper only verifies
        if self._incomplete_mark("units-stale", "the unit refresh has not finished"):
            return False, stale                           # no record, no repair: `_incomplete_outcome` says why
        fd = getattr(self._lock_state, "admission_fd", None)  # the child runs under this update's admission
        argv = [py, "-m", "lhpc", "_units-repair", "--root", root] + ([] if fd is None else ["--lock-fd", str(fd)])
        try:
            rep = selfupdate.run_within(argv, 120, pass_fds=() if fd is None else (fd,))
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"the unit repair could not run or did not finish ({type(exc).__name__})"
        said = ((rep.stdout or rep.stderr or "").strip().splitlines() or ["no output"])[-1][:300]
        if rep.returncode == 0 and (left := self.self_update_incomplete()[0]):    # its clear is the proof, not its exit
            return False, f"the unit repair ended, but the record still reads {left}"
        return rep.returncode == 0, said if rep.returncode else self._UNITS_REPAIRED + said

    @staticmethod
    def _source_advanced(res: ActionResult) -> bool:
        """THE one test both self-update paths (operator `_apply_and_sync` and the one-click helper)
        use for "the checkout moved, so sync the venv and refresh the units". A forced update whose
        `reset --hard` succeeded but whose `git clean` failed HAS advanced (`cleanup_failed`, set only
        after a successful reset in `apply_update`), though its result is a truthful ok=False."""
        return (res.ok or bool(res.data.get("cleanup_failed"))) and not res.data.get("already")

    # The one-click helper's unit restarts the console itself (OnSuccess=/OnFailure=lhpc-web.service,
    # updater_units), so its cleanup-only partial must not ask for a restart that already happened.
    _ONECLICK_CLEANUP_SUMMARY = ("Update aligned to upstream, but some untracked files could NOT be "
                                 "removed — delete them manually; the console restarts automatically.")

    # Kept on a later failure's summary, so the manual remedy for the leftovers is not lost.
    _CLEANUP_NOTE = " Also delete the untracked files the update could not remove."

    def _with_cleanup_note(self, res: ActionResult, summary: str) -> str:
        return summary + self._CLEANUP_NOTE if res.data.get("cleanup_failed") else summary

    def _apply_and_sync(self, force: bool, stop_console=None) -> ActionResult:
        """Apply the source update, then — ONLY on a REAL advance — sync the editable venv install with the SAME
        `sys.executable -m pip install -e <repo-root>` the managed helper runs (a dependency change never leaves the
        install unusable). MUST be called with task admission HELD (the operator flow, the one-click unit), so nothing
        starts between apply and sync. A no-op/already-current or failed/refused apply runs NO pip. A real advance
        carries `update_applied=True`; a pip failure `ok=False` + `venv_sync_failed=True`, the apply data kept.
        `stop_console` (the operator flow): stops a running console and holds the controller-runtime lock EXCLUSIVE
        right before the first change — see `self_update_apply`; None once done, else the refusal."""
        import dataclasses as _dc
        import sys as _sys
        import time as _time

        from . import selfupdate
        res = self.self_update_apply(force=force, stop_console=stop_console)
        if not (self._source_advanced(res) or self._resumes_sync(res)):
            return res                                        # no-op / already-current / failed / refused
        if stop_console is not None and (refused := stop_console()) is not None:
            return refused                    # a resumed sync changes the console's venv: stopped + locked first (done if advanced)
        res = _dc.replace(res, data={**res.data, "update_applied": True})   # a real source advance
        root = selfupdate.repo_root()
        if root is not None:
            t0 = _time.monotonic()
            pip = selfupdate.venv_sync(self._system.runner, _sys.executable, root, self._PIP_SYNC_TIMEOUT_S, lambda:
                self._incomplete_outcome(res, "venv-unsynced", "the update was stopped before the unit refresh")[0])
            res = _dc.replace(res, data={**res.data, "pip_sync_s": _time.monotonic() - t0})
            if pip.returncode != 0:
                detail = selfupdate._summarize_output(pip.stderr or pip.stdout)
                # Named and recorded, or — the record not written — the cause and the command
                # to run by hand (`_incomplete_outcome`); ok=False either way.
                summary, nxt, extra = self._incomplete_outcome(
                    res, "venv-unsynced",
                    "the venv sync FAILED" + (f" ({detail})" if detail else ""))
                return _dc.replace(res, ok=False, summary=summary, next_commands=nxt,
                                   data={**res.data, "venv_sync_failed": True, **extra})

        # The managed units: a changed unit TEMPLATE leaves the installed unit non-canonical, and boot restore
        # cannot repair it (ProtectHome=read-only), so the updater that caused the drift leaves them canonical.
        # Only when they are provably ours; no restart here (the update flow owns it).
        ok_units, unit_detail = proxy_rerender.after_advance(self)   # units, then the proxies' re-render
        res = _dc.replace(res, data={**res.data, "units_refreshed": ok_units,
                                     "units_refresh_detail": unit_detail})
        if not ok_units:
            # VISIBLE, not buried in data: a successful-looking update that left stale
            # units disables boot restore, and the operator has no reason to suspect it.
            summary, nxt, extra = self._units_stale_outcome(res, unit_detail)
            if extra.get("state"):                        # recorded: what the one-click run shows once repaired
                extra["after_units"] = {"ok": bool(res.ok), "summary": (
                    self._ONECLICK_CLEANUP_SUMMARY if res.data.get("cleanup_failed") else res.summary)}
            res = _dc.replace(
                res, ok=False, data={**res.data, "reason": "units-refresh-failed", **extra},
                next_commands=nxt,
                summary=summary)
        else:
            if unit_detail.startswith(self._UNITS_REPAIRED):
                res = _dc.replace(res, details=[*res.details, unit_detail])
            # Only now is the update finished: `venv-unsynced` stays recorded until the units are refreshed
            # too, so an interruption in between leaves a record the next `--apply` resumes from (`_resumes_sync`).
            # `units-stale` is not cleared here: only a successful repair does that.
            res = self._incomplete_clear(res, "venv-unsynced")
        return res

    def _with_stack_updates(self, res: ActionResult) -> ActionResult:
        """After a synced advance: `res` with the stacks that have an update (`_stacks_with_an_update`); every other
        result unchanged. Advisory, so the operator flow runs it after its locks are let go and the console is started
        again (never while it is down); the one-click unit before it records the outcome (its record carries it)."""
        import dataclasses as _dc
        import sys as _sys
        if not res.data.get("update_applied") or res.data.get("venv_sync_failed"):
            return res
        if line := self._stacks_with_an_update(_sys.executable):
            res = _dc.replace(res, details=[*res.details, line], data={**res.data, "stack_updates": line})
        return res

    def _stacks_with_an_update(self, python: str) -> str:
        """ONE run of the NEW code's `lhpc source-check --json` (this process: the old code) names the stacks of each
        `SWEEP_LINES` list, or that it cannot finish (timed out, exit not 0/1, a list missing). Never touches a stack."""
        r = self._system.runner.run([python, "-m", "lhpc", "source-check", "--json"], 60.0,
                                    env={ENV_RUNTIME_ROOT: str(self._paths.runtime_root)})
        try:
            data = json.loads(r.stdout or "")["data"] if not r.timed_out and r.returncode in (0, 1) else None
        except (ValueError, KeyError, TypeError):
            data = None
        if isinstance(data, dict) and all(isinstance(data.get(k), list) and all(isinstance(s, str) for s in data[k])
                                          for _line, k in stackupdates.SWEEP_LINES):
            return " ".join(line.format(", ".join(data[k])) for line, k in stackupdates.SWEEP_LINES if data[k])
        why = "timed out after 60 s" if r.timed_out else f"failed (exit {r.returncode})"
        return f"Could not list the stacks with an update: `lhpc source-check` {why}."

    @invalidates_snapshot
    def self_update_apply_operator(self, *, force: bool = False) -> ActionResult:
        """OPERATOR-CONTEXT `lhpc self-update --apply`: WARN-then-DO under a CONTINUOUSLY-held task
        admission lock. If the managed web console is running it holds the controller-runtime lock
        SHARED, so we STOP lhpc-web right before the first change (after every gate and read-only check),
        apply + sync the venv, then START it again — ONLY if this apply asked for the stop (also when that stop
        timed out, was interrupted, or the apply raised): a refusal or a no-op leaves the running console alone.
        The controller-runtime lock is held EXCLUSIVE from right before the first change through the venv sync
        and the unit refresh, and let go just before the start. When the console is NOT
        running we STILL apply AND sync the venv (a dependency change must never leave it unusable) — the
        only difference is no service control. Admission is NEVER released between apply and sync in
        either case. REFUSES inside a managed unit (a managed process must never drive systemctl)."""
        import os as _os

        from . import reslock, updater_units
        from .service_base import AdmissionRefused, admission_refusal
        if _os.environ.get("INVOCATION_ID"):
            return ActionResult(False, "refusing to stop/start services from a managed unit — run "
                                "`lhpc self-update --apply` from an interactive operator shell",
                                data={"reason": "managed-unit"},
                                next_commands=["lhpc self-update --apply"])
        if (why := updater_units.update_refusal(self.updater_integration())):
            return ActionResult(False, why, data={"integration": "compatible"},
                                next_commands=["lhpc self-update --repair-integration"])
        _S = 30.0
        act = self._system.runner.run(
            ["systemctl", "--user", "is-active", "--quiet", updater_units.WEB_UNIT], _S)
        web_active = (not getattr(act, "not_found", False)) and act.returncode == 0
        try:
            with self._admission_guard("self-update-operator"), contextlib.ExitStack() as held:
                stop_requested, locked = [], []

                def stop_console():
                    """Idempotent, right before the first change or the resumed sync: a running console stopped, then
                    the lock EXCLUSIVE in `held`. None to go on, else the refusal (nothing was changed)."""
                    if web_active and not stop_requested:
                        stop_requested.append(True)   # first: systemd may take a stop that times out or is interrupted
                        stop = self._system.runner.run(["systemctl", "--user", "stop", updater_units.WEB_UNIT], _S)
                        if getattr(stop, "not_found", False) or stop.returncode != 0:
                            return ActionResult(False, "could not stop lhpc-web.service — stop it manually then retry",
                                                next_commands=["systemctl --user stop lhpc-web",
                                                               "lhpc self-update --apply",
                                                               "systemctl --user start lhpc-web"],
                                                data={"stop_failed": True})
                    if not locked and (refused := self._runtime_lock_exclusive(held)) is not None:
                        return refused
                    locked.append(True)
                    return None

                def restart():                        # only if this apply asked for the stop: "ok", "failed", "unverified"
                    try:                              # a 2nd Ctrl-C or a launch error: the restart is not established
                        start = self._system.runner.run(["systemctl", "--user", "start", updater_units.WEB_UNIT], _S)
                        if getattr(start, "not_found", False) or start.returncode != 0:
                            return "failed"
                    except BaseException:
                        return "failed"
                    try:
                        return "ok" if self._web_answers() else "failed"
                    except KeyboardInterrupt:         # started, its answer not waited for: it may still come up
                        return "unverified"
                    except BaseException:             # the wait itself failed (a socket error): not established
                        return "failed"
                try:
                    res = self._apply_and_sync(force, stop_console)   # admission still held; venv synced here
                except BaseException as exc:
                    held.close()
                    if not stop_requested or (outcome := restart()) == "ok":
                        raise
                    # The operator still learns the console is down: the interruption is named, not lost.
                    why = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                    said = "did NOT restart" if outcome == "failed" else "was started, its restart not verified"
                    return ActionResult(False, f"The update stopped ({why}) — AND lhpc-web {said}. "
                                        "Recover with: systemctl --user start lhpc-web.service",
                                        data={"web_restart_failed": True, "interrupted": type(exc).__name__},
                                        next_commands=["systemctl --user start lhpc-web.service", "lhpc status"])
                held.close()                                  # let go right before the console starts again
                if not web_active:
                    return self._operator_outcome(self._with_stack_updates(res), restarted=False)
                if not stop_requested:
                    return res                                # a refusal or a no-op: console untouched
                if (outcome := restart()) == "unverified":
                    cut = KeyboardInterrupt()
                    cut.add_note("lhpc-web was started again; its restart was not verified — check: "
                                 "systemctl --user status lhpc-web.service")
                    raise cut
                res = self._with_stack_updates(res)           # advisory: after the restart, whatever its outcome
                if outcome == "failed":
                    # A failed REQUIRED restart is ALWAYS ok=False (the console is unavailable). Distinguish
                    # partial success: the source update may have applied (update_applied) — preserve that
                    # AND any venv_sync failure. The summary gives the exact recovery command, no raw output.
                    return ActionResult(False, res.summary + "  — AND lhpc-web did NOT restart. Recover "
                                        "with: systemctl --user start lhpc-web.service",
                                        details=tuple(res.details),
                                        data={**dict(res.data), "web_restart_failed": True,
                                              "update_applied": bool(res.data.get("update_applied"))},
                                        next_commands=["systemctl --user start lhpc-web.service"])
                return self._operator_outcome(res, restarted=True)
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except reslock.ResourceBusy as busy:
            return ActionResult(False, busy.message("A task is starting right now — retry the "
                                "update."), data={"contended": True},
                                next_commands=["lhpc self-update --apply"])

    @staticmethod
    def _without_restart_advice(res: ActionResult) -> list:
        """The result's details without the apply's restart advice (both flows restart the console themselves)."""
        instr = res.data.get("restart") or {}
        done = {instr.get("note", ""), "Restart the web console to load the new version:",
                "Restart the web console after cleaning up:"}
        done |= {"  " + c for c in instr.get("commands", ())}
        return [d for d in res.details if d and d not in done]

    @classmethod
    def _oneclick_outcome(cls, res: ActionResult) -> ActionResult:
        """The one-click unit restarts the console itself (OnSuccess=/OnFailure=): a finished advance asks for nothing,
        its cleanup-only partial says so (`_ONECLICK_CLEANUP_SUMMARY`); every advance drops the restart advice."""
        import dataclasses as _dc
        if not res.data.get("update_applied"):
            return res
        if res.data.get("units_refreshed") and not res.data.get("record_not_cleared"):
            return _dc.replace(res, details=cls._without_restart_advice(res), next_commands=[],
                               summary=cls._ONECLICK_CLEANUP_SUMMARY if res.data.get("cleanup_failed") else res.summary)
        return _dc.replace(res, details=cls._without_restart_advice(res))

    @classmethod
    def _operator_outcome(cls, res: ActionResult, *, restarted: bool) -> ActionResult:
        """Replace the request path's advice with what this flow did; a named state keeps its command."""
        import dataclasses as _dc

        from . import selfupdate
        partial = bool(res.data.get("cleanup_failed"))
        finished = res.ok or partial
        if not res.data.get("update_applied") or (not finished and res.data.get("venv_sync_failed")):
            return res
        details = cls._without_restart_advice(res)
        details.append("The web console was restarted on the new version." if restarted else
                       "The web console is not running; it loads the new version when started.")
        if not finished:
            return _dc.replace(res, details=tuple(details))
        summary = "Update applied." if res.summary == selfupdate.APPLIED_RESTART_MESSAGE else res.summary
        if partial and res.summary == res.data.get("message"):
            # The restart advice in apply_update's partial message is already done here.
            summary = ("Update applied, but some untracked files could NOT be removed — delete them "
                       "manually (no restart needed).")
        return _dc.replace(res, summary=summary, details=tuple(details), next_commands=[])

    _WEB_UP_S = 60.0

    def _web_socket_path(self) -> str:
        from .webserver import WAITRESS_SOCK
        return str(self._paths.under(*WAITRESS_SOCK))

    def _web_answers(self) -> bool:
        """After `systemctl start` returned 0 (the simple unit's process was launched): the console answers HTTP on
        its unix socket (any status line), bound only after its imports, its lock and its self-check, within
        `_WEB_UP_S`. A console that exits after answering is not seen (a stated limit)."""
        import socket as _socket
        import time as _time
        deadline = _time.monotonic() + self._WEB_UP_S
        while True:
            with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as s:
                s.settimeout(max(0.1, min(2.0, deadline - _time.monotonic())))
                try:
                    s.connect(self._web_socket_path())
                    s.sendall(b"GET /healthz HTTP/1.0\r\nHost: localhost\r\n\r\n")
                    if s.recv(5) == b"HTTP/":
                        return True
                except OSError:
                    pass
            if _time.monotonic() >= deadline:
                return False
            _time.sleep(0.5)

    def _runtime_lock_exclusive(self, held: contextlib.ExitStack) -> ActionResult | None:
        """Take the controller-runtime lock EXCLUSIVE into `held`, retrying for `_LOCK_WAIT_S` while a just-stopped
        console lets go of its SHARED hold. None once held, else the refusal (nothing was changed)."""
        import time as _time

        from . import selfupdate
        deadline = _time.monotonic() + selfupdate.clip(self._LOCK_WAIT_S)   # within the one-click helper's budget
        while True:
            try:
                held.enter_context(selfupdate.controller_runtime_lock(self._paths, exclusive=True))
                return None
            except selfupdate.ControllerRuntimeBusy:
                if _time.monotonic() >= deadline:
                    return ActionResult(False, "The console did not release the controller-runtime "
                                        "lock — no changes made.", data={"web_running": True},
                                        next_commands=["lhpc self-update --apply"])
                _time.sleep(0.5)
            except selfupdate.ControllerRuntimeLockError:
                return ActionResult(False, "Could not acquire the controller-runtime lock "
                                    "(unsafe runtime state) — no changes made.",
                                    data={"lock_error": True},
                                    details=["  nothing to run here — lhpc could not open "
                                             "its lock file under state/locks/: a filesystem "
                                             "error, or a path there that is a symlink or "
                                             "escapes the runtime root; the box's operator "
                                             "checks state/locks/, then retries"])

    def _self_update_locked(self, force: bool, before_advance=None) -> ActionResult:
        """`before_advance()` (the operator's running console): called after every refusal this apply can
        decide without changing anything, right before the first change; None to go on, else its refusal.
        The answer (the operator's and the one-click helper's) ends with where updates come from."""
        from . import selfupdate
        root = selfupdate.repo_root()
        org = selfupdate.origin_info(self._system, root, self._official_remote()) if root is not None else {}
        try:
            res = self._self_update_locked_apply(force, before_advance)
        except _FWAbort as abort:              # firewall preflight / before_advance refused: its own answer
            res = abort.result
        return _with_origin(res, org.get("line", ""))

    def _self_update_locked_apply(self, force: bool, before_advance=None) -> ActionResult:
        from . import selfupdate

        class _Diverged(Exception):
            pass

        def _before_mutation(_from_head, _to_head, _branch, _deps):
            # BEFORE the checkout advances, refuse if the managed firewall is installed,
            # remote web is exposed, and the nginx unit carrying the boot gate cannot be brought
            # current this run — otherwise a reboot could start remote nginx ungated.
            fw_abort = self.firewall_update_nginx_preflight()
            if fw_abort is not None:
                raise _FWAbort(fw_abort)
            if before_advance is not None:
                # A proven divergence is refused by the merge below without a change: refused here, so the
                # running console is not stopped for it.
                if not force and selfupdate.ff_blocked(self._system, _branch):
                    raise _Diverged()
                if (refused := before_advance()) is not None:
                    raise _FWAbort(refused)
            # The firewall follow-up is recorded BEFORE the checkout moves: an advance whose marker
            # was lost (a stop, a full disk) could otherwise never be reconciled, since the retry
            # finds the checkout current. A marker that cannot be written stops the update here.
            if (cause := self._fw_mark_post_update() or proxy_rerender.mark(self._paths)):
                raise _FWAbort(ActionResult(
                    False, "Could not record the post-update follow-up — nothing changed.",
                    data={"fw_mark_failed": True}, next_commands=["lhpc self-update --apply"],
                    details=[f"  a state/ marker could not be written ({cause}); "
                             "fix that, then run the update again"]))

        try:
            res = selfupdate.apply_update(self._system, self._paths, force=force,
                                          before_mutation=_before_mutation, official=self._official_remote())
        except _Diverged:
            res = {"ok": False, "needs_overwrite": True, "message": selfupdate.DIVERGED_MESSAGE}

        # On a real advance, the firewall scripts + LHPC-owned nginx unit must be
        # regenerated with the NEW templates. This process imported the old modules BEFORE the
        # update, so it must NOT do that here (it would emit the previous version) — the marker
        # written before the advance (`_before_mutation`) has the freshly-restarted (new-code)
        # console reconcile on startup.
        fw_notes, data_fw = [], False
        if res.get("ok") and not res.get("already") and self._fw_integration_state() != "absent":
            fw_notes = ["Firewall integration will be refreshed automatically when the "
                        "console restarts under the new version."]
            # The status's own question, asked after the advance (the helper file is read from
            # disk, so this old process sees the new one): is the INSTALLED helper — stamped into
            # the receipt — a different build? Then the next boot starts the console
            # loopback-only; say it now, before that reboot. Whether the update changed the
            # packaged helper is a different question: an installed helper already re-applied,
            # or left by a move of the checkout, answers it wrongly.
            if self.firewall_reapply_notice() is not None:
                data_fw = True
                fw_notes.append(
                    "The installed firewall helper is not this version's — re-apply the firewall "
                    "before you reboot: " + "; ".join(self._fw_apply_lines()) + "."
                    + (" Until then a reboot starts the console LOOPBACK-ONLY (remote access "
                       "off)." if self._fw_remote_web_exposed() else ""))

        instr = selfupdate.restart_instructions(res.get("deps_changed", False),
                                                self._controller_deps_sync_cmd())
        data = {**res, "restart": instr, "firewall_reapply_required": data_fw}

        # Changes named (a dirty refusal, or an up-to-date HEAD a cut cleanup left them on): the paths a force would
        # discard. `message` stays single-line (it is flashed verbatim); the evidence rides in details.
        refusal = (["An overwrite would discard these paths:", *(f"  {ln}" for ln in res["changes"])]
                   if res.get("changes") else [])
        if not res["ok"]:                                    # git failure: dirty refusal / diverged / fetch
            nxt = []
            if res.get("detached"):
                # A developer moved the checkout off its branch: put it back, then update.
                nxt = [f"git -C {selfupdate.repo_root()} switch "
                       f"{getattr(self.controller(), 'branch', 'main')}", "lhpc self-update --apply"]
            elif res.get("unreachable"):
                refusal = ["  nothing to run here — the box could not reach the checkout's origin "
                           "(network, DNS or the remote itself); once it can, run the same "
                           "command again"]
            elif res.get("needs_overwrite") or res.get("unconfirmed") or refusal:
                refusal.append("Resetting the checkout to upstream discards exactly those local "
                               "commits/changes and keeps nothing of them.")
                nxt = ["lhpc self-update --apply --overwrite"]
            return ActionResult(False, res["message"], details=refusal, next_commands=nxt,
                                data=data)
        if res.get("cleanup_failed"):                        # updated, but untracked cleanup failed -> partial
            details = [res.get("cleanup_error", ""), instr.get("note", ""),
                       "Restart the web console after cleaning up:"]
            details += ["  " + c for c in instr["commands"]]
            details += list(fw_notes)
            return ActionResult(False, res["message"], data=data,
                                details=tuple(d for d in details if d),
                                next_commands=list(instr["commands"]))
        if res.get("already"):                               # nothing to update: a tree read clean
            return ActionResult(True, res["message"], data=data)
        details = [n for n in (instr.get("note", ""),) if n]
        details += ["Restart the web console to load the new version:"]
        details += ["  " + c for c in instr["commands"]]
        details += list(fw_notes)
        return ActionResult(True, res["message"], data=data, details=tuple(details),
                            next_commands=list(instr["commands"]))

    def _user_unit_dir(self):
        from pathlib import Path
        return Path(os.path.expanduser("~")) / ".config" / "systemd" / "user"

    def _marker_present(self, name: str) -> bool:
        from . import runtime_fs
        try:
            return runtime_fs.stat_leaf_nofollow(self._paths, self._paths.under(name)) is not None
        except Exception:
            return False

    def updater_integration(self) -> dict:
        """GET-safe (file reads only, no subprocess/bus): status of the managed web+updater unit
        set for THIS runtime root, plus request-state so the UI can surface 'recovery required'."""
        from . import updater_units
        root = str(self._paths.runtime_root)
        integ = updater_units.integration(self._user_unit_dir(), root)
        req = self.classify_request()
        if req in ("in_flight", "malformed") or self.uninstall_guard_blocks():
            integ = dict(integ, status="recovery_required", request=req)
        else:
            integ["request"] = req
        # `fixable`: a non-canonical set the console can auto-migrate in one click — every unit is
        # ok/missing/modified_ours (this deployment's), and no recovery is pending.
        _fixable = (updater_units.OK, updater_units.MISSING, updater_units.MODIFIED_OURS)
        integ["fixable"] = (integ["status"] != "recovery_required"
                            and all(v in _fixable for v in integ["per_unit"].values()))
        # Is THIS console the managed systemd unit? (INVOCATION_ID is set only by systemd.) The unit
        # FILES can verify 'ok' while the console actually runs in a foreground shell — one-click
        # update and boot autostart both need the managed service, so surface the distinction.
        integ["managed"] = bool(os.environ.get("INVOCATION_ID"))
        return integ

    def self_update_local_dirty(self) -> bool:
        """FRESH local dirty check for the one-click confirm step (git status only — local,
        no network). POST-time only; GET rendering stays cached-only."""
        from . import selfupdate
        return bool(selfupdate.local_state(self._system).get("dirty") is True)

    def self_update_ff_blocked(self) -> bool:
        """FRESH check for the one-click confirm step: has the local history DIVERGED so a normal
        fast-forward update would be refused (only a force/reset can update)? Network-free (uses the
        already-fetched remote-tracking ref). POST-time only; GET rendering stays cached-only."""
        from . import selfupdate
        return selfupdate.ff_blocked(self._system)

    def self_update_local_changes(self, limit: int = 20) -> tuple:
        """The paths an overwrite would discard (`git status --porcelain`). Local git, POST-time
        only — the confirm must SHOW what it is about to reset, not just assert that it must."""
        from . import selfupdate
        return selfupdate.local_changes(self._system, limit)

    def self_update_divergence(self) -> tuple:
        """`(ahead, behind)` of the local history vs the fetched upstream ref. Local git, POST-time
        only. Names the size of the divergence the confirm otherwise only alludes to."""
        from . import selfupdate
        return selfupdate.divergence(self._system)

    def self_update_branch(self) -> str:
        """The checkout's branch, for naming the upstream ref in the confirm (`origin/<branch>`)."""
        from . import selfupdate
        return str(selfupdate.local_state(self._system).get("branch") or "main")

    def console_restart_supported(self) -> bool:
        """True when this console is the managed web unit (`INVOCATION_ID`), the first gate of
        `self_update_trigger`: only then can the helper unit stop and start it. One environment read,
        for Home's Restart console button."""
        return bool(os.environ.get("INVOCATION_ID"))

    # ---- web trigger: write the exclusive request marker (NO systemctl, NO bus) ---------------

    @invalidates_snapshot
    def self_update_trigger(self, *, overwrite: bool = False, queue: bool = True,
                            restart: bool = False) -> ActionResult:
        """The web side: admit exactly one update request by EXCLUSIVELY creating the in-root
        request marker (payload `normal`|`overwrite`|`restart` — a selector the helper re-validates).
        A static .path unit consumes it. Refuses unless this process is the MANAGED web unit
        (INVOCATION_ID) with a byte-exact integration, no active job and an available+safe checkout
        (an update only, see `restart` below), and no pending/in-flight/uninstall evidence — so a
        foreground console or a tampered unit never writes a request nobody safely consumes. `queue=False` is the
        preflight: every gate runs the same way, and it returns just before the marker would be written (nothing is).
        `restart=True` is Home's Restart console: payload `restart`, which the helper serves by
        applying nothing while its unit stops and starts the console. It skips the three update-only
        gates (git checkout, controller identity, running work: a restart changes no code, and stacks
        and detached jobs keep running, `KillMode=process`) and uses its own words."""
        from . import runtime_fs, updater_units
        noun = "restart" if restart else "update"
        pending_msg = ("The console is already about to restart (an update or restart request is pending)."
                       if restart else "An update request is already pending — the console is about "
                       "to update.")
        if not self.console_restart_supported() and restart:
            return ActionResult(
                False, "Restart console needs the managed web service (systemd). This console is "
                "running in the foreground.",
                details=["  lhpc self-update --repair-integration   "
                         "# installs + enables + starts the service, and enables boot autostart"],
                next_commands=["lhpc self-update --repair-integration"], data={"not_managed": True})
        if not self.console_restart_supported():
            return ActionResult(
                False, "One-click update needs the managed web service (systemd). This console is "
                "running in the foreground.",
                details=["  lhpc self-update --repair-integration   "
                         "# installs + enables + starts the service, and enables boot autostart",
                         "  lhpc self-update --apply                # then update"],
                next_commands=["lhpc self-update --repair-integration", "lhpc self-update --apply"],
                data={"not_managed": True})
        integ = self.updater_integration()
        if integ["status"] == "recovery_required":
            return ActionResult(False, "A previous update needs recovery first — run "
                                "`lhpc self-update --recover-request`.", data={"recovery_required": True},
                                next_commands=["lhpc self-update --recover-request"])
        if integ["status"] != "ok" and restart:
            return ActionResult(False, "Restart console is unavailable — the web/updater units are "
                                f"not the canonical managed set ({integ['status']}). Run `lhpc "
                                "self-update --repair-integration`.", data={"integration": integ["status"]},
                                next_commands=["lhpc self-update --repair-integration"])
        if integ["status"] != "ok":
            return ActionResult(False, "One-click update is unavailable — the web/updater units are "
                                f"not the canonical managed set ({integ['status']}). Run `lhpc "
                                "self-update --repair-integration`, or `lhpc self-update --apply`.",
                                data={"integration": integ["status"]},
                                next_commands=["lhpc self-update --repair-integration",
                                               "lhpc self-update --apply"])
        st = self.self_update_status()
        if not restart and not st.get("available"):
            return ActionResult(False, "Self-update is unavailable — lhpc is not running from a "
                                "git checkout.", data={"unavailable": True},
                                details=["  nothing to run here — lhpc is installed without git "
                                         "(a copied folder or a package); only an install made by "
                                         "install.sh can self-update — the box's operator "
                                         "reinstalls it that way"])
        idv = st.get("identity")
        if not restart and isinstance(idv, dict) and idv.get("status") == "unsafe":
            cmds, why = _identity_remedy(str(idv.get("reason", "")), self._paths.runtime_root,
                                         self.controller())
            return ActionResult(False, "Self-update blocked: unsafe controller identity "
                                f"({idv.get('reason', '')}).", data={"identity_unsafe": True},
                                next_commands=cmds, details=why)
        mode = "restart" if restart else ("overwrite" if overwrite else "normal")
        import contextlib

        from . import reslock
        from .service_base import AdmissionRefused, admission_refusal
        # Hold task admission through the EXCLUSIVE request-marker creation (lock order #1): a new task
        # cannot start while we create it. Recheck the uninstall guard + request state AND run the
        # complete strict blocker scan UNDER the lock, so nothing slips in between the checks and the
        # atomic marker create.
        with contextlib.ExitStack() as adm:
            try:
                self._acquire_key(adm, self.ADMISSION_KEY, "self-update-trigger", "")
            except reslock.ResourceBusy as busy:
                if restart:
                    return ActionResult(False, busy.message("A task is starting right now — retry the "
                                        "restart."), data={"contended": True},
                                        details=["  nothing to run here — click Restart console again "
                                                 "in a moment"])
                return ActionResult(False, busy.message("A task is starting right now — retry "
                                    "the update."), data={"contended": True},
                                    next_commands=["lhpc self-update --apply"])
            except AdmissionRefused as _adm:
                # The power-pending gate lives INSIDE _acquire_key (one choke point): a
                # reboot/shutdown in flight must not admit a self-update it would kill.
                return admission_refusal(_adm)
            if self.uninstall_guard_blocks():
                return ActionResult(False, "A controller uninstall is in progress — cannot "
                                    + ("restart the console." if restart else "self-update."),
                                    data={"uninstalling": True},
                                    next_commands=["lhpc self-update --recover-request"])
            if self.classify_request() != "absent":
                return ActionResult(False, pending_msg, data={"already_pending": True},
                                    details=["  nothing to run here — the queued update starts by "
                                             "itself; wait for the console to come back"])
            blk = None if restart else self._self_update_blockers()
            if blk:
                return ActionResult(False, f"Self-update blocked: {blk[0]}.",
                                    data={f"blocked_by_{blk[1]}": True},
                                    details=["  wait for that work to finish (or recover it on "
                                             "its page in the console), then retry"],
                                    next_commands=["lhpc self-update --apply"])
            if not queue:
                return ActionResult(True, f"{noun.capitalize()} can be queued.", data={"preflight": True,
                                                                          "mode": mode})
            try:
                m = runtime_fs.open_marker_excl(self._paths,
                                                self._paths.under(*updater_units.REQUEST_REL),
                                                mode + "\n")
                m.close()
            except FileExistsError:
                return ActionResult(False, pending_msg, data={"already_pending": True},
                                    details=["  nothing to run here — the queued update starts by "
                                             "itself; wait for the console to come back"])
            except Exception as exc:                           # containment / fs error
                return ActionResult(False, f"Could not queue the {noun} request: {exc}",
                                    data={"trigger_failed": True},
                                    details=["  nothing to run here — the error named above "
                                             "kept lhpc from creating state/selfupdate.request; "
                                             "the box's operator fixes what it names, then "
                                             "retries"])
        if restart:
            return ActionResult(True, "Restart queued — the console stops and comes back automatically.",
                                data={"triggered": True, "mode": mode})
        return ActionResult(True, "Update queued — the console will stop, update itself and come "
                            "back automatically.", data={"triggered": True, "mode": mode})

    # ---- the helper (unit ExecStart): claim -> apply -> sync -> record -> release -------------

    @invalidates_snapshot
    def self_update_run_service(self) -> ActionResult:
        """PLUMBING, run ONLY by lhpc-selfupdate.service. Holds task ADMISSION across the COMPLETE
        transaction (claim -> apply -> venv sync -> durable record -> in-flight release) so no task can
        be started while the checkout/venv are still changing (closing the post-update window).
        Admission is acquired RAW — the helper OWNS the in-flight record it is about to write, so the
        strict request self-check would wrongly refuse it — but it is still reentrant, so the inner
        `self_update_apply` reuses the SAME lock. A concurrent holder -> typed busy, zero mutation."""
        import contextlib

        from . import reslock
        from .service_base import AdmissionRefused, admission_refusal
        with contextlib.ExitStack() as adm:
            try:
                self._admit_raw(adm, "self-update-helper")
            except reslock.ResourceBusy as busy:
                return ActionResult(False, busy.message("A task is starting right now — the "
                                    "update helper will retry on the next request."), data={"contended": True},
                                    details=["  nothing to run here — the update helper takes the "
                                             "next request; click Update again in a moment"])
            except AdmissionRefused as refused:
                return admission_refusal(refused)
            return self._self_update_run_service_locked()

    def _self_update_run_service_locked(self) -> ActionResult:
        """The helper body, run UNDER the held task-admission lock (see `self_update_run_service`):
        claim -> prove ownership -> apply -> venv sync -> durable record -> in-flight release."""
        import dataclasses as _dc
        import sys

        from . import runtime_fs, selfupdate, updater_units
        req_path = self._paths.under(*updater_units.REQUEST_REL)
        inflight = self._paths.under(*updater_units.INFLIGHT_REL)
        # CLAIM: atomic NO-OVERWRITE rename request -> inflight. Absent request = stray start -> clean no-op.
        # A pre-existing in-flight record (prior interrupted run) fails the claim closed (FileExistsError), BOTH
        # markers preserved for recovery — the helper is the security boundary, never clobbering that evidence.
        try:
            runtime_fs.rename_leaf(self._paths, req_path, inflight, replace=False)
        except FileNotFoundError:
            return ActionResult(True, "No update request to service.", data={"noop": True})
        except FileExistsError:
            return ActionResult(False, "A previous update is already in flight — recovery required "
                                "(`lhpc self-update --recover-request`).",
                                data={"recovery_required": True},
                                next_commands=["lhpc self-update --recover-request"])
        except Exception as exc:
            return ActionResult(False, f"Could not claim the update request: {exc}",
                                data={"claim_failed": True},
                                next_commands=["lhpc self-update --recover-request"])
        # Read mode, then overwrite the in-flight record with a process-identity claim.
        try:
            mode = runtime_fs.read_text_regular(self._paths, inflight, max_bytes=4096).strip()
        except Exception as exc:        # a failed read writes nothing: the claimed marker and outcome record stay
            return ActionResult(False, f"Could not read the claimed update request: {exc} — recovery required.",
                                data={"read_failed": True},
                                next_commands=["lhpc self-update --recover-request"])
        if mode not in ("normal", "overwrite", "restart"):
            runtime_fs.write_marker(self._paths, inflight,
                                    json.dumps({"mode": None, "error": "malformed-request"}))
            selfupdate.record_last_apply_strict(self._paths, ok=False,
                                                summary="Update request was malformed — recovery required.")
            return ActionResult(False, "Malformed update request — recovery required.",
                                data={"malformed": True},
                                next_commands=["lhpc self-update --recover-request"])
        force = (mode == "overwrite")
        runtime_fs.write_marker(self._paths, inflight, json.dumps(self._helper_identity(mode)))
        # PROVE this exact helper owns the in-flight record it just wrote (durable PID + /proc start time) against
        # a clobber between claim and write and a foreign/forged/PID-reused owner. Unproven -> block, keep evidence.
        if not self._helper_owns_inflight():
            if mode != "restart":
                selfupdate.record_last_apply_strict(
                    self._paths, ok=False,
                    summary="In-flight update ownership could not be proven — recovery required.")
            return ActionResult(False, "In-flight update ownership could not be proven — recovery "
                                "required (`lhpc self-update --recover-request`).",
                                data={"ownership_unproven": True},
                                next_commands=["lhpc self-update --recover-request"])
        if mode == "restart":
            # Restart console: nothing to apply or record; a failed unlink keeps the proven identity record.
            try:
                runtime_fs.unlink(self._paths, inflight)
            except Exception as exc:
                return ActionResult(False, f"Console restart: in-flight marker cleanup FAILED: {exc} — "
                                    "recovery required", data={"cleanup_failed": True},
                                    next_commands=["lhpc self-update --recover-request"])
            return ActionResult(True, "Console restart requested — nothing to apply.",
                                data={"restart": True})

        res = ActionResult(False, "Self-update service did not run.", data={},
                           next_commands=["lhpc self-update --recover-request"])
        try:
            # Web is stopped (Conflicts+After) so its SHARED lock is released; take EXCLUSIVE with
            # a short bounded retry to cover the stop-completion window, then apply.
            with contextlib.ExitStack() as probe:
                if (refused := self._runtime_lock_exclusive(probe)) is not None:
                    res = refused
                    raise _StopRun()
            res = self._with_stack_updates(self._apply_and_sync(force))   # the one post-update path (venv sync, units)
            if "pip_sync_s" in res.data:  # the slow-target budget's L4 quantity (docs/test-matrix.md#slow-target-baseline)
                print(f"[selfupdate] pip sync {res.data['pip_sync_s']:.1f} s", file=sys.stderr, flush=True)
            res = self._oneclick_outcome(res)
        except _StopRun:
            pass
        # The record keeps the summary only, and the console shows that after the restart: the stacks with an
        # update and the re-apply warning (details carry the commands) must ride in it, on every branch above.
        more = f" {res.data['stack_updates']}" if res.data.get("stack_updates") else ""
        if res.data.get("firewall_reapply_required"):
            more += " Re-apply the firewall before you reboot: the installed firewall helper is not this version's."
        res = _dc.replace(res, summary=res.summary + more)
        after = (a := res.data.get("after_units")) and {**a, "summary": a["summary"] + more}
        # Record the outcome DURABLY, then release the in-flight record. If the STRICT record does
        # not persist, retain in-flight and report incomplete (one-click blocked until recovery) —
        # never delete the evidence on an unrecorded outcome.
        if not selfupdate.record_last_apply_strict(self._paths, ok=bool(res.ok), summary=res.summary,
                                                   after_units=after):
            return ActionResult(False, "Update outcome could not be recorded durably — recovery "
                                "required (`lhpc self-update --recover-request`).",
                                data={**dict(res.data), "record_failed": True},
                                next_commands=["lhpc self-update --recover-request"])
        # This run's state could not be recorded and an older `units-stale` stands: that one must not start a repair
        # for an outcome it does not name. The in-flight record stays, and the repair refuses on it.
        if res.data.get("state_record_error") and self.units_stale():
            return res
        try:
            runtime_fs.unlink(self._paths, inflight)
        except Exception as exc:
            return ActionResult(False, res.summary + f" (in-flight marker cleanup FAILED: {exc} — "
                                "recovery required)", data={**dict(res.data), "cleanup_failed": True},
                                next_commands=["lhpc self-update --recover-request"])
        return res

    def _helper_owns_inflight(self) -> bool:
        """True iff the in-flight record's identity matches THIS process — its recorded PID AND that
        PID's current /proc start time both equal this process's. Fail-closed: a missing/malformed/
        unreadable record, a foreign PID, or a PID whose start time differs (PID reuse) all return
        False. Never trusts PID alone."""
        from . import runtime_fs, updater_units
        try:
            rec = json.loads(runtime_fs.read_text_regular(
                self._paths, self._paths.under(*updater_units.INFLIGHT_REL), max_bytes=4096))
        except Exception:
            return False
        if not isinstance(rec, dict):
            return False
        pid = rec.get("pid")
        return (pid == os.getpid()
                and rec.get("start_time") == _proc_start_time(os.getpid()))

    def _helper_identity(self, mode: str) -> dict:
        """Bounded process-identity record stored in the in-flight marker so recovery can prove
        the original helper has ceased before clearing it (never age-based)."""
        import hashlib
        import sys
        import time as _time
        pid = os.getpid()
        return {"mode": mode, "pid": pid, "start_time": _proc_start_time(pid),
                "exe": (os.readlink(f"/proc/{pid}/exe") if os.path.exists(f"/proc/{pid}/exe") else ""),
                "argv_hash": hashlib.sha256(("\0".join(sys.argv)).encode()).hexdigest()[:16],
                "claimed_at": int(_time.time())}

    def uninstall_guard_blocks(self) -> bool:
        """STRICT, fail-CLOSED uninstall-guard inspection for admission/teardown decisions. Absence is
        the ONLY 'not uninstalling' result: a present guard of ANY kind (regular, symlink, directory,
        FIFO, device) blocks new work, and an inspection failure (cannot prove absent) ALSO blocks.
        Descriptor-anchored, no-follow. Do NOT use the fail-soft `_marker_present` (which returns False
        on any exception, and cannot tell absent from unreadable) for a security decision."""
        from . import runtime_fs, updater_units
        return runtime_fs.guard_state(
            self._paths, self._paths.under(updater_units.UNINSTALL_GUARD)) != "absent"

    def _task_admission_blocked(self) -> tuple[str, str] | None:
        """STRICT reason a NEW task start is refused under admission — `(reason, tag)` or None. Blocks
        when the uninstall guard is present/unsafe (strict) OR a self-update request is pending/in
        flight/malformed. Runs UNDER the held admission lock. Absent runtime root -> no markers -> None
        (callers skip the whole guard when the root is absent, so there is zero filesystem mutation)."""
        if self.uninstall_guard_blocks():
            return ("A controller uninstall is in progress (.lhpc-uninstalling) — refusing to start "
                    "new work. Let it finish, or recover it.", "uninstalling")
        try:
            req = self.classify_request()
        except Exception as exc:
            return (f"Could not verify controller update state ({exc}) — refusing to start new work.",
                    "unverifiable")
        if req in ("pending", "in_flight", "malformed"):
            return ("A controller self-update is pending or in progress — refusing to start new work "
                    "until it completes (`lhpc self-update --recover-request` if stuck).", req)
        return None

    def _self_update_blockers(self) -> tuple[str, str] | None:
        """The COMPLETE strict blocker scan SHARED by self_update_trigger and self_update_apply so both
        gate on identical logic. Blocks on: an active OR unprovable job (active_jobs(include_unsafe=True)
        — unsafe jobs dir / symlinked / non-regular / oversized / disappeared / malformed marker),
        unresolved auto-install, and running/interrupted/malformed/unsafe HMAC. ANY inspection exception
        fails CLOSED. Returns (reason, tag) or None. It does NOT check the request/uninstall markers —
        those are the admission (trigger) / request-ownership (apply) concern of each caller."""
        try:
            jobs = self.active_jobs(include_unsafe=True)
        except Exception as exc:
            return (f"could not inspect running jobs ({exc})", "jobs")
        if jobs:
            return ("an lhpc build/test/web job is running or its state cannot be proven safe", "jobs")
        try:
            ai = self._auto_install_gate()
        except Exception as exc:
            ai = f"unverifiable ({exc})"
        if ai:
            return (f"an auto-install run is unresolved — {ai}", "auto_install")
        try:
            hst = self.hmac_apply_status()
            if hst and (hst.get("unsafe") or hst.get("phase") in ("running", "interrupted")):
                return ("an HMAC apply is running or its state is unresolved/unsafe", "hmac")
        except Exception as exc:
            return (f"could not inspect HMAC state ({exc})", "hmac")
        return None

    # ---- request-state recovery (operator shell) ---------------------------------------------

    def classify_request(self) -> str:
        """`absent | pending | in_flight | malformed` — file reads only (GET-safe)."""
        from . import runtime_fs, updater_units
        inflight = self._paths.under(*updater_units.INFLIGHT_REL)
        req = self._paths.under(*updater_units.REQUEST_REL)
        try:
            if runtime_fs.stat_leaf_nofollow(self._paths, inflight) is not None:
                try:
                    rec = json.loads(runtime_fs.read_text_regular(self._paths, inflight, max_bytes=4096))
                    if isinstance(rec, dict) and isinstance(rec.get("pid"), int) and rec.get("mode"):
                        return "in_flight"
                except Exception:
                    pass
                return "malformed"
            if runtime_fs.stat_leaf_nofollow(self._paths, req) is not None:
                return "pending"
        except Exception:
            return "malformed"
        return "absent"

    @invalidates_snapshot
    def self_update_recover_request(self, *, keep_pending: bool = False) -> ActionResult:
        """OPERATOR: one invocation inspects BOTH recoverable states — the update request/in-flight
        record AND the uninstall guard — never returning early after handling only one; a partial
        recovery (one cleared, the other still blocked) is reported truthfully. Request semantics
        are unchanged: pending is cleared (`keep_pending`, the web: left alone like none); in-flight only when the recorded helper identity is
        proven ceased (never age-based). The uninstall guard is released ONLY when its recorded
        pid + process start time PROVE the owner ceased (a refused/interrupted uninstall leaves a
        guard whose owner is dead — this is the documented escape for a kept guard)."""
        # HALF-ISOLATION: an unexpected exception in one half (e.g. a corrupt in-flight record
        # raising out of json.loads, or an unlink OSError) must NEVER prevent the other half from
        # being attempted — each converts to a typed failed result instead of propagating.
        try:
            req_res = self._recover_update_state(keep_pending)
        except Exception as exc:
            req_res = ActionResult(False, f"Update-state recovery failed unexpectedly: {exc}",
                                   data={"request_recovery_error": True},
                                   details=["  nothing to run here — recovery stopped on the "
                                            "unexpected error above; the box's operator checks "
                                            "state/selfupdate.request and "
                                            "state/selfupdate.inflight by hand and reports the "
                                            "error"])
        try:
            guard_res = self._recover_uninstall_guard()
        except Exception as exc:
            guard_res = ActionResult(False, f"Uninstall-guard recovery failed unexpectedly: {exc}",
                                     data={"guard": "error"},
                                     details=["  nothing to run here — recovery stopped on the "
                                              "unexpected error above; the box's operator checks "
                                              "the .lhpc-uninstalling guard in the runtime root "
                                              "by hand and reports the error"])
        if guard_res is None:
            return req_res                          # no guard: request-only result and wording
        ok = req_res.ok and guard_res.ok
        return ActionResult(ok, f"{req_res.summary} {guard_res.summary}",
                            data={**req_res.data, **guard_res.data})

    def _recover_uninstall_guard(self):
        """Release a STALE uninstall guard, identity-proven: `pid` + `start_time` as positive
        integers (strict `_guard_owner_ints`) — malformed/unprovable keeps the guard with its
        path named. The whole
        read -> prove -> unlink sequence runs under the ONE per-root guard lock that also serializes
        claim/reclaim/release, so the guard proven stale is GUARANTEED to be the same guard removed —
        recovery can never delete a replacement guard a concurrent uninstall just claimed. Returns
        None when no guard exists (callers keep the request-only wording)."""
        from . import reslock, runtime_fs, updater_units
        from .paths import PathContainmentError
        from .service_base import _guard_owner_ints
        path = self._paths.under(updater_units.UNINSTALL_GUARD)
        try:
            with reslock.operation_lock(self._paths, "uninstall.guard", "guard-recover"):
                try:
                    raw = runtime_fs.read_text_regular(self._paths, path, max_bytes=4096)
                except FileNotFoundError:
                    return None
                except (OSError, PathContainmentError):
                    return ActionResult(False, f"An uninstall guard exists but is unreadable/unsafe "
                                        f"— NOT removing it ({path}).", data={"guard": "unsafe"},
                                        details=["  nothing to run here — the box's operator "
                                                 "makes sure no uninstall runs, then removes the "
                                                 "guard file named above by hand"])
                try:
                    rec = json.loads(raw)
                    pid, start = _guard_owner_ints(rec)
                except (ValueError, TypeError, KeyError):
                    return ActionResult(False, f"An uninstall guard exists but its owner record is "
                                        f"malformed — cannot prove the owner ceased; verify no "
                                        f"uninstall is running, then remove {path} by hand.",
                                        data={"guard": "malformed"},
                                        details=["  nothing to run here — the box's operator does "
                                                 "the check and the removal named above"])
                if not _proc_ceased(pid, start):
                    return ActionResult(False, "An uninstall guard is held by a LIVE process (an "
                                        "uninstall may be running) — not removing it.",
                                        data={"guard": "live"},
                                        details=["  nothing to run here — an uninstall is "
                                                 "running; it removes the guard itself when it "
                                                 "ends — wait for it"])
                try:
                    runtime_fs.unlink(self._paths, path)
                except (OSError, PathContainmentError) as exc:
                    return ActionResult(False, f"Could not remove the stale uninstall guard: {exc}",
                                        data={"guard": "unlink_failed"},
                                        details=["  nothing to run here — the box's operator fixes the error "
                                                 "named above, then retries"])
                return ActionResult(True, f"Cleared a stale uninstall guard (pid {pid} proven "
                                    "ceased).", data={"guard": "cleared"})
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"another uninstall-guard operation is in progress ({busy}) — "
                                "retry.", data={"guard": "contended"},
                                next_commands=["lhpc self-update --recover-request"])

    def _recover_update_state(self, keep_pending: bool = False) -> ActionResult:
        """The request/in-flight half of recovery."""
        from . import reslock, runtime_fs, updater_units
        from .service_base import AdmissionRefused, admission_refusal
        state = self.classify_request()
        if state == "absent" or (keep_pending and state == "pending"):
            return ActionResult(True, "No stuck update request.", data={"state": state})
        inflight = self._paths.under(*updater_units.INFLIGHT_REL)
        req = self._paths.under(*updater_units.REQUEST_REL)
        if state == "pending":
            runtime_fs.unlink(self._paths, req)
            return ActionResult(True, "Cleared a pending update request (it was never claimed).",
                                data={"cleared": "pending"})
        if state == "malformed":
            return ActionResult(False, "The in-flight update record is unreadable/malformed — its "
                                "helper cannot be proven stopped. Ensure lhpc-selfupdate.service is "
                                "not active, then remove state/selfupdate.inflight by hand.",
                                data={"state": "malformed"},
                                details=["  nothing to run here — the box's operator does the "
                                         "check and the removal named above"])
        # in_flight: verify the recorded process is gone.
        record = runtime_fs.read_text_regular(self._paths, inflight, max_bytes=4096)
        rec = json.loads(record)
        if not _proc_ceased(rec.get("pid"), rec.get("start_time")):
            return ActionResult(False, "An update is still running (helper process alive) — wait "
                                "for it to finish before recovering.", data={"state": "running"},
                                details=["  nothing to run here — the update finishes by itself; "
                                         "wait for it, then retry"])
        with contextlib.ExitStack() as adm:
            # An update is queued, claimed and released under task admission: held from here on, the record removed is
            # the one proven stopped above. Not taken earlier, a running helper holds it.
            try:
                self._admit_raw(adm, "self-update-recover")
            except reslock.ResourceBusy as busy:
                return ActionResult(False, busy.message("A task is starting right now — try again in a moment."),
                                    data={"contended": True}, next_commands=["lhpc self-update --recover-request"])
            except AdmissionRefused as refused:
                return admission_refusal(refused)
            if (self.classify_request() != "in_flight"
                    or runtime_fs.read_text_regular(self._paths, inflight, max_bytes=4096) != record):
                return ActionResult(False, "The update record has just changed — look again before you clear it.",
                                    data={"state": "changed"}, next_commands=["lhpc self-update --recover-request"])
            if rec.get("mode") == "restart":        # a console restart applied nothing: no outcome to record
                runtime_fs.unlink(self._paths, inflight)
                return ActionResult(True, "Cleared a console restart's in-flight record (its helper had stopped).",
                                    data={"cleared": "in_flight"})
            # Record the interrupted outcome DURABLY *before* removing the evidence — if the strict
            # write fails, keep the in-flight marker so recovery can be retried (never silently clear).
            from . import selfupdate as _su
            if not _su.record_last_apply_strict(self._paths, ok=False,
                    summary="A previous update was interrupted and did not complete."):
                return ActionResult(False, "Could not record the interrupted outcome durably — the "
                                    "in-flight record is kept; try recovery again.",
                                    data={"record_failed": True},
                                    next_commands=["lhpc self-update --recover-request"])
            runtime_fs.unlink(self._paths, inflight)
        return ActionResult(True, "Cleared an interrupted update (helper had stopped); recorded it "
                            "as incomplete.", data={"cleared": "in_flight"})

    # ---- integration repair (operator shell, HAS bus) ----------------------------------------

    @invalidates_snapshot
    def self_update_start_repair(self) -> str:
        """nginx's pre-start, after the firewall gate: while *units-stale* is recorded, start the unit repair (the repair
        unit's command and [Service] lines) as a transient user unit, without waiting, after a starting boot restore
        (both take task admission). An older release has no repair unit; nginx reaches the user bus. One line, no raise."""
        from . import updater_units as uu
        try:
            if self.self_update_incomplete()[0] != "units-stale":
                return "unit repair: not started: units-stale is not recorded"
            if not self._user_bus_ok(timeout=5.0):
                return "unit repair: not started: the user's systemd cannot be reached"
            props, command = uu.transient_unit_args(uu.UNIT_REPAIR_UNIT, str(self._paths.runtime_root),
                                                    os.path.expanduser("~"))
            argv = ["systemd-run", "--user", "--no-block", "--collect", f"--unit={_REPAIR_START_UNIT}",
                    *(w for p in [f"After={uu.BOOT_RESTORE_UNIT}", *props] for w in ("-p", p)), "--", *command]
            r = self._system.runner.run(argv, timeout=10.0)
            if r.timed_out:
                return (f"unit repair: start submitted, not confirmed: systemd-run did not answer in 10 s "
                        f"(see `journalctl --user -u {_REPAIR_START_UNIT}`)")
            if r.returncode != 0:
                why = " ".join((r.stderr or r.stdout or "").split())[:160]
                return f"unit repair: not started: systemd-run exited {r.returncode}: {why}"
            return f"unit repair: started as {_REPAIR_START_UNIT}"
        except Exception as exc:
            return f"unit repair: not started: {type(exc).__name__}: {' '.join(str(exc).split())[:160]}"

    @invalidates_snapshot
    def self_update_request_repair(self) -> str:
        """The console's start: while *units-stale* is recorded, leave the nginx-restart request (a queued one counts),
        so nginx's pre-start starts the unit repair. The line to print, "" without the record; a failed write raises."""
        if self.self_update_incomplete()[0] != "units-stale":
            return ""
        from . import runtime_fs, updater_units
        with contextlib.suppress(FileExistsError):
            runtime_fs.open_marker_excl(self._paths, self._paths.under(*updater_units.NGINX_RESTART_REQUEST_REL),
                                        "restart\n").close()
        return "units-stale is recorded: asked for one nginx restart, which starts the unit repair"

    @invalidates_snapshot
    def self_update_repair_integration(self, *, restart: bool = True, bus_check: bool = False) -> ActionResult:
        """The one command that resolves `units-stale` (`units_stale`): its success clears that record and no other — a
        state it did not verify (`venv-unsynced`, `recovery-required`) stays recorded and is named in its result; see
        `_repair_integration_steps`. It holds task admission from its steps through the clear, and changes nothing
        while another task holds it. `bus_check` (a web caller): without the user bus, refused before any write."""
        if bus_check and not self._user_bus_ok():
            return ActionResult(False, "This console cannot reach systemd, so it cannot rewrite the units; nothing was "
                                "changed. From a shell on this machine run `lhpc self-update --repair-integration`.",
                                data={"bus_unavailable": True}, next_commands=["lhpc self-update --repair-integration"])
        from .service_base import AdmissionRefused, admission_refusal
        done = None                                            # the result, once the clear and its outcome are done
        try:
            with self._admission_guard("unit-repair"):         # as every writer of the record: one at a time
                res = self._repair_integration_steps(restart=restart)
                if res.ok:
                    res = self._incomplete_clear(res, "units-stale", name_other=True)
                done = res
            return done
        except AdmissionRefused as refused:
            if refused.tag == "lock-failed":             # a full or read-only disk: the repair is run again
                return ActionResult(False, f"Unit repair could not finish: {refused.reason}",
                                    next_commands=["lhpc self-update --repair-integration"])
            return admission_refusal(refused)
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Nothing was repaired: {busy.message('a task is starting right now')}.",
                                data={"contended": True}, next_commands=["lhpc self-update --repair-integration"])
        except (OSError, PathContainmentError) as exc:   # the lock, its owner record or a unit file, e.g. a full disk
            return done or ActionResult(False, f"Unit repair could not finish: {' '.join(str(exc).split())}",
                                       next_commands=["lhpc self-update --repair-integration"])

    # ---- the named states an applied self-update can leave -------------------------------------
    # The checkout moved, but a step after it failed. Undoing the update is not one existing operation (the previous
    # checkout and its venv would both have to come back), so the update ends in a NAMED state instead — journaled
    # here, shown by `lhpc status` with its word, resolved by exactly one command, whose success clears it:
    #   * `venv-unsynced` — the venv sync failed: `lhpc self-update --apply` (an apply finding the
    #     checkout current runs the sync and the unit refresh it skipped);
    #   * `units-stale` — the unit refresh failed: `lhpc self-update --repair-integration` (an
    #     update's own repair clears it too).
    # A record that cannot be read or names no such state is `recovery-required` (which step
    # failed is unknown: never read as one of the two, never replaced or cleared by either command). A record
    # that cannot be WRITTEN does not record this update (an earlier record may stay), so that
    # update fails with the cause and the command to run by hand (`_incomplete_outcome`).

    _INCOMPLETE_REMEDY: ClassVar[dict[str, str]] = {
        "venv-unsynced": "lhpc self-update --apply",
        "units-stale": "lhpc self-update --repair-integration"}

    def _pip_sync_cmd(self) -> str:
        import sys as _sys

        from . import selfupdate
        return selfupdate.venv_sync_command(_sys.executable, selfupdate.repo_root() or "<checkout>")

    def _incomplete_remedy(self, state: str) -> str:
        if state in self._INCOMPLETE_REMEDY:
            return self._INCOMPLETE_REMEDY[state]
        return (f"by hand — sync the venv ({self._pip_sync_cmd()}), then lhpc self-update "
                f"--repair-integration, then remove {self._incomplete_path()}")

    def _incomplete_path(self):
        from . import updater_units
        return self._paths.under(*updater_units.SELFUPDATE_INCOMPLETE_REL)

    def self_update_incomplete(self, *, strict: bool = False) -> tuple[str, str]:
        """`(state, detail)` of the recorded state or `("", "")` (GET-safe: one read); `strict`: unreadable raises."""
        from . import runtime_fs
        try:
            raw = runtime_fs.read_text_regular(self._paths, self._incomplete_path(), max_bytes=4096)
        except FileNotFoundError:
            return "", ""
        except (OSError, PathContainmentError, ValueError):
            if strict:
                raise
            return "recovery-required", "the self-update state record is unreadable"
        try:
            d = json.loads(raw)
            if d.get("state") not in self._INCOMPLETE_REMEDY:
                raise ValueError("no known state")
            return d["state"], str(d.get("detail") or "")
        except (ValueError, AttributeError, TypeError):    # TypeError: an unhashable "state"
            return "recovery-required", ("the self-update state record is invalid — which step "
                                         "of the last update failed is unknown")

    def units_stale(self) -> str:
        state, detail = self.self_update_incomplete()
        return (detail or "units not refreshed") if state == "units-stale" else ""

    def _incomplete_mark(self, state: str, detail: str) -> str:
        """Record `state`: "" when written, else the cause."""
        from . import runtime_fs
        try:
            runtime_fs.write_marker(self._paths, self._incomplete_path(),
                                    json.dumps({"state": state, "detail": detail}))
            return ""
        except (OSError, PathContainmentError, ValueError) as exc:
            return f"{type(exc).__name__}: {' '.join(str(exc).split())}"

    def _incomplete_clear(self, res: ActionResult, state: str, *, name_other: bool = False) -> ActionResult:
        """`res` once the record is removed, absent or another state's (a later step's success clears only its own);
        with `name_other`, another state's record is named in the summary with its remedy, from this one read.
        Otherwise the record stays and `res` becomes recovery-required: a record it cannot read is kept for a check
        (its state is unknown); a record of `state` it cannot remove is named to remove by hand."""
        import dataclasses as _dc

        from . import runtime_fs, updater_units
        path = self._paths.runtime_root.joinpath(*updater_units.SELFUPDATE_INCOMPLETE_REL)    # named, not resolved
        try:
            got, detail = self.self_update_incomplete(strict=True)
        except (OSError, PathContainmentError, ValueError) as exc:
            why = f"could not be read ({type(exc).__name__}: {' '.join(str(exc).split())}); it was kept"
            then = f"  make {path} readable again, then `lhpc status` names what to run"
        else:
            if got != state:
                if not (name_other and got):
                    return res
                return _dc.replace(res, summary=f"{res.summary} Still recorded, not cleared by this repair — {got}: "
                                   f"{detail}. Resolve it with: {self._incomplete_remedy(got)}")
            try:
                runtime_fs.unlink(self._paths, self._incomplete_path())
                return res
            except (OSError, PathContainmentError, ValueError) as exc:
                why = (f"could not be removed ({type(exc).__name__}: {' '.join(str(exc).split())}); `lhpc status` "
                       f"still shows {state}")
                then = f"  nothing to run here — remove {path} by hand, then `lhpc status` shows the update as finished"
        return _dc.replace(res, ok=False, next_commands=[], summary=f"recovery-required: {res.summary} — but its state "
                           f"record {why}", details=[*res.details, then], data={**res.data, "record_not_cleared": True})

    def _incomplete_outcome(self, res: ActionResult, state: str,
                            what: str) -> tuple[str, list, dict]:
        """`(summary, next_commands, data)` of an update that ended in a named state (both
        self-update paths; the result is ok=False either way). Recorded: the state, its word and
        its one command. NOT recorded (the write failed, or a record nobody can read stands there): so
        the result is recovery-required — the cause, where the checkout is, and what to run by
        hand: for a failed venv sync the sync AND the unit refresh it skipped, in that order
        (without the record `--apply` resumes them only when the update changed the version
        number, `selfupdate.venv_unsynced`; otherwise it finds the checkout current and does
        nothing)."""
        kept = self.self_update_incomplete()[0] == "recovery-required"      # unknown evidence is never replaced
        err = "the one there cannot be read and stays" if kept else self._incomplete_mark(state, what)
        if not err:
            cmd = self._INCOMPLETE_REMEDY[state]
            return (self._with_cleanup_note(
                        res, f"Update applied — {state}: {what}. Resolve it with: {cmd}."),
                    [cmd], {"state": state})
        cmds = ([self._pip_sync_cmd(), self._INCOMPLETE_REMEDY["units-stale"]]
                if state == "venv-unsynced" else [self._INCOMPLETE_REMEDY[state]])
        how = (f"Resolve it by hand, in this order: {cmds[0]}; then {cmds[1]} (the unit refresh "
               "this update skipped)" if state == "venv-unsynced" else f"Resolve it with: {cmds[0]}")
        how += f". Then remove {self._incomplete_path()}" if kept else ""
        head = res.data.get("new_head_short") or "the new version"
        return (self._with_cleanup_note(
                    res, f"recovery-required: the update was applied, but {what}; the "
                         f"self-update state record could not be written ({err})"
                         + ("" if kept else "; `lhpc status` may still show an earlier state")
                         + f". The checkout is at {head}. {how}."),
                cmds, {"state_record_error": err})

    def _units_stale_outcome(self, res: ActionResult, detail: str) -> tuple[str, list, dict]:
        from .updater_units import boot_restore_effect
        return self._incomplete_outcome(res, "units-stale", "the managed systemd units could NOT be "
                                        f"refreshed ({detail}); "
                                        + boot_restore_effect(detail if detail.startswith(self._UNITS_CHECKED) else ""))

    def _resumes_sync(self, res: ActionResult) -> bool:
        """An apply that found the checkout current while `venv-unsynced` is recorded — or while
        the venv's recorded version differs from the checkout's (a failed sync whose record was
        never written) or cannot be read on either side (fail closed: the sync is idempotent) —
        runs the sync (and the unit refresh) it skipped."""
        from . import selfupdate
        return (bool(res.ok) and bool(res.data.get("already"))
                and (self.self_update_incomplete()[0] == "venv-unsynced"
                     or bool(selfupdate.venv_unsynced(selfupdate.repo_root()))))

    def _repair_integration_steps(self, *, restart: bool = True) -> ActionResult:
        """OPERATOR / migration: install/restore the COMPLETE canonical unit set (`updater_units.ALL_UNITS`) for this runtime root, then daemon-reload, verify the active fragments and the files, enable both request watchers (`--now`), the web unit and the boot-restore unit. Where systemd does not run on this machine the installed files are enough (`not_loaded`). With `restart=True` (CLI default) also restart the console; with
        `restart=False` (the web self-repair bridge) leave the running console alone so the update
        itself bounces it. Refuses while an uninstall guard or request/in-flight evidence exists,
        or when an existing unit is not provably this deployment's."""
        from . import runtime_fs, updater_units
        root = str(self._paths.runtime_root)
        _, checkout, venv = updater_units.deployment_paths(root)
        import os.path as _op
        if not _op.isdir(_op.join(checkout, ".git")):
            return ActionResult(False, "Not a self-hosted deployment (no checkout at "
                                f"{checkout}) — cannot manage web/updater units.",
                                data={"not_self_hosted": True},
                                details=["  nothing to run here — lhpc runs from a dev checkout "
                                         "or a copy, not the self-hosted layout install.sh makes; "
                                         "the web/updater units are managed only there"])
        if self.uninstall_guard_blocks():
            return ActionResult(False, "An uninstall is in progress (.lhpc-uninstalling present) — "
                                "recover it first (`lhpc self-update --recover-request`).",
                                data={"uninstalling": True},
                                next_commands=["lhpc self-update --recover-request"])
        if self.classify_request() != "absent":
            return ActionResult(False, "An update request is pending/in-flight — run "
                                "`lhpc self-update --recover-request` first.",
                                data={"request_present": True},
                                next_commands=["lhpc self-update --recover-request"])
        ud = self._user_unit_dir()
        # The units log with StandardOutput=append:{root}/logs/... — systemd creates the FILE but not
        # the directory, and a repaired root may predate/have lost it (bootstrap normally makes it).
        # Without this the web unit fails to start on `append:` open.
        try:
            runtime_fs.mkdir(self._paths, "logs")
        except Exception:
            pass
        try:
            actions = updater_units.write_set(ud, root)
        except ValueError as exc:
            return ActionResult(False, str(exc), data={"write_refused": True},
                                details=["  nothing to run here — the box's operator moves the "
                                         "unit file(s) named above out of the user unit folder, "
                                         "then repairs again"])
        S = 20.0
        reload_res = self._system.runner.run(["systemctl", "--user", "daemon-reload"], timeout=S)
        if reload_res.returncode != 0 and not self._system.fs.exists("/run/systemd/system"):   # sd_booted(3)
            return ActionResult(True, "unit files installed, not loaded: systemd does not run here. Once it does, "
                                "run `lhpc self-update --repair-integration`.",
                                details=tuple(f"  {k}: {a}" for k, a in actions),
                                data={"actions": dict(actions), "not_loaded": True})
        if reload_res.returncode != 0:
            return ActionResult(False, "systemctl --user daemon-reload failed after writing the units "
                                "— not proceeding (the units are on disk but not activated). Run the repair in a "
                                "login shell of this user (a `sudo -iu` shell does not reach the user's systemd), "
                                "or check `systemctl --user status`.", data={"daemon_reload_failed": True},
                                next_commands=["systemctl --user status",
                                               "lhpc self-update --repair-integration"])
        # Authoritative loader check (operator shell HAS the bus): the ACTIVE fragment must be our
        # file AND carry NO drop-ins — a drop-in can override the sandbox / ExecStart /
        # InaccessiblePaths of the vetted unit — AND the file must still read `ok` (it can change after
        # the write); each condition FAILS the repair before we enable/restart/write the marker.
        for kind in updater_units.ALL_UNITS:
            show = self._system.runner.run(
                ["systemctl", "--user", "show", "-p", "FragmentPath", "-p", "DropInPaths", kind],
                timeout=S)
            out = (show.stdout or "")
            props = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
            want = str(ud / kind)
            if props.get("FragmentPath") != want:
                return ActionResult(False, f"After writing units, {kind} still loads a different "
                                    f"fragment ({out.strip()[:120]}). A higher-priority unit or "
                                    "mask shadows it — resolve manually.", data={"shadowed": kind},
                                    next_commands=[f"systemctl --user cat {kind}",
                                                   "lhpc self-update --repair-integration"])
            if props.get("DropInPaths", "").strip():
                return ActionResult(False, f"{kind} has an active drop-in override "
                                    f"({props['DropInPaths'].strip()[:120]}) — it can override the "
                                    "sandbox; remove it, then repair.", data={"dropin": kind},
                                    next_commands=[f"systemctl --user cat {kind}",
                                                   "lhpc self-update --repair-integration"])
            if (seen := updater_units.verify(ud, kind, root, checkout, venv)) != updater_units.OK:
                return ActionResult(False, f"{kind} changed while the units were installed ({seen}) — not "
                                    "proceeding; run the repair again.", data={"not_canonical": kind},
                                    next_commands=["lhpc self-update --repair-integration"])
        # Enable both watchers, and START them now so a request marker is caught even before the web
        # is (re)started under the new unit. Every step's return code is CHECKED and fails the repair
        # truthfully — a partial integration is never reported as success, and the root marker is
        # written ONLY after all required steps prove they succeeded. NOTE the nginx-restart watcher's
        # deliberate startup-recovery semantics: `--now` with a stale request present fires ONE
        # restart immediately — marker consumed, fresh nginx (rate-limited; chosen, not accidental).
        watchers = ((updater_units.PATH_UNIT, "request watcher", "path_watcher_failed"),
                    (updater_units.RESTART_PATH_UNIT, "nginx-restart watcher", "restart_watcher_failed"))
        for unit, what, failed in watchers:
            en = self._system.runner.run(["systemctl", "--user", "enable", "--now", unit], timeout=S)
            if en.returncode != 0:
                return ActionResult(False, f"Installed the units but could not enable/start the {what} ({unit}) — "
                                    f"not proceeding. Check `systemctl --user status {unit}`.", data={failed: True},
                                    next_commands=[f"systemctl --user status {unit}",
                                                   "lhpc self-update --repair-integration"])
        web_en = self._system.runner.run(["systemctl", "--user", "enable", updater_units.WEB_UNIT],
                                         timeout=S)
        if web_en.returncode != 0:
            return ActionResult(False, "Could not enable the web service (lhpc-web.service) — not "
                                "proceeding.", data={"web_enable_failed": True},
                                next_commands=["systemctl --user status lhpc-web.service",
                                               "lhpc self-update --repair-integration"])
        # Boot restore: plain `enable` (NEVER --now — enabling must not trigger a restore run;
        # restoration is additionally gated on [boot] restore + a canonical enabled web unit).
        # Systemd is demonstrably available at this point, so an enable failure is a REPAIR
        # FAILURE — never fail-soft-and-report-success for an autonomous process starter.
        br_en = self._system.runner.run(["systemctl", "--user", "enable",
                                         updater_units.BOOT_RESTORE_UNIT], timeout=S)
        if br_en.returncode != 0:
            return ActionResult(False, "Could not enable the boot-restore unit "
                                "(lhpc-boot-restore.service) — not proceeding.",
                                data={"boot_restore_enable_failed": True},
                                next_commands=["systemctl --user status lhpc-boot-restore.service",
                                               "lhpc self-update --repair-integration"])
        # The watchers MUST be active now — in BOTH modes (a migration's still-running OLD web does not
        # pull them up via Wants=, and a CLI repair must not silently leave one down) — otherwise a queued
        # request is never consumed. Fail BEFORE writing the root marker / restarting.
        for unit, what, failed in watchers:
            act = self._system.runner.run(["systemctl", "--user", "is-active", "--quiet", unit], timeout=S)
            if act.returncode != 0:
                return ActionResult(False, f"The {what} ({unit}) is not active after enable --now — not proceeding. "
                                    f"Check `systemctl --user status {unit}`.", data={failed: True},
                                    next_commands=[f"systemctl --user status {unit}",
                                                   "lhpc self-update --repair-integration"])
        if restart:
            rst = self._system.runner.run(["systemctl", "--user", "restart", updater_units.WEB_UNIT],
                                          timeout=S)
            if rst.returncode != 0:
                # The unit appends the console's output to this file (StandardOutput=append:), so
                # it is where the reason is; the operator's own user journal may not be readable.
                web_log = self._paths.runtime_root.joinpath(*updater_units.WEB_LOG_REL)
                return ActionResult(False, "Installed and enabled the units but the web console "
                                    "restart FAILED — the repair is NOT marked complete. Check "
                                    f"`systemctl --user status {updater_units.WEB_UNIT}` and "
                                    f"`tail -n 50 {web_log}`.",
                                    data={"web_restart_failed": True},
                                    next_commands=[f"systemctl --user status {updater_units.WEB_UNIT}",
                                                   f"tail -n 50 {web_log}"])
        self._write_root_marker()          # ONLY after every required integration step succeeded
        details = [f"  {k}: {a}" for k, a in actions]
        details.append(self._enable_linger(S))
        return ActionResult(True, "Web + one-click updater integration installed/repaired.",
                            details=tuple(details), data={"actions": dict(actions)})

    def _user_bus_ok(self, timeout: float = 20.0) -> bool:
        """Cheap, read-only: can this process reach the user's systemd? The canonical web unit blocks its bus."""
        return self._system.runner.run(["systemctl", "--user", "show", "-p", "Version"],
                                       timeout=timeout).returncode == 0

    def _enable_linger(self, timeout: float) -> str:
        """Boot autostart: a `systemctl --user` unit only starts at LOGIN unless the user lingers.
        Installed roots get this from install.sh; a repaired one did not — so repair enables it too.

        ALWAYS attempted (never gated on INVOCATION_ID): the web self-repair bridge runs from a
        managed non-canonical web unit that still has the user bus, and gating would silently deny it boot
        autostart. FAIL-SOFT by contract — a linger failure NEVER fails the repair/update; where the
        bus is unavailable (the canonical web unit blocks %t/bus) we return the shell command."""
        user = _linger_user()
        if not user:
            return f"  linger: could not resolve the user — run: {linger_command()}"
        r = self._system.runner.run(["loginctl", "enable-linger", user], timeout=timeout)
        if getattr(r, "not_found", False) or r.returncode != 0:
            return f"  linger: NOT enabled — for autostart at boot run: {linger_command()}"
        return f"  linger: enabled for {user} — the console now autostarts at boot"

    @invalidates_snapshot
    def self_update_repair_and_trigger(self, *, overwrite: bool = False,
                                       queue: bool = True) -> ActionResult:
        """WEB one-click that also MIGRATES a non-canonical same-root deployment (old/`%h` units, no
        `.path`) to the canonical set, then updates — in one click. Compatibility bridge ONLY: it
        needs the user bus, which succeeds only while the console runs the not-yet-hardened unit;
        once the canonical bus-blocked web unit is active the bus preflight fails and this returns
        shell guidance WITHOUT writing anything. Auto-repair is allowed ONLY for
        `missing`/`modified_ours` units — never `ambiguous`/`foreign`/`overridden`/`unsafe`/
        `unreadable`/recovery states."""
        from . import updater_units
        # Managed-service gate FIRST — the web->systemctl bridge must run only for the non-canonical
        # managed unit, never a foreground `lhpc web`, so no units/marker are written by one.
        if not os.environ.get("INVOCATION_ID"):
            return ActionResult(
                False, "One-click update needs the managed web service (systemd). This console is "
                "running in the foreground.",
                details=["  lhpc self-update --repair-integration   "
                         "# installs + enables + starts the service, and enables boot autostart",
                         "  lhpc self-update --apply                # then update"],
                next_commands=["lhpc self-update --repair-integration", "lhpc self-update --apply"],
                data={"not_managed": True})
        integ = self.updater_integration()
        status = integ["status"]
        if status == "ok":
            return self.self_update_trigger(overwrite=overwrite, queue=queue)   # nothing to migrate
        # Refuse recovery / pending-request / uninstall BEFORE any preflight or write.
        if status == "recovery_required":
            return ActionResult(False, "A previous update needs recovery first — run "
                                "`lhpc self-update --recover-request`.", data={"recovery_required": True},
                                next_commands=["lhpc self-update --recover-request"])
        if self.uninstall_guard_blocks():
            return ActionResult(False, "An uninstall is in progress — recover it first.",
                                data={"uninstalling": True},
                                next_commands=["lhpc self-update --recover-request"])
        if self.classify_request() != "absent":
            return ActionResult(False, "An update request is already pending — the console is about "
                                "to update.", data={"request_present": True},
                                details=["  nothing to run here — the queued update starts by "
                                         "itself; wait for the console to come back"])
        # Fixable ONLY when every non-OK unit is missing/modified_ours (an ambiguous/foreign/
        # overridden/unsafe/unreadable unit is NOT auto-repairable).
        fixable_set = (updater_units.OK, updater_units.MISSING, updater_units.MODIFIED_OURS)
        per = integ.get("per_unit", {})
        bad = {k: v for k, v in per.items() if v not in fixable_set}
        if bad and all(v == updater_units.COMPATIBLE for v in bad.values()):
            # Another release's units: ours, but this update does not rewrite them; the unit repair does.
            return ActionResult(False, "The units are another release's (compatible): run "
                                "`lhpc self-update --repair-integration` from an operator shell, "
                                "then update.", data={"integration": status, "compatible": True},
                                next_commands=["lhpc self-update --repair-integration"])
        if bad:
            detail = ", ".join(f"{k}: {v}" for k, v in bad.items())
            return ActionResult(False, "The web/updater units are not safely this deployment's "
                                f"({detail}) — resolve them manually, then update.",
                                data={"integration": status, "unfixable": bad},
                                details=["  nothing to run here — the units named above were "
                                         "changed or replaced outside lhpc; the box's operator "
                                         "restores or removes them from a shell, then runs the "
                                         "update again"])
        # Bus preflight: a hardened (bus-blocked) console fails here BEFORE any write and gets shell guidance.
        if not self._user_bus_ok():
            return ActionResult(False, "This console can't install systemd units itself (the user "
                                "bus is unavailable). From a shell on this machine run "
                                "`lhpc self-update --repair-integration`, then click Update.",
                                data={"bus_unavailable": True},
                                next_commands=["lhpc self-update --repair-integration"])
        rep = self.self_update_repair_integration(restart=False)
        if not rep.ok:
            return rep
        if self.updater_integration()["status"] != "ok":                # repair must have converged
            return ActionResult(False, "Unit repair did not fully converge — run "
                                "`lhpc self-update --repair-integration` from a shell.",
                                data={"repair_incomplete": True},
                                next_commands=["lhpc self-update --repair-integration"])
        return self.self_update_trigger(overwrite=overwrite, queue=queue)

    def _write_root_marker(self) -> None:
        import time as _time

        from . import runtime_fs, updater_units
        payload = json.dumps({"schema_version": 1, "root": str(self._paths.runtime_root),
                              "created": int(_time.time())})
        runtime_fs.write_marker(self._paths, self._paths.under(updater_units.ROOT_MARKER), payload)
