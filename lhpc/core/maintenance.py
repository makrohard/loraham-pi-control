"""The console's maintenance pass: housekeeping tasks the web's watchdog pass (`network_watch_pass`) runs in a fixed
order with one outcome each (`run`), and the record of each task's last success and last failure
(`state/maintenance.json`), which `lhpc doctor` and the dashboard read."""

from __future__ import annotations

import json
import time
from enum import Enum

from . import runtime_fs, utcstamp
from .paths import PathContainmentError

RECORD = ("state", "maintenance.json")
_RECORD_MAX = 64 * 1024
_MESSAGE_MAX = 300
# A record whose newest pass is older than this is shown as stale: three times the longer sleep between two passes
# (300 s, web `network_watch_pass`). The age is counted by `time.monotonic()`, which a clock change does not move: on
# Linux it is one clock for every process since the boot, so `lhpc doctor` can read the console's number.
STALE_S = 900


class Outcome(str, Enum):
    OK = "ok"
    FAILED = "failed"


def _firewall(svc):
    svc.firewall_auto_pass(background=True)     # a refusal shows on the Firewall page; it is no failed task
    return Outcome.OK, "checked"


def _apply(svc):
    r = svc.webserver_apply_complete_pending()
    if r is None:
        return Outcome.OK, "no deferred Apply ready"
    return (Outcome.OK if r.ok else Outcome.FAILED), r.summary


def _crl(svc):
    return Outcome.OK, ("rebuilt or reload retried" if svc.crl_refresh_if_expired() else "current")


def _clock(svc):
    state = svc.pki_clock_normalise()
    if state == "reload-pending":
        return Outcome.FAILED, "certificates normalised, nginx did not reload (reload-pending)"
    return Outcome.OK, state


def _caps(results: dict):
    errors = [f"{name}: {res}" for name, res in results.items() if str(res).startswith("error")]
    if errors:
        return Outcome.FAILED, "; ".join(errors)
    return Outcome.OK, f"{len(results)} checked"


def _rf_logs(svc):
    svc.rflog_roll_native_all()
    return Outcome.OK, "rolled where due"


def _attention(svc):
    """A stored ✕ of Needs attention (`attention.closed`) is cleared here once its set changed (`attention.banner`)."""
    from . import attention
    if not attention.closed(svc):
        return Outcome.OK, "nothing closed"
    attention.banner(svc)
    return Outcome.OK, "checked"


# The pass, in its order: (task name, the call). The names are the record's keys.
TASKS = (
    ("firewall", _firewall),                  # first: a deferred Apply that waits for it finishes in this pass
    ("deferred-apply", _apply),
    ("crl-refresh", _crl),
    ("clock-normalise", _clock),
    ("start-logs", lambda svc: _caps(svc.cap_start_logs())),
    ("controller-logs", lambda svc: _caps(svc.cap_controller_logs())),
    ("rf-logs", _rf_logs),
    ("attention", _attention),
)


def _one_line(text) -> str:
    """Whitespace runs (newlines included) to one space, bounded."""
    return " ".join(str(text).split())[:_MESSAGE_MAX]


def run(svc) -> dict:
    """Run every task once, in order; return `{task: (Outcome, message)}`. A task that raises an
    `Exception` is that task's FAILED outcome and the next task still runs (a `BaseException`, e.g.
    KeyboardInterrupt, propagates). The outcomes are recorded (`record`); a record that cannot be
    written does not stop the pass and is reported as the `record` key's FAILED outcome."""
    out: dict = {}
    for name, task in TASKS:
        try:
            outcome, message = task(svc)
        except Exception as exc:
            outcome, message = Outcome.FAILED, f"{type(exc).__name__}: {exc}"
        out[name] = (outcome, _one_line(message))
    try:
        record(svc._paths, out, utcstamp.stamp())
    except (OSError, PathContainmentError) as exc:
        out["record"] = (Outcome.FAILED, _one_line(f"{RECORD[-1]} not written: {exc}"))
    return out


def _entry_ok(entry) -> bool:
    """One task's record has the shape `read` promises (a hand-edited one may not)."""
    return (isinstance(entry, dict) and isinstance(entry.get("last"), str)
            and all(isinstance(entry.get(k, {}), dict)
                    and all(isinstance(v, str) for v in entry.get(k, {}).values())
                    for k in ("last_success", "last_failure")))


def _load(paths) -> tuple[str, dict, int]:
    """`read`'s state and tasks, and the `time.monotonic()` second of the newest pass (0 when the file has none)."""
    path = paths.under(*RECORD)
    try:
        data = json.loads(runtime_fs.read_text_regular(paths, path, max_bytes=_RECORD_MAX))
    except FileNotFoundError:
        return "absent", {}, 0
    except (OSError, PathContainmentError, ValueError) as exc:
        return "unreadable", {"record": {"last": "failed", "last_failure": {
            "at": "", "message": _one_line(exc)}}}, 0
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, dict) or not all(_entry_ok(v) for v in tasks.values()):
        return "unreadable", {"record": {"last": "failed", "last_failure": {
            "at": "", "message": "not a maintenance record"}}}, 0
    up = data.get("up")
    return "ok", tasks, up if type(up) is int else 0


def read(paths) -> tuple[str, dict]:
    """`(state, tasks)`: state "absent" (no record file), "unreadable" (with the reason as the only
    task's message under the key "record") or "ok"; tasks `{name: {"last": "ok"|"failed",
    "last_success": {"at", "message"}, "last_failure": {"at", "message"}}}` (either may be
    missing)."""
    return _load(paths)[:2]


def record(paths, outcomes: dict, at: str) -> None:
    """Merge one pass's outcomes into the record: each task's `last` outcome, and its
    `last_success` or `last_failure` replaced by this pass's. An unreadable record is replaced."""
    state, tasks = read(paths)
    tasks = tasks if state == "ok" else {}
    for name, (outcome, message) in outcomes.items():
        entry = dict(tasks.get(name) or {})
        entry["last"] = outcome.value
        entry["last_success" if outcome is Outcome.OK else "last_failure"] = {
            "at": at, "message": message}
        tasks[name] = entry
    text = json.dumps({"version": 1, "tasks": tasks, "up": int(time.monotonic())}, sort_keys=True) + "\n"
    runtime_fs.atomic_write(paths, paths.under(*RECORD), text, 0o600)


def failing(paths) -> list[tuple[str, str, str]]:
    """`(task, UTC time of the failure or "", message)` per task whose last outcome failed — an
    unreadable record is one such row (task "record"), and so is, once the box is up for longer than `STALE_S`, a
    record whose newest pass is older than that or from before the boot (its writes fail, or no pass runs: what it
    shows is no longer current; no failure time, the message names the last pass).
    Empty when every recorded task's last outcome is ok and the record is not stale, or there is no record (`read`
    tells those apart)."""
    state, tasks, up = _load(paths)
    order = [n for n, _ in TASKS] + sorted(set(tasks) - {n for n, _ in TASKS})
    rows = [(n, tasks[n].get("last_failure", {}).get("at", ""),
             tasks[n].get("last_failure", {}).get("message", ""))
            for n in order if n in tasks and tasks[n].get("last") != "ok"]
    now = int(time.monotonic())
    if state == "ok" and now > STALE_S and not 0 <= now - up <= STALE_S:      # below 0: written before the boot
        newest = max((e.get(k, {}).get("at", "") for e in tasks.values()
                      for k in ("last_success", "last_failure")), default="?")
        rows.append(("record", "", f"stale — last written {newest}; what is shown may be out of date"))
    return rows
