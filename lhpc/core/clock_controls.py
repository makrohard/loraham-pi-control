"""The Time page's two actions: the switch "Use NTP/GPS if available" and setting the clock once.

Both go through the system's own `timedate1` service, which a polkit rule opens to LHPC's user (`deps.clock_rule_text`).
Where fake-hwclock is installed, a set is then saved through the unit `deps.CLOCK_SAVE_UNIT`, which the same rule lets
that user start.
LHPC stores nothing: the switch is read from the system's files, so a result says what they say, whatever a call answered.
"""

from __future__ import annotations

import os
import time

from . import clock_sources, deps, pki, reslock
from .clock_page import clock_text
from .service_base import ActionResult

ACTIONS = ("org.freedesktop.timedate1.set-ntp", "org.freedesktop.timedate1.set-time")
ROWS = ("gnss", "rtc", "saved", "browser", "hand")       # the rows `use` sets the clock from; NTP's is the switch
SWITCH = '"Use NTP/GPS if available"'
SHELL_SET = "sudo timedatectl set-ntp false && sudo timedatectl set-time 'YYYY-MM-DD HH:MM:SS'"
_REPROBE_S = 60.0
_DAEMON_WAIT_S = 5               # a switched-off chrony needs a moment to end (4 s measured on a Zero 2W)
_NOTABLE_S = 60.0                # a smaller step is no reason to restart a stack
_UNREADABLE = {"gnss": "GNSS has no time with a date now", "rtc": "the hardware clock does not read",
               "saved": "there is no saved time", "browser": "the browser sent no time",
               "hand": "enter a date and a time"}


def supported(svc) -> bool:
    """Two checked rights plus the unit installation prerequisite: LHPC's user may do both actions (asked from polkit,
    as the rule's folder is closed to that user; cached 60 s) and the save unit's file is there. Starting the unit is
    not asked here: polkit answers that only to trusted callers (root or the action’s owner), so the start itself
    decides."""
    if not svc._system.fs.exists("/usr/bin/pkcheck"):                         # no polkitd, so no rule works
        return False
    if not svc._system.fs.exists(deps.CLOCK_SAVE_UNIT_PATH):
        return False
    now = time.monotonic()
    hit = getattr(svc, "_clock_right_memo", None)
    if hit is None or now - hit[1] >= _REPROBE_S:
        hit = svc._clock_right_memo = (all(
            svc._system.runner.run(["pkcheck", "--action-id", action, "--process", str(os.getpid())], 2.0).returncode == 0
            for action in ACTIONS), now)
    return hit[0]


def sync(svc, on: bool) -> ActionResult:
    """Turn the switch on or off. After a switch-on the next page has to find the time daemon: timedate1 answers when
    its start is queued, not when it runs."""
    try:
        with _lock(svc, "switch NTP/GPS"):
            why = _flip(svc, on)
            if on and why not in _REFUSED:
                _await_daemon(svc, True)
            state = _switch(svc)
    except reslock.ResourceBusy as busy:
        return _busy(busy)
    if why:                                   # the state may be as asked all the same, so the text gives it too
        return ActionResult(False, f"Switching NTP/GPS failed: {why}. {_switch_text(state)}")
    return ActionResult(state == ("on" if on else "off"), _switch_text(state))


def use(svc, row: str, value: str = "", apply: bool = False) -> ActionResult:
    """Set the clock once from `row`, with the switch off. `value`: the browser's epoch, the date and time entered
    ("YYYY-MM-DD HH:MM", the box's zone), or at apply the saved time the question showed.

    Without `apply` the question: `data` has the times, their difference and the `value` to send back."""
    if not apply:
        at = clock_sources.saved_epoch(svc._system.fs) if row == "saved" else _read(svc, row, value)
        why = _refusal(svc, row, at)
        return _question(svc, row, value, at) if not why else ActionResult(False, why)
    try:
        with _lock(svc, "set the clock"):
            return _set(svc, row, value)
    except reslock.ResourceBusy as busy:
        return _busy(busy)


# --- the target ------------------------------------------------------------------------------------------------------

def _read(svc, row: str, value: str) -> float | None:
    """The time (epoch) `row` gives now, None for none."""
    if row == "gnss":
        return clock_sources.gnss_epoch(svc.gps_monitor())
    if row == "rtc":
        return clock_sources.rtc_epoch(svc._system.fs)
    return _local_epoch(value) if row == "hand" else _number(value)


def _refusal(svc, row: str, at: float | None) -> str:
    """Why the clock is not set to `at`, "" when it may be: no time, one outside the span LHPC's own certificates can
    have, or one at which a certificate in use is not valid (that would lock a browser out)."""
    if at is None:
        return f"The clock was not set: {_UNREADABLE[row]}."
    first, last = (d.timestamp() for d in pki.PROVISIONAL_VALIDITY)
    if not first <= at <= last:                                # "nan" and "inf" too
        return f"The clock was not set: LHPC sets a time from {clock_text(first)} to {clock_text(last)} only."
    way_out = f"Replace or revoke that certificate, or set the time in a shell: {SHELL_SET}"
    try:
        window = pki.clock_window(svc._paths, time.time())
    except pki.PKIError as exc:
        return f"The clock was not set: {exc}. {way_out}"
    if window is None:
        return ""
    (start, first), (end, last) = window
    if at < start:
        return f"The clock was not set: the {first} is valid only from {clock_text(start)}. {way_out}"
    if at > end:
        return f"The clock was not set: the {last} is valid only to {clock_text(end)}. {way_out}"
    return ""


def _number(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def _local_epoch(value: str) -> float | None:
    try:
        return time.mktime(time.strptime(value, "%Y-%m-%d %H:%M"))
    except (ValueError, OverflowError):
        return None


# --- the question ----------------------------------------------------------------------------------------------------

def _question(svc, row: str, value: str, at: float) -> ActionResult:
    now = time.time()
    ahead = at - now
    notes = [f"{SWITCH} is switched off, so this time stays",
             "running stacks see the jump; restart a stack if it misbehaves"]
    if ahead < -_NOTABLE_S and any(svc.stack_running(s.id) for s in svc.stacks()):
        notes.append("The clock goes back: restart the running stacks afterwards, some wait until the old time has "
                     "come again.")
    if ahead > _NOTABLE_S and svc.stack_running("meshcore"):
        notes.append("If this time is wrong and MeshCore sends with it, other nodes ignore this node until that time "
                     "has really passed.")
    return ActionResult(True, "Set this box's clock?", details=[f"  [note] {n}" for n in notes], data={
        "now": clock_text(now, seconds=False), "new": clock_text(at, seconds=False), "change": change_text(ahead),
        "value": str(at) if row == "saved" else value})


def change_text(seconds: float) -> str:
    for name, unit in (("days", 86_400), ("hours", 3600), ("minutes", 60), ("seconds", 1)):
        if abs(seconds) >= 2 * unit:
            return f"{int(abs(seconds) // unit)} {name} {'forward' if seconds > 0 else 'back'}"
    return "less than 2 seconds"


# --- the system's calls ----------------------------------------------------------------------------------------------

def _set(svc, row: str, value: str) -> ActionResult:
    at, read = _read(svc, row, value), time.monotonic()      # the time read counts on from here
    if why := _refusal(svc, row, at):
        return ActionResult(False, why)
    was_on = _switch(svc) == "on"
    why = off = _flip(svc, False) if was_on else ""
    crl = saved = ""
    if not why:
        usec = round((at + time.monotonic() - read) * 1e6)
        why = _call(svc, 5, "SetTime", "xbb", str(usec), "false", "false")
        saved = "" if why else _save(svc)                       # before the CRL check: a power cut can undo the set
        # nginx refuses every client while its CRL is out of date. Checked after every tried set: one that timed out
        # may have set the clock all the same.
        crl = svc._crl_refresh()
    # The switch back waits for timedate1 7 s at most (its call 9 s), so the configured waits fit within nginx's 60 s;
    # after a timeout the answer says that the switch may still change.
    back = _flip(svc, True, wait=7) if why and was_on and off not in _REFUSED else ""
    state = _switch_text(_switch(svc))
    if back:                                                 # a time daemon that is still ending reads as "on"
        state += f" Switching it on failed: {back}. Reload the page in a moment: this may still change."
    if why:
        # A call that timed out may have set the clock all the same, so the text gives what the clock reads now.
        return ActionResult(False, f"Setting the clock failed: {why}. It reads {clock_text(time.time())} now. {state}",
                            data={"crl": crl})
    return ActionResult(True, f"The clock is set: {clock_text(time.time())}. {state}{saved}", data={"crl": crl})


def _save(svc) -> str:
    """Where fake-hwclock is installed, save the set clock through its unit at once (else it saves hourly and at a
    shutdown). "" or what the answer adds."""
    if not svc._system.fs.exists("/usr/sbin/fake-hwclock"):
        return ""
    res = svc._system.runner.run(["systemctl", "start", "--no-ask-password", deps.CLOCK_SAVE_UNIT], 8.0)
    if res.timed_out:              # a start that timed out may have saved all the same
        what = "The saved time could not be confirmed (no answer in time)"
    elif res.returncode != 0:
        what = f"The saved time was not updated ({(res.stderr.strip().splitlines() or [f'exit code {res.returncode}'])[0]})"
    else:
        return ""
    return (f" {what}; in a shell: sudo fake-hwclock save force. If this happens every time, run the command under "
            "Install or repair on the Time page again.")


def _flip(svc, on: bool, wait: int = 15) -> str:
    """`SetNTP`, waiting up to `wait` s for its answer; after a switch-off that was not refused, wait up to
    `_DAEMON_WAIT_S` s for the time daemon to end. "" or why the call failed."""
    why = _call(svc, wait, "SetNTP", "bb", "true" if on else "false", "false")
    if not on and why not in _REFUSED:
        _await_daemon(svc, False)
    return why


def _await_daemon(svc, runs: bool) -> None:
    """Wait until a time daemon runs, or until none does, up to `_DAEMON_WAIT_S` s."""
    for _ in range(_DAEMON_WAIT_S):
        _forget(svc)
        if bool(svc._time_daemons(svc._system.fs)) == runs:
            break
        time.sleep(1)


# timedated's answer when polkit wants a password, which `_call` never allows; it asks polkit before it acts, so
# nothing changed.
_REFUSED = ("Interactive authentication required",)


def _call(svc, timeout: int, method: str, signature: str, *args: str) -> str:
    """One call to timedate1, "" or why it failed. No password prompt: neither busctl nor the service may ask for one."""
    r = svc._system.runner.run(
        ["busctl", "--allow-interactive-authorization=no", f"--timeout={timeout}", "call", "org.freedesktop.timedate1",
         "/org/freedesktop/timedate1", "org.freedesktop.timedate1", method, signature, *args], timeout + 2.0)
    if r.timed_out:
        return "no answer in time"
    if r.returncode != 0:
        return ((r.stderr or "").strip().splitlines() or ["busctl failed"])[0].removeprefix("Call failed: ").rstrip(".")
    return ""


def _switch(svc) -> str:
    """The switch as the system holds it now, "on", "off" or "" (no sync service installed)."""
    _forget(svc)
    state = clock_sources.sync_state(svc._system.fs, svc._time_daemons(svc._system.fs))
    _forget(svc)                                             # the next page must not show a daemon that has ended since
    return state


def _forget(svc) -> None:
    """Drop what the Time row keeps for up to a minute: the time daemons and chrony's source."""
    svc._time_daemon_memo = svc._sync_source_memo = None


def _switch_text(state: str) -> str:
    return f"{SWITCH} is {state}." if state else "No time sync service is installed."


def _lock(svc, operation: str):
    return reslock.operation_lock(svc._paths, "clock", operation)


def _busy(busy) -> ActionResult:
    doing = busy.holder.get("operation") or "another change"           # the clock lock names no target
    return ActionResult(False, f"The clock is being changed right now ({doing}); try again.")
