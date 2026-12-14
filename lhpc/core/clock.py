"""Clock policy, from explicit inputs (the kernel's sync state, `now`). It reads no file or host
(the kernel probe is `service_system.read_kernel_time_state`); it reads the clock only when `now`
is not given, and only after the kernel checks."""
from __future__ import annotations

import time

from .doctor_findings import Finding

# The earliest date this software can run: a clock reading before it is wrong, not just unsynchronised.
# Shared by the clock gate below, the Time row's "bad" floor and provisional PKI issuance (pki.py), which
# uses it as the fixed notBefore of material minted while the clock is unverified.
PKI_NOT_BEFORE = 1_735_689_600   # 2025-01-01T00:00:00Z
GREEN_MAXERROR_US = 1_000_000    # <= 1 s of estimated error: the gate's bound, the Time row's green


# --- the clock gate the PKI uses -------------------------------------------------------------
# ONE predicate, so nothing downstream has to invent what "verified" means. It answers a narrower
# question than the Time row: not "is this clock good enough to show the operator", but "may this
# clock date material that outlives the boot".
#
# What it CANNOT do, stated so nothing claims otherwise: prove the time is CORRECT. LHPC reads
# the kernel's synchronisation evidence, not a trusted date. A source that is synchronised and
# wrong passes this gate, and a rolled-back GPS receiver is exactly such a source. The property
# actually enforced is "unverified or unsynchronised time may not mutate the PKI".
# NOTE: verdict() deliberately uses NO filesystem timestamps. See its docstring.
def verdict(kernel: dict | None, now: float | None = None) -> tuple[bool, str]:
    """(ok, reason) for the kernel state `kernel` ({"synced": bool, "maxerror_us": int}, or None
    when it could not be read) at the realtime `now` (when None: the clock, read after the kernel
    checks). `reason` is operator-facing and names what failed, never just "bad clock"; it is ""
    when ok.

    Three conditions, all from evidence that already exists:
      1. the kernel says synchronised (not STA_UNSYNC, and ntp_adjtime did not return TIME_ERROR);
      2. maxerror is inside GREEN_MAXERROR_US -- the same bound the Time row calls green;
      3. the clock is at or above PKI_NOT_BEFORE -- a STABLE compile-time lower bound.

    File mtimes are NOT an input: they were written by the same possibly-wrong clock. A CRL minted while
    the clock was a year fast has an mtime a year ahead, so an mtime floor would reject the corrected time,
    and would block CRL repair until the clock caught up with that mtime (the repair needs a verified clock).
    `PKI_NOT_BEFORE` is independent of the clock being checked; mtimes stay diagnostics only (the Time
    row's write floor labels an implausible clock).

    _CLOCK_EPOCH_FLOOR from the GPS time source is deliberately NOT an input: this must hold on a
    box that never re-ran bootstrap and has no such floor.
    """
    if kernel is None:
        return False, "kernel time state unavailable — cannot tell whether the clock is synchronised"
    if not kernel["synced"]:
        return False, "the clock is not synchronised (no time source has set it yet)"
    maxerror = int(kernel["maxerror_us"])
    if maxerror > GREEN_MAXERROR_US:
        return False, (f"the clock's estimated error is {maxerror / 1_000_000:.1f} s, above the "
                       f"{GREEN_MAXERROR_US / 1_000_000:.0f} s this needs")
    stamp = time.time() if now is None else now
    if stamp < float(PKI_NOT_BEFORE):
        return False, ("the clock reads "
                       f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(stamp))}, before the "
                       "earliest date this software can plausibly run")
    return True, ""


# The operator's way past the gate: a parameter on the call, never a stored setting, so it cannot leak into
# the next operation. It is separate from every destructive confirmation ("replace my certificates" is not
# "I accept this box's clock is unverified"); the flag names what the operator accepts.
CLOCK_OVERRIDE_FLAG = "--accept-unverified-clock"


def clock_refusal(reason: str, what: str) -> str:
    """The refusal text. Names the clock as the cause, what was NOT done, and the exact way to
    proceed anyway -- a refusal the operator cannot act on is a dead end, not a safeguard."""
    return (f"refusing to {what}: {reason}. Nothing was changed. "
            f"Fix the clock (see `lhpc doctor`), or accept the risk with {CLOCK_OVERRIDE_FLAG}.")


def _gps_time(severity, what):
    return Finding("gps", "gps-time", severity, f"gps time: {what}")


def gps_time_line(runner) -> list:
    """The doctor's GPS-time finding: [] when there is nothing to say. Read-only: `chronyc -n -c sources` (the `#`
    row named GPS; field 5 is its reach), `pgrep -x gpsd` (a gpsd process) and `systemctl is-active gpsd.service`.
    - reach 0, a gpsd process, the unit not active: a gpsd started by hand as a user; it serves positions but cannot
      write chrony's root-only SHM, so the clock never follows the GPS;
    - reach 0 with the unit active: chrony has no GPS samples yet (a receiver without a fix);
    - unreadable chronyc: "not known", never "fine"; no chronyc at all (exit 127), no GPS refclock, samples arriving,
      or no gpsd running: nothing to say."""
    try:
        r = runner.run(["chronyc", "-n", "-c", "sources"], 2.0)
    except FileNotFoundError:
        return []
    except OSError:
        return [_gps_time("info", "not known (chronyc could not run)")]
    if r.returncode == 127:
        return []
    if r.returncode != 0:
        return [_gps_time("info", "not known (chronyc sources unreadable)")]
    rows = [ln.split(",") for ln in r.stdout.splitlines()]
    gps = [f for f in rows if len(f) > 5 and f[0] == "#" and f[2] == "GPS"]
    if not gps or gps[0][5] not in ("0", ""):
        return []
    try:
        proc = runner.run(["pgrep", "-x", "gpsd"], 2.0)
        unit = runner.run(["systemctl", "is-active", "gpsd.service"], 2.0)
    except OSError:
        return [_gps_time("info", "chrony has no GPS samples (reach 0); whether gpsd runs is not known")]
    service = unit.returncode == 0 and unit.stdout.strip() == "active"
    if service:
        return [_gps_time("info", "chrony has no GPS samples yet (gpsd runs as its service; the receiver may have no "
                          "fix)")]
    if proc.returncode == 0:
        return [_gps_time("warn", "a gpsd runs outside its systemd service and chrony has no GPS samples (reach 0) — a "
                          "gpsd started by hand cannot feed chrony; stop it and run `sudo systemctl start gpsd`")]
    return []
