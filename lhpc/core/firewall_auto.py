"""The firewall changes LHPC applies itself: one request to the root helper's socket, which the apply command
installs. The helper checks everything again; that a change limits SSH, LHPC asks before it saves it, not the helper.
Whether a request worked is read from the receipt, as after the command; without the socket, or after a refusal, the
command is the way."""

from __future__ import annotations

import fcntl
import json
import os
import socket
import time

from . import firewall as _fw
from . import open_ports, runtime_fs
from .paths import PathContainmentError
from .service_base import ActionResult

_ANSWER_WAIT_S = 15.0      # the helper waits up to 10 s for its lock; nginx gives a web request 60 s
OFF_NOTE = ("Off: LHPC no longer filters incoming connections. Other firewalls and network restrictions may still "
            "apply.")
_WORK_S = 3.0              # the part of it kept for the helper's work after its last look at the clock
_REFUSED = ("state", "firewall-auto.json")
_DRIFT = "the live rules are not the ones applied last"          # the helper's answer to rules somebody changed


def ask(request, path=None, wait_s=_ANSWER_WAIT_S) -> str:
    """Send one request, {"candidate": ...} or {"cleanup": <hash of the transition record it is for>}; the
    helper's answer, "" when there was none or only a part. After `until` the helper does not begin to apply it."""
    end, out = time.monotonic() + wait_s, b""

    def left():
        rest = end - time.monotonic()
        if rest <= 0:                              # also for a helper that keeps sending a little
            raise TimeoutError
        return rest
    request = {**request, "until": time.clock_gettime(time.CLOCK_BOOTTIME) + wait_s - _WORK_S}
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(left())
            s.connect(path or _fw.REQUEST_SOCKET)
            s.settimeout(left())
            s.sendall(json.dumps(request).encode("utf-8"))
            s.shutdown(socket.SHUT_WR)
            while len(out) < 65536:
                s.settimeout(left())
                chunk = s.recv(4096)
                if not chunk:
                    break
                out += chunk
    except OSError:
        return ""
    text, whole, _rest = out.decode("utf-8", "replace").rpartition(_fw.ANSWER_END)
    return text.strip() if whole else ""


def ready(svc) -> bool:
    """LHPC can ask: the request socket is there, the integration complete, its helper the one LHPC ships."""
    receipt = svc._fw_read_receipt()
    return (svc._system.fs.exists(_fw.REQUEST_SOCKET) and svc._fw_integration_present()
            and receipt is not None and receipt["integration_rev"] == _fw.integration_rev())


def refusal(svc, st=None) -> str:
    """Why the helper did not do what the status `st` still needs, "" when it needs nothing or no answer is kept.
    `st` reuses a status the caller already read."""
    st = svc.firewall_status() if st is None else st
    if st.get("config_ok") and st.get("live_ok"):
        key = _fw.record_hash(svc._fw_transition())
    else:
        key = st.get("intent_hash")
    try:
        rec = json.loads(runtime_fs.read_text_regular(svc._paths, svc._paths.under(*_REFUSED), max_bytes=8192))
        return rec["why"] if key and rec["for"] == key else ""
    except (OSError, PathContainmentError, ValueError, KeyError, TypeError):
        return ""


def run_pass(svc, background=False) -> str:
    """Bring the applied firewall to the saved settings where that is owed and LHPC can ask for it. One pass at
    a time on this box (console, start jobs, commands): the settings are read in its turn, so what it asks for is
    never older than what the pass before it asked for. A `background` pass does not ask again for what the
    helper refused, and it writes the apply script also where no request socket is: the command is the way there.
    It never raises over its own files: the caller's gate decides on the receipt. The answer is why it stopped, "" where
    the status says all (`advice`)."""
    if not background and not svc._system.fs.exists(_fw.REQUEST_SOCKET):
        return ""
    end = time.monotonic() + _ANSWER_WAIT_S
    try:
        with runtime_fs.open_lock(svc._paths, svc._paths.under("state", "locks", "firewall-auto.lock")) as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end - 2 * _WORK_S:      # too little left for a request of its own
                        return "another pass of LHPC is still at work"
                    time.sleep(0.1)
            return _locked(svc, background, end)
    except (OSError, PathContainmentError) as exc:
        return f"LHPC cannot use its own files: {exc}"


def _locked(svc, background, end) -> str:
    st = svc.firewall_status()
    if st["candidate"] is None:
        return ""
    # First, whatever comes of this pass: a radio or a port can be saved without writing the apply script, and the
    # status and the page name that command.
    rendered = svc.firewall_render()
    if not ready(svc):            # in its turn: an apply at work has its journal on the disk
        return ""
    if not st["config_ok"]:
        key, request = st["intent_hash"], {"candidate": st["candidate"]}
    elif st["live_ok"] and st["transitional"]:
        record = svc._fw_transition()
        if _kept_ports_in_use(svc, record):
            return "a program still uses an old port, or LHPC cannot tell"
        key = _fw.record_hash(record)
        request = {"cleanup": key}
    else:
        return ""
    if "candidate" in request and not rendered.ok:      # the disk does not take the script: ask for nothing
        return rendered.summary
    why = refusal(svc, st) if background else ""
    if why and not (why == _DRIFT and svc._fw_applied_candidate()):      # those rules are verified again
        return why
    answer = " ".join(ask(request, wait_s=end - time.monotonic()).split())[:500]
    after = svc.firewall_status()
    done = after["config_ok"] and after["live_ok"] and not ("cleanup" in request and after["transitional"])
    if done:
        runtime_fs.unlink(svc._paths, svc._paths.under(*_REFUSED))
    elif answer and not answer.startswith(tuple(w.strip() for w in _fw.NOT_NOW)):
        runtime_fs.atomic_write(svc._paths, svc._paths.under(*_REFUSED),
                                json.dumps({"for": key, "why": answer}), 0o600)
    if "candidate" in request and after["config_ok"] and after["live_ok"] and after["transitional"]:
        return _locked(svc, background, end)     # the same pass removes the old openings and blocks if no port is in use
    return "" if done else answer or "the firewall helper gave no answer"


def _kept_ports_in_use(svc, record) -> bool:
    """A port the transition keeps open or blocked still has a listener others can reach, or that cannot be told
    (a UDP port, an unreadable record or socket table). On a blocked SSH port only sockets of LHPC's own user, whose
    programs the stacks are, and those whose user was not read count: sshd stays there, so the block would stay too."""
    try:
        live = svc._system.procfs.tcp_listeners()
        ssh = open_ports.ssh_ports(svc.config().firewall, svc._system.etc_root)
        own = [s for s in live if s.port not in ssh or s.uid in (None, os.getuid())]
        return not live or any(                    # an unreadable table answers [] too
            e["proto"] != "tcp" or not all(svc.scope_is_loopback(sc) for sc in svc.listener_scopes(e["port"], socks))
            for kept, socks in ((record["old_allow"], live), (record["old_drop"], own)) for e in kept)
    except Exception:
        return True


def script_holds(svc, path, text) -> bool:
    """Whether the regular file at `path` is already exactly this text."""
    try:
        return runtime_fs.read_text_regular(svc._paths, path) == text
    except (OSError, PathContainmentError):
        return False


def shown_candidate(svc, st) -> tuple:
    """(candidate, built) for the Firewall page: the one the status `st` built, else the saved settings' own though
    the status found them invalid. Not built: no rows are known, the page shows no policy and no form, `line` why."""
    try:
        return st.get("candidate") or svc.firewall_candidate(), True
    except Exception:
        return {"mode": svc.config().firewall.mode, "endpoints": [], "proxy_ingress": [], "ap": {}}, False


def advice(svc, st) -> tuple[str, str]:
    """(who applies a change, the apply command if that takes it now, else ""), for Home, the Firewall page and `lhpc
    firewall`."""
    if error := st.get("settings_error"):
        return (f"LHPC cannot build the rules from the saved settings: {error}. Fix that first; until then LHPC "
                "applies no change. Do not run the apply command."), ""
    if st.get("operation_pending"):
        return ("A firewall operation is in progress or was interrupted. Run the apply command only if the operation "
                "has stopped and this status persists."), svc._fw_apply_lines()[0]
    if not ready(svc):
        from . import ap_network  # it reaches this module through the service
        gap = ap_network.rules_off(svc, svc.config().firewall)
        return ((f"{gap[0]} Switch them on first ({gap[1]}). " if gap else "")
                + "Run the apply command once, then LHPC applies changes itself."), svc._fw_apply_lines()[0]
    why = refusal(svc, st)
    if not why and st.get("config_ok") and not st.get("live_ok"):      # a pass asks for nothing then
        why = "the live rules are not verified"
    if why and st.get("config_ok") and st.get("live_ok"):              # only the cleanup is left
        return (f"Old openings or blocks are not removed automatically: {why}. Run the cleanup command on the Firewall "
                "page."), ""
    if why:
        return f"Not applied automatically: {why}. Run the apply command.", svc._fw_apply_lines()[0]
    if not st.get("config_ok"):
        return "Not applied yet: LHPC asks for it in its next maintenance pass.", ""
    if st.get("transitional"):
        return ("LHPC removes the old openings and blocks itself when it can establish that none of their ports is "
                "still in use, normally within 5 minutes."), ""
    return "LHPC applies changes itself.", ""


def can_apply(svc, st) -> bool:
    """Whether the Firewall page offers its Apply button: LHPC can ask the helper, and the rules can be built; also when
    nothing is owed. Not while the live rules of the saved settings are not verified: a pass asks for nothing then, and
    `advice` says why there is no button."""
    return ready(svc) and st.get("candidate") is not None and bool(st.get("live_ok") or not st.get("config_ok"))


def apply_now(svc) -> ActionResult:
    """The Apply button: one pass, then what the status says after it, and first why this pass stopped where the status
    does not say it. It asks again for what the helper refused."""
    def applied(st):
        return bool(st.get("config_ok") and st.get("live_ok"))
    before = svc.firewall_status()
    why = svc.firewall_auto_pass()
    st = svc.firewall_status()
    said = advice(svc, st)[0]
    details = [said] if not why or why in said else [f"{why[0].upper()}{why[1:]}.", said]
    if not applied(st):
        return ActionResult(False, "LHPC did not apply the saved firewall settings.", details=details)
    were = "were already" if applied(before) else "are"
    cleaned = before.get("transitional") and not st.get("transitional")
    return ActionResult(True, f"The saved firewall settings {were} applied and verified."
                        + (" The old openings and blocks are removed." if cleaned else ""),
                        details=details if st.get("transitional") else [])


def refusal_note(svc, st) -> str:
    """The sentence a refused start or webserver apply adds: why there are no rules to apply, or why the helper refused."""
    if error := st.get("settings_error"):
        return f" LHPC cannot build the rules from the saved settings: {error}."
    why = "" if st.get("config_ok") and st.get("live_ok") else refusal(svc, st)
    return f" LHPC did not apply it itself: {why}." if why else ""
