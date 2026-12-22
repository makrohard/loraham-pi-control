"""The restart of nginx at the end of a webserver Apply (`ControllerService.webserver_apply`): by its unit from an
operator's shell, the console's check that the restart watcher can do it, and the restart that waits until the console has
answered the browser, whose connection the restart cuts.
"""
from __future__ import annotations

import dataclasses

from . import updater_units
from . import webserver as _ws
from .service_base import ActionResult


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
