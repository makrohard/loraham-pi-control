"""The restart of nginx at the end of a webserver Apply (`ControllerService.webserver_apply`): by its unit from an
operator's shell, the console's check that the restart watcher can do it, the restart that waits until the console has
answered the browser, whose connection the restart cuts, and the pause that keeps the restart helper within its unit's
start limit.
"""
from __future__ import annotations

import dataclasses
import json
import time

from . import proxy_rerender, reslock, runtime_fs, updater_units
from . import webserver as _ws
from .paths import Paths
from .service_base import ActionResult

# lhpc-nginx-restart.service may start 3 times in 60 s (its StartLimit lines). One start more fails its watcher too, and
# then no request is served until a repair. The second on top keeps a rounded clock on the safe side.
STARTS, WINDOW_S = 3, 61.0
_TIMES_REL = ("state", "nginx-restart.times")


def _recent_starts(paths: Paths) -> list:
    """The noted starts of the last `WINDOW_S`, oldest first: `time.monotonic()`, one clock for every process
    of a boot. A time from an earlier boot can lie in the future and is left out. No note or a damaged one: []. One that
    cannot be read raises OSError: the starts in it still count."""
    try:
        noted = json.loads(runtime_fs.read_text_regular(paths, paths.under(*_TIMES_REL)))
        now = time.monotonic()
        return sorted(float(t) for t in noted if 0 <= now - float(t) < WINDOW_S)
    except (FileNotFoundError, ValueError, TypeError):
        return []


def _note(paths: Paths, starts: list) -> None:
    runtime_fs.atomic_write(paths, paths.under(*_TIMES_REL), json.dumps(starts[-STARTS:]), 0o600)


def note_start(paths: Paths) -> None:
    """The restart helper started: its own time replaces the one `leave_request` noted for it. When that cannot be
    written, the noted one stays and still counts."""
    try:
        _note(paths, [*_recent_starts(paths)[:-1], time.monotonic()])
    except (OSError, ValueError):
        pass


def pause_s(paths: Paths, starts: list | None = None) -> float:
    """How long the next restart request has to wait so that the helper stays within its start limit. `starts`: what the
    caller read already."""
    starts = _recent_starts(paths) if starts is None else starts
    return max(0.0, starts[-STARTS] + WINDOW_S - time.monotonic()) if len(starts) >= STARTS else 0.0


def leave_request(paths: Paths, wait: bool = True) -> bool:
    """Ask the restart watcher for a restart, after the pause that the restarts of the last minute demand. False: that
    pause is due and the caller does not `wait`. The lock makes the look at the noted starts and the new request one step
    for every process. The start is noted before the request: without the note there is no request."""
    request = paths.under(*updater_units.NGINX_RESTART_REQUEST_REL)
    while True:
        with reslock.operation_lock(paths, "nginx-restart", "nginx-restart-request", blocking=True):
            if request.exists():                           # a restart is already queued: ride it
                return True
            starts = _recent_starts(paths)
            pause = pause_s(paths, starts)
            if not pause:
                _note(paths, [*starts, time.monotonic()])
                runtime_fs.open_marker_excl(paths, request, "restart\n").close()
                return True
        if not wait:
            return False
        time.sleep(pause)                                  # then look again: another process can restart nginx too


def pause_refusal() -> ActionResult:
    """The result of an Apply in a web request when a restart would have to wait."""
    return ActionResult(False, proxy_rerender.PRESS_APPLY_LATER, data={"reason": "restart-pause"})


def later(svc, restart, evidence: dict) -> ActionResult:
    """The result of an Apply whose restart is still to run: `data["restart"]` runs it and returns the final result."""
    def run() -> ActionResult:
        try:
            return restart()
        finally:
            svc.invalidate_snapshot()
    return ActionResult(True, "webserver configuration applied; nginx restarts to move the listener",
                        data={**evidence, "restart": run})


def wrap(ar: ActionResult, result) -> ActionResult:
    """`result(ar)`, a caller's own result made of an Apply's; a restart still to run ends in `result` of its result."""
    out, run = result(ar), ar.data.get("restart")
    return dataclasses.replace(out, data={**out.data, "restart": lambda: result(run())}) if run else out


def watcher_refusal(svc) -> ActionResult | None:
    """The refusal when the restart watcher's units are not the expected ones, else None."""
    root = str(svc._paths.runtime_root)
    _, checkout, venv = updater_units.deployment_paths(root)
    user_dir = svc._user_unit_dir()
    hatch_ok = all(
        updater_units.verify(user_dir, k, root, checkout, venv) == updater_units.OK
        for k in (updater_units.RESTART_UNIT, updater_units.RESTART_PATH_UNIT))
    if not hatch_ok:
        return ActionResult(
            False, "configuration applied, but the bind change needs an nginx restart, which the web "
            "console cannot do, and the restart watcher could not be verified: run "
            "`lhpc self-update --repair-integration` once, or `lhpc webserver apply` from a shell.",
            next_commands=["lhpc self-update --repair-integration", "lhpc webserver apply"])
    return None


def by_unit(svc, cfg, proxies, record, listeners_ok) -> ActionResult:
    """Move a listener by restarting nginx's unit, then check the listeners again. `record` stores the policy."""
    rstate, rmsg2 = _ws.restart(svc._system, svc._paths)
    if rstate != "restarted":
        # Evidence for the failed result, no second chance: a dead nginx has "absent" listeners.
        ev = svc._ws_verify(cfg, proxies)
        return ActionResult(False, f"nginx restart failed: {rmsg2}",
                            next_commands=["systemctl --user restart lhpc-nginx.service",
                                           "lhpc webserver logs"], data=ev)
    ev = svc._ws_verify(cfg, proxies)
    if listeners_ok(ev):
        record()
        return ActionResult(True, "webserver configuration applied; nginx restarted to move "
                            "the listener", data=ev)
    scope = ev.get("effective", {}).get("listener_scope", "unknown")
    stuck = ev["checks"].get("stack_listener_mismatch_stacks", [])
    what = (f"the console listener is still '{scope}' (desired remote_exposed="
            f"{cfg.remote_exposed})" if ev["checks"].get("remote_listener_matches") != "ok"
            else f"stack proxy listener(s) did not rebind: {', '.join(stuck)}")
    return ActionResult(
        False, f"configuration applied but {what} — the bind change did not take effect even "
        "after an automatic restart; inspect the nginx error log", details=[rmsg2],
        next_commands=["systemctl --user restart lhpc-nginx.service",
                       "lhpc webserver logs"], data=ev)
