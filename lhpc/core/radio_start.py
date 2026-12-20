"""The start plan of one radio's daemon (stage L5): the hardware list, the radio's settings and the /proc scan composed
into the daemon's run params or a refusal. Unused until the wiring table lands (B4-D7); launch, verify (READY, ID=,
BOUND=) and the exit actions stay with the wiring. A module of its own, so the service family keeps its line budget.
"""
from __future__ import annotations

import dataclasses
import os
import re
import time

from . import (
    commands,
    daemon_control,
    daemon_params,
    instances,
    known_bands,
    meshcore_mode,
    procident,
    proxy_rerender,
    radio_daemon,
    radio_data,
    radio_models,
    radios,
    restart_required,
    reticulum_members,
    rflog,
    runtime_fs,
    validators,
    web_client,
)
from . import config as cfgmod
from .config import ConfigError
from .model import UP_STATES, RunState, SourceState
from .paths import PathContainmentError
from .service_base import ActionResult


def start_plan(svc, rid: str) -> tuple:
    """L5 (unused until the wiring table lands, B4-D7): what a start of radio `rid`'s daemon would launch, from
    the hardware list alone. Returns (params, refusal, notes): `params` the daemon's run params
    (radio_daemon.daemon_params) or None, `refusal` the reason it may not start or "", `notes` what its settings
    dropped (a grant given on another band). Launch, verify (READY, ID=, BOUND=) and the exit actions stay with the wiring."""
    state = radios.load(svc._paths)
    if not state.startable:
        why = "; ".join(state.reasons) if state.reasons else "no hardware list (config/radios.toml)"
        return None, f"the hardware list is {state.kind}: {why}", ()
    radio = next((r for r in state.radios if r.id == rid), None)
    if radio is None:
        return None, f"radio {rid} is not in the hardware list", ()
    if not radio.enabled:
        return None, f"radio {rid} is disabled", ()
    model = radio_models.load()[radio.model]
    try:
        settings = _settings(svc, radio, model)
    except ValueError as exc:
        return None, str(exc), ()
    refusal = radio_daemon.start_refusal(radio, _daemon_procs(svc)) or usb_precheck(radio, model, svc._system) or ""
    rf_log = svc._resolved_param_value("daemon", "run", svc.DAEMON_ID, rflog.RF_LOG_PARAM, radio.band,
                                       daemon_inst(radio.id, radio.band))   # K8f S4-4c: this radio's daemon store
    port = ""
    if model.transport != "spi":                       # DEC-W35: the daemon opens the stick by its port now
        port, why = stick_port(radio.usb_serial, radio.usb_port, _scan(svc))
        refusal = refusal or (f"{radio.id}: {why}" if why else "")
    params = radio_daemon.daemon_params(radio, model, settings, rf_log=rf_log, usb_port=port)
    return params, refusal, settings.notes


def launch_plan(svc, rid: str) -> tuple:
    """start_plan for the launch itself (package item 26): the plan, then the radio's RF log directory (ensure_rf_dir)
    created right before its daemon is spawned, only for a plan with no refusal. A plan alone writes nothing."""
    params, refusal, notes = start_plan(svc, rid)
    if params is not None and not refusal:
        refusal = ensure_rf_dir(svc, rid)
    return params, refusal, notes


def _settings(svc, radio, model):
    """The radio's resolved settings (radios.radio_settings) from its row alone; ValueError as radio_settings raises
    it."""
    defaults = {"txmode": "managed", "cadmon": "off", "cadrssi": "-90", "hipower": "off"}   # manifest defaults
    return radios.radio_settings(radio, model, defaults)


def row_dp(svc, rid: str) -> dict:
    """W5-6/W5-7: the daemon params of radio `rid`'s row (`dp_*`), which its daemon gets after READY and on Apply under
    an instance's own set (DEC-W384az). {} for no such radio, or settings that do not resolve (its start is
    refused)."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    model = radio_models.load().get(row.model) if row else None
    if model is None:
        return {}
    try:
        return dict(_settings(svc, row, model).dp)
    except ValueError:
        return {}


def ensure_rf_dir(svc, rid: str) -> str:
    """LEG-D32: the radio's RF log directory `logs/<rid>/` exists before its daemon starts, because the daemon opens
    `--rflog-path` at init and exits when it cannot. "" when it is there or was created; else the refusal. It is
    judged as rflog.radio_dir_state judges it: PRESENT is used; ABSENT is created as a real directory under the
    contained logs/ (runtime_fs: no component is followed through a link); UNKNOWN (an escaping or dangling
    logs/ link, a file, an unreadable path) is refused and nothing is created."""
    job = f"{rid}/rf-daemon.log"
    state = rflog.radio_dir_state(svc._paths, job)
    if state == rflog.PRESENT:
        return ""
    if state != rflog.ABSENT:
        return f"{rid}: logs/{rid} cannot hold its RF log (a link, a file or unreadable); fix or remove it"
    try:
        runtime_fs.mkdir(svc._paths, "logs", rid)
    except (OSError, PathContainmentError) as exc:
        return f"{rid}: logs/{rid} cannot be created for its RF log: {exc}"
    return "" if rflog.radio_dir_state(svc._paths, job) == rflog.PRESENT else f"{rid}: logs/{rid} is not usable"


def meshtastic_trace(svc, runtime: str, on: bool, rid: str) -> tuple:
    """`(TraceFile, refusal)` for meshtasticd's config (rflog.meshtastic_trace_file). meshtasticd opens the trace at
    start and crashes when logs/<rid>/ is missing (a radio whose daemon never ran), so a path that names an instance's
    directory gets it made first, as the daemon start does (ensure_rf_dir); its refusal is the second value."""
    path = rflog.meshtastic_trace_file(runtime, on, rid)
    return path, (ensure_rf_dir(svc, rid) if path and rid else "")


NO_LIST_TEXT = ("No hardware list: add a USB stick on Add Hardware, or run lhpc hardware <setup> for a HAT (until "
                "then no stack has an instance on a radio)")


def usb_first_list_ok(paths) -> bool:
    """A box with no hardware list and no old [radio] configuration to convert (a fresh PC) may add its first USB
    stick; that add writes the list."""
    return (radios.load(paths).kind == radios.ABSENT
            and radio_daemon.old_config_state(paths) is radio_daemon.Tri.NO)


def no_list_notice(paths) -> str:
    """DEC-W384g: the one line a box without config/radios.toml shows (the console's banner, `lhpc status`), so its
    empty pages and rows are never silent; "" with a list (a broken one names its own reasons elsewhere). With an old
    [radio] configuration, the text of that state (what blocks the first stick)."""
    if radios.load(paths).kind != radios.ABSENT:
        return ""
    old = radio_daemon.old_config_state(paths)
    return (NO_LIST_TEXT if old is radio_daemon.Tri.NO
            else radio_daemon.OLD_CONFIG_TEXT if old is radio_daemon.Tri.YES else radio_daemon.OLD_CONFIG_UNREADABLE)


USB_SETUP_HINT = "set up USB access first: the Hardware section's USB setup (a copy-paste command)"


def _scan(svc):
    """The attached USB devices as the service's System lists them (its sysfs root). A scan that fails reads as a
    listing that cannot be read, as usb_access.scan's own: Home and a start show that reason, never an error page."""
    from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
    try:
        return usb_access.scan(svc._system.sys_root)
    except OSError:
        return usb_access.Scan(usb_access.Probe.UNKNOWN, ())


def stick_port(serial: str, port: str, found) -> tuple:
    """DEC-W35: (port, "") of a USB radio's stick now, or ("", why). A serial is resolved to the port sysfs lists it
    on (the stick may have been replugged anywhere); a serial-less radio's stick is its stored port, which must be
    listed. Start, verify and Detect all use this one answer; `found` is the caller's scan."""
    from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
    if found.listing is not usb_access.Probe.PRESENT:
        return "", "the USB device list cannot be read"
    if serial:
        ports = [d.port for d in found.devices if d.serial.state is usb_access.Probe.PRESENT
                 and d.serial.value[:radios.SERIAL_PREFIX] == serial[:radios.SERIAL_PREFIX]]
        if not ports:
            return "", f"no stick with serial {serial[:radios.SERIAL_PREFIX]} is plugged in"
        if len(ports) > 1:
            return "", f"more than one stick reports serial {serial[:radios.SERIAL_PREFIX]}"
        return ports[0], ""
    if not any(d.port == port for d in found.devices):
        return "", f"no stick is plugged in on port {port}"
    return port, ""


def _is_usb(models, row) -> bool:
    """Radio `row` is a USB stick: a known model that is not a board on the Pi's pins (usb_pin + usb_signature)."""
    m = models.get(row.model)
    return m is not None and m.transport != "spi"


def usb_pin(svc, row, models=None, found=None) -> dict | None:
    """Home's USB pin for radio `row`: None for a board on the Pi's pins (or an unknown model), else whether its stick
    is plugged in, by the start's own answer (stick_port), and the hover text: its port, or why not.
    `models` / `found` (the USB scan): passed in by a caller that asks for several radios."""
    if not _is_usb(models or radio_models.load(), row):
        return None
    port, why = stick_port(row.usb_serial, row.usb_port, _scan(svc) if found is None else found)
    return {"connected": bool(port), "title": f"USB stick on port {port}" if port else why}


def usb_signature(svc) -> str:
    """The dash signature's USB term: `<rid>=<pin title>` of every enabled USB radio, so a stick plugged, pulled or
    moved to another port reloads Home once. One USB scan per call, none without a USB radio."""
    models = radio_models.load()
    usb = [r for r in radios.load(svc._paths).radios if r.enabled and _is_usb(models, r)]
    if not usb:
        return ""
    found = _scan(svc)
    return ",".join(f"{r.id}={usb_pin(svc, r, models, found)['title']}" for r in usb)


def usb_precheck(radio, model, system) -> str:
    """Table P (B5): "" when the radio may start, else the refusal. An SPI row always passes; a USB row is checked
    against the attached sticks and its node's access (usb_flow.start_precheck, which never raises). A node this
    account cannot open adds the USB setup's pointer (P10)."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    effective, _configured, euid = _groups(system)
    v = usb_flow.start_precheck(radio, model, lambda: usb_access.scan(system.sys_root),
                                lambda d: usb_access.node_access(d, effective, euid))
    if v.outcome == "proceed":
        return ""
    return f"{radio.id}: {v.reason}" + (f"; {USB_SETUP_HINT}" if v.copybox else "")


def _no_groups() -> tuple:
    return None, None, -1


def _groups(system) -> tuple:
    """(effective group names, the account's configured group names, euid) for the USB access checks, from the
    System's reader (`System.usb_groups`; the real one: backends.host_usb_groups). A System without one names no
    group: (None, None, -1), which the library reads as UNKNOWN, never a guessed "no access"."""
    return (system.usb_groups or _no_groups)()


def doctor_usb(svc) -> list:
    """Table D (B5): the doctor's USB host findings for the hardware list's rows (usb_flow.doctor_usb_lines, never
    raises); [] without a valid list."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    state = radios.load(svc._paths)
    if state.kind != radios.VALID:
        return []
    models = radio_models.load()
    effective, configured, euid = _groups(svc._system)
    root = svc._system.sys_root
    probes = usb_flow.UsbProbes(
        scan=lambda: usb_access.scan(root), rule_state=lambda: usb_access.rule_state(models, svc._system.etc_root),
        ch341_module=lambda: usb_access.ch341_module(root), ch341_binding=lambda p: usb_access.ch341_binding(p, root),
        plugdev=lambda: usb_access.plugdev(effective, configured), libusb=usb_access.libusb,
        node_access=lambda d: usb_access.node_access(d, effective, euid))
    return usb_flow.doctor_usb_lines(state.radios, models, probes)


def _daemon_procs_once(svc) -> tuple:
    """`_daemon_procs` once per request, for the pages that only show it (every radio card and the hardware list read
    it in one dashboard render). The memo is dropped at every request and around every mutating entry; a start, save
    or bind rule reads /proc itself."""
    return svc._request_memo(("daemon-procs",), lambda: tuple(_daemon_procs(svc)))


def _daemon_procs(svc) -> list:
    """Every process in /proc that is, or cannot be told from, the daemon, as radio_daemon reads it (id / no-id /
    unknown). G2-0.14.0-1 item 2: every pid is judged (the command lines and the /proc listing) from all three sources
    (argv, the exe link, comm). A pid any readable source names as another program is not the daemon (a kernel
    thread, another user's process, G2-D12); one whose three sources are all unreadable while it still exists is
    "unknown", which the start and save rules refuse; one gone by the reads is not counted; a dead pid (procident.pid_dead:
    state Z/X and no thread but the leader, the lifecycle's own rule) holds no radio and is not counted."""

    fs, argvs = svc._system.fs, svc._system.procfs.cmdlines()
    pids = set(argvs) | {int(e) for e in fs.listdir("/proc", 100_000) if e.isdigit()}
    out = []
    for pid in sorted(pids):
        if procident.pid_dead(pid, fs.read_text(f"/proc/{pid}/stat", 512) or "", fs.listdir(f"/proc/{pid}/task", 64)):
            continue                    # a dead pid holds no radio; a Z leader with a live thread counts (G1-ZB1)
        argv = argvs.get(pid)
        exe = fs.readlink(f"/proc/{pid}/exe") or None
        comm = fs.read_text(f"/proc/{pid}/comm", 64) or None
        unread = "EUNREADABLE"          # the readers answer "" for every failure, so an error is only "not read"
        tri = radio_daemon.daemon_entry(exe, "" if exe else unread, argv, "" if argv is not None else unread,
                                        comm, "" if comm else unread)
        if tri == radio_daemon.Tri.YES:
            out.append(radio_daemon.parse_daemon_proc(pid, argv))
        elif tri == radio_daemon.Tri.UNKNOWN and fs.exists(f"/proc/{pid}"):
            out.append(radio_daemon.DaemonProc(pid, "unknown", reason=f"cannot tell whether pid {pid} is the daemon "
                                               "(its command line, exe and comm cannot be read)"))
    return out


def _radio_users(svc, radio) -> list:
    """The users of `radio`, judged per radio and per pid (G1-C49, G1-C51, G1-C53), other than the daemon: each
    instance with a process on it (`<sid>@<rid>`, instances.instance_processes); an instance whose radio left the
    hardware list holds every radio (its band is not known any more); and, fail-safe, a stack with a process no
    instance claims (instances.unclaimed: no token, no record) holds every radio of its bands by its bare id (a
    removal guard stays conservative). A radio without a band, one that left the list, has every band."""
    table = svc._system.procfs.cmdlines()
    procs = instances.instance_processes(svc, table)
    out, bands = set(), {r.id: r.band for r in radios.load(svc._paths).radios}
    for s in svc.stacks():
        if s.main == svc.DAEMON_ID:
            continue
        rids = {rid for sid, rid, _c, _p in procs if sid == s.id}
        out.update(f"{s.id}@{rid}" for rid in rids if rid == radio.id or rid not in bands)
        if (not radio.band or radio.band in (instances.stack_bands(s) or (radio.band,))) and (
                any(instances.unclaimed(svc, c, table, procs) for c in s.components if c.process is not None)
                or (not rids and svc.stack_running(s.id))):
            out.add(s.id)                                # a process no instance claims, or none seen: hold the band
    return sorted(out)


def radio_activity(svc, radio, procs=None) -> list:
    """DEC-W39: what runs on `radio`, the ONE answer the remove's refusal, its confirm page and the card's greyed
    button all use: "its daemon" when its CONF socket answers or a process is (or cannot be told from) its daemon,
    then every running stack _radio_users names. [] = nothing runs on it."""
    daemon = ["its daemon"] if daemon_running(svc, radio, procs) else []
    return [*_radio_users(svc, radio), *daemon]


def daemon_running(svc, radio, procs=None) -> bool:
    """Whether `radio`'s daemon runs, the one answer Remove and Detect use (DEC-W39, DEC-W43): its CONF socket
    answers, or a process is its daemon (`--id <rid>`, a no-id daemon on its band; on any, when
    the radio left the list and its band is not known) or cannot be told from one."""
    procs = _daemon_procs(svc) if procs is None else procs
    if any(p.kind == "unknown" or (p.kind == "id" and p.rid == radio.id) or (
            p.kind == "no-id" and radio.band in ("", p.band)) for p in procs):
        return True
    return daemon_control.read_view(svc._system, radio.id).reachable


def stop_first(rid: str, activity: list, verb: str = "remove") -> str:
    """The line a running radio's card and refusal show: "stop meshcore and stop its daemon, then remove r2"."""
    return " and ".join(f"stop {a}" for a in activity) + f", then {verb} {rid}"


def set_enabled(svc, rid: str, enabled: bool) -> tuple:
    """W257: the list row's Disable / Enable, under the hardware list's lock (W217). (ok, message)."""
    word = "enabled" if enabled else "disabled"
    return _with_list_lock(svc._paths, lambda why: (False, f"Not {word}: {why}"), _set_enabled, svc, rid, bool(enabled))


def _set_enabled(svc, rid: str, enabled: bool) -> tuple:
    """A disable is refused while the radio runs (radio_activity, the answer Remove uses); an enable is the list's
    own save checks' to refuse. Only the row's `enabled` changes."""
    word = "enabled" if enabled else "disabled"
    state = radios.load(svc._paths)
    if state.kind != radios.VALID:
        return False, f"Not {word}: the hardware list is not valid: " + "; ".join(state.reasons)
    row = next((r for r in state.radios if r.id == rid), None)
    if row is None:
        return False, f"Not {word}: there is no radio {rid}"
    if not enabled and (activity := radio_activity(svc, row)):
        return False, f"Not disabled: {stop_first(rid, activity, 'disable')}"
    reasons = radios.save(svc._paths, radios.with_row(state.radios, dataclasses.replace(row, enabled=enabled)))
    if reasons:
        return False, f"Not {word}: " + "; ".join(reasons)
    return True, f"{rid} {word}"


def remove_plan(svc, rid: str) -> dict:
    """What `Remove rid` would do, for the confirm page and the dry run (nothing is written): the row, the
    activity that blocks it, what goes, what stays. `row` None with `reason` when nothing can be removed. A radio that
    left the list (`listed` False) and has old data is removed the same way."""
    revision = radios.revision(svc._paths)        # before the list is read: a change in between makes this plan an old one
    state = radios.load(svc._paths)
    if state.kind != radios.VALID:
        why = ("there is no hardware list" if state.kind == radios.ABSENT
               else "the hardware list is not valid: " + "; ".join(state.reasons))
        return {"rid": rid, "row": None, "reason": why}
    row = next((r for r in state.radios if r.id == rid), None)
    try:
        data = radio_data.find_all(svc._paths, state.radios).get(rid, radio_data.RadioData())
    except radio_data.READ_ERRORS as exc:
        return {"rid": rid, "row": None, "reason": f"the data of {rid} cannot be read: {exc}"}
    listed = row is not None
    if not listed and data == radio_data.RadioData():
        return {"rid": rid, "row": None, "reason": f"there is no radio {rid}"}
    row = row or radios.Radio(rid, "", "", "")               # its id is all that is known: no band counts as every band
    goes = ["its row in the hardware list (config/radios.toml): its daemon settings and its binding"
            + (f" to the stick {row.usb_serial or 'on port ' + row.usb_port}" if row.usb_serial or row.usb_port else "")
            ] if listed else []
    goes += data.files
    if data.page_keys:
        goes.append("the settings of its web pages (config/local.toml)")
    goes += [f"its firewall tick {t} (config/local.toml)" for t in data.ticks]
    goes += [f"{stack} will not be restored at the next boot"
             for stack in sorted({r.get("stack") or r.get("component") or "?" for r in data.records})]
    goes += [f"{other} no longer joins the Reticulum node of {rid}" for other in data.joined]
    stays = ["the box's Reticulum and MeshChat identity and MeshCom's password (one per box)",
             "the stick itself: plugged in, it shows up again as a new stick",
             "the other radios and their stacks"]
    return {"rid": rid, "row": row, "listed": listed, "reason": "", "activity": radio_activity(svc, row), "goes": goes,
            "stays": stays, "warning": _remove_warning(rid, listed), "state": state, "data": data,
            "facts": _remove_facts(row) if listed else {"state": "no longer in the hardware list"},
            "revision": revision}


def _remove_warning(rid: str, listed: bool) -> tuple:
    return (f"This deletes everything of {rid}:" if listed else
            f"{rid} is no longer in the hardware list. This deletes everything left of it:",
            "the settings of its stacks, their node identities and keys, and its logs.",
            "A stack you add again is a new node, and the others must forget the old one.",
            (f"To keep {rid} for later, disable it instead. " if listed else "") + "For a copy, run lhpc backup before you remove it.")


def old_data(svc) -> tuple:
    """(the radio ids that are not in the hardware list and have old data, why that cannot be read or "")."""
    state = radios.load(svc._paths)
    if state.kind != radios.VALID:                         # nothing is removed without a valid list
        return (), ""
    try:
        ids = set(radio_data.find_all(svc._paths, state.radios)) - {r.id for r in state.radios}
    except radio_data.READ_ERRORS as exc:
        return (), str(exc)
    return tuple(sorted(ids, key=lambda rid: int(rid[1:]))), ""


def _remove_facts(row) -> dict:
    """The confirm page's small block: the radio's state and its binding."""
    binding = (f"serial {row.usb_serial}" if row.usb_serial else f"port {row.usb_port} (no serial)" if row.usb_port
               else "SPI (the board's lines)")
    return {"state": "enabled" if row.enabled else "disabled", "binding": binding}


def remove_radio(svc, rid: str, confirm: str, revision: str | None = None):
    """`lhpc hardware remove <rid>` and the card's Remove, under the hardware list's lock. `revision`:
    the hardware list the web page was made from; another one now refuses."""
    return _with_list_lock(svc._paths, lambda why: ActionResult(False, f"{rid}: {why}", data={"reason": "busy"}),
                           _remove_radio, svc, rid, confirm, revision)


def _remove_radio(svc, rid: str, confirm: str, revision: str | None):
    plan = remove_plan(svc, rid)
    if plan["row"] is None:
        return ActionResult(False, f"Not removed: {plan['reason']}", data={"reason": "no-radio"})
    if revision is not None and revision != plan["revision"]:
        return ActionResult(False, "The hardware list changed after this page was opened. Nothing was deleted.",
                            data={"reason": "stale"})
    if plan["activity"]:
        return ActionResult(False, f"{rid} cannot be removed while it runs: {stop_first(rid, plan['activity'])}",
                            data={"reason": "running"})
    details = [f"  [goes] {g}" for g in plan["goes"]] + [f"  [stays] {s}" for s in plan["stays"]]
    phrase = f"remove-{rid}"
    if confirm != phrase:
        return ActionResult(False, f"Not removed (dry run): type the confirm phrase '{phrase}' to remove {rid}",
                            details=[f"  {w}" for w in plan["warning"]] + details,
                            next_commands=[f"lhpc hardware remove {rid} --confirm-phrase {phrase}"],
                            data={"reason": "dry-run"})
    listed, data = plan["listed"], plan["data"]
    if listed and (reasons := radios.save(svc._paths, radios.without(plan["state"].radios, rid))):
        return ActionResult(False, f"Not removed: {'; '.join(reasons)}", data={"reason": "save-refused"})
    failed, notes, commands_ = radio_data.delete(svc, rid, data), [], []
    try:
        in_nginx = rid in proxy_rerender.radios_in_nginx(svc._paths)
    except ValueError:                                 # its config cannot be read: an Apply repairs that
        in_nginx = True
    if in_nginx:
        notes.append(f"nginx may still have a web page of {rid}. Press Apply on the Webserver page, then nginx drops it. "
                     "Until then a new radio may get another id.")
        commands_.append("lhpc webserver apply")
    if listed and data.ticks and svc.firewall_status()["reason"] == "changes-pending":
        notes.append(f"The firewall keeps the rules of {rid} until you apply it again: lhpc firewall --script")
        commands_.append("lhpc firewall --script")
    done = (f"{rid} is out of the hardware list, but not all of its data could be deleted: {'; '.join(failed)}."
            if failed else f"{rid} and all its data removed." if listed else f"All old data of {rid} removed.")
    return ActionResult(not failed, " ".join([done, *notes]), details=details, next_commands=commands_,
                        data={"reason": "data-left"} if failed else {})


_RELOGIN = (" — this account's plugdev membership is granted but takes effect at its next login (log out and in, or"
            " reboot)")
_DENIED_MEMBER = (" — plugdev is effective and the udev rule is current, yet this account still cannot open the stick"
                  " (another udev rule or the device's mode)")


def _access_line(svc, msg: str, no_access: bool) -> tuple:
    """(message, copybox) after an add or a bind: the USB setup box is pointed at only while the setup is still needed
    (the page shows it then); with the rule current and plugdev granted but not yet effective there is no box, so the
    line says the membership takes effect at the next login (W18-1) — only when it is PENDING; an effective member that
    still has no access is told so (G2-R12av6 H21), never to log in again."""
    from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
    if not no_access:
        return msg, False
    effective, configured, _euid = _groups(svc._system)
    rule = usb_access.rule_state(radio_models.load(), svc._system.etc_root)
    member = usb_access.plugdev(effective, configured)
    if usb_access.setup_needed(rule, member):
        return msg, True
    return msg + (_RELOGIN if member is usb_access.Membership.PENDING else _DENIED_MEMBER), False


def _account() -> str:
    import pwd  # noqa: PLC0415 — the Pyodide demo has no pwd
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return ""


def radio_list_lines(svc) -> list:
    """A26: `lhpc hardware`'s radio list, one line per radio of the list: rN, its type (model), band and USB port (his
    four fields), and "disabled" (kept by his word). At most one USB scan, none without a USB row."""
    state = radios.load(svc._paths)
    if state.kind == radios.ABSENT:
        return ["  no hardware list"]
    if state.kind != radios.VALID:
        return [f"  hardware list unreadable: {'; '.join(state.reasons)}"]
    models = radio_models.load()
    usb = {r.id: m for r in state.radios if (m := models.get(r.model)) is not None and m.transport != "spi"}
    found = _scan(svc) if usb else None
    return [f"  {r.id}  {r.model}  {r.band} MHz  {_usb_port_text(r, usb[r.id], found) if r.id in usb else '-'}"
            + ("" if r.enabled else "  disabled")
            for r in state.radios]


def _usb_port_text(row, model, found) -> str:
    """The port a USB radio's stick is on now (stick_port), or why not, never a guess: an unreadable listing, two
    sticks with its serial, an unreadable serial on a stick of the row's model, or not attached."""
    from . import usb_access  # noqa: PLC0415 — usb_access loads lazily
    port, why = stick_port(row.usb_serial, row.usb_port, found)
    if port:
        return port
    if found.listing is not usb_access.Probe.PRESENT:
        return "USB list unreadable"
    if why.startswith("more than one stick"):
        return why
    ids = (model.usb["vid"], model.usb["pid"]) if model.usb else None
    if row.usb_serial and any(d.serial.state is usb_access.Probe.UNKNOWN and (d.vid.value.lower(), d.pid.value.lower()) == ids
                              for d in found.devices):
        return "serial unreadable"
    return "not attached"


def hardware_view(svc) -> dict:
    """B5 Hardware section: the hardware list's rows, each with its daemon's state on its own socket and, for a
    USB row, the sticks it can be bound to (usb_flow.usb_choices); the copybox when a USB row is listed and the
    host setup is not set (usb_access.setup_needed)."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    state = radios.load(svc._paths)
    models = radio_models.load()
    found = _scan(svc)                              # the sticks to bind, and (B) to add as new USB radios
    procs = _daemon_procs_once(svc)                 # one /proc read for every card's Remove (DEC-W39)
    rows = []
    for r in state.radios:
        m = models.get(r.model)
        v = daemon_control.read_view(svc._system, r.id)
        usb = m is not None and m.transport != "spi"
        rows.append({"rid": r.id, "name": r.name, "model": r.model, "band": r.band, "enabled": r.enabled,
                     "transport": m.transport if m else "unknown", "usb_serial": r.usb_serial,
                     "usb_port": r.usb_port, "reachable": v.reachable, "ready": v.ready, "radio_state": v.radio_state,
                     "choices": usb_flow.usb_choices(found, m) if usb else None,
                     "activity": radio_activity(svc, r, procs), "problems": (pr := _problems(r, usb, v, found)),
                     "attention": _attention(pr, [u for u in _radio_users(svc, r)       # an "spi" stack needs no daemon
                                                  if (st := svc.stack(u.partition("@")[0])) is None
                                                  or instances.access(svc, st, u.partition("@")[2]) != "spi"])})
    addable = [(m.id, c) for m in models.values() if m.transport != "spi"
               for c in usb_flow.usb_choices(found, m).items if c.selectable and not _holder(state.radios, c)]
    box = None
    if any(r["choices"] is not None for r in rows):            # W226: only where the USB host setup is not set
        effective, configured, _ = _groups(svc._system)
        if usb_access.setup_needed(usb_access.rule_state(models, svc._system.etc_root),
                                   usb_access.plugdev(effective, configured)):
            box = usb_flow.copybox(svc._paths, _account(), models)
    return {"kind": state.kind, "reasons": list(state.reasons), "rows": rows, "addable": addable, "copybox": box}


def _problems(radio, usb: bool, view, found) -> list:
    """W257: a row's short notes, read-only facts in a fixed order (no Detect, no bus): its daemon offline (enabled,
    the CONF socket does not answer), then its stick not plugged in (no POWER note: the chip range is the limit). A wrong
    band or a USB row with no binding never reaches here: the list's own checks make such a list invalid, and an
    invalid list has no rows."""
    out = ["daemon offline"] if radio.enabled and not view.reachable else []
    if usb:
        _port, why = stick_port(radio.usb_serial, radio.usb_port, found)
        if why.startswith("no stick"):
            out.append(f"stick not plugged in: serial {radio.usb_serial[:radios.SERIAL_PREFIX]}" if radio.usb_serial
                       else f"stick not plugged in on port {radio.usb_port}")
        elif why:
            out.append(why)
    return out


def _attention(problems: list, users: list) -> list:
    """W273: the row's notes that need the operator now, for the dashboard's "Needs attention" banner, taken from
    `problems` (one computation): its daemon offline while a stack on it runs, then its stick not plugged in."""
    out = []
    if "daemon offline" in problems and users:
        out.append(f"daemon offline while {', '.join(users)} need{'s' if len(users) == 1 else ''} it")
    return out + [p for p in problems if p.startswith("stick not plugged in")]


def radio_detail(svc, rid: str):
    """W257: the detail page of radio `rid`: its hardware_view row plus what Remove would do and what to stop first,
    and whether Detect is offered; None when the list holds no such radio (the route's 404)."""
    row = next((r for r in hardware_view(svc)["rows"] if r["rid"] == rid), None)
    if row is None:
        return None
    plan = remove_plan(svc, rid)
    return {**row, "remove": {"facts": plan.get("facts", {}), "activity": plan.get("activity", [])},
            "stop_first": stop_first(rid, row["activity"]) if row["activity"] else "", "detect": True}


def add_hat(svc, model_id: str, band: str, variant: str = "") -> tuple:
    """W257: Add Hardware's HAT row: one SPI radio added to the list, under its lock (W217)."""
    return _with_list_lock(svc._paths, lambda why: (False, f"Not added: {why}"), _add_hat, svc, model_id, band, variant)


def _add_hat(svc, model_id: str, band: str, variant: str) -> tuple:
    """(ok, message). The model must be a board (SPI) model with a variant for `band`; `variant` names it when the
    model has more than one (Uputronics ce0 / ce1), stored as the row's `ce`. The new row takes the
    next free id (radios.next_id) and `<short> <band>`; the list's own checks decide the rest (a claimed pin
    refuses)."""
    state = radios.load(svc._paths)
    if state.kind == radios.ABSENT:
        return False, "Not added: there is no hardware list: set it up first (lhpc hardware <setup>)"
    if state.kind != radios.VALID:
        return False, "Not added: the hardware list is not valid: " + "; ".join(state.reasons)
    models = radio_models.load()
    m = models.get(model_id) if isinstance(model_id, str) else None
    if m is None:
        return False, f"Not added: there is no model {model_id!r}"
    if m.transport != "spi":
        return False, f"Not added: {m.id} is not a board (SPI) model"
    fits = [v for v in m.variants if band in m.bands and (not v.band or v.band == band)]
    if not fits:
        return False, f"Not added: {m.id} has no variant for {band} MHz"
    if not variant and len(fits) > 1:
        return False, f"Not added: {m.id} needs a variant ({', '.join(v.key for v in fits)})"
    v = radios.pick_variant(m, band, variant)          # F4: the one pick Detect uses too
    if v is None:
        return False, f"Not added: {m.id} has no variant {variant!r} for {band} MHz"
    several = bool(variant)                           # G1-C19: an explicit variant is always kept as `ce`
    try:
        rid = radios.next_id(state.radios, svc._paths)
    except ValueError as exc:
        return False, f"Not added: {exc}"
    name = f"{m.short} {band}"
    if any(r.name.casefold() == name.casefold() for r in state.radios):
        name = radios.default_name(state.radios, m)
    row = radios.Radio(rid, name, m.id, band, ce=v.key if several else "")
    # A new radio goes first in the list (its card on Home); the check has it last, as it blames the later row of two.
    reasons = (radios.check((*state.radios, row), models)
               or radios.save(svc._paths, (row, *state.radios), models))
    if reasons:
        return False, "Not added: " + "; ".join(reasons)
    return True, f"{rid} added: {m.id}" + (f" ({v.key})" if several else "") + f" on {band} MHz"


def _holder(rows, choice) -> str:
    """The row that already holds a listed stick: by the serial's first 8 characters, else a serial-less row on
    its port (B4); "" when none."""
    for r in rows:
        if choice.serial and r.usb_serial[:radios.SERIAL_PREFIX] == choice.serial[:radios.SERIAL_PREFIX]:
            return r.id
        if not choice.serial and not r.usb_serial and r.usb_port == choice.port:
            return r.id
    return ""


def _with_list_lock(paths, busy, fn, *args):
    """W217: every read-modify-write of the hardware list runs whole under the interprocess config lock, so two
    overlapping writers (two console requests, or the console and `lhpc hardware`) never both read the same list
    and the last save never drops the other's row. A busy lock is refused with `busy(reason)`; nothing is written."""
    try:
        with cfgmod.config_lock(paths):
            return fn(*args)
    except cfgmod.ConfigLockBusy as exc:
        return busy(f"hardware list not changed — {exc}")


def add_usb(svc, model_id: str, port: str) -> tuple:
    """The Hardware page's add (below), under the hardware list's lock (W217)."""
    return _with_list_lock(svc._paths, lambda why: (False, why, False), _add_usb, svc, model_id, port)


def _add_usb(svc, model_id: str, port: str) -> tuple:
    """0.14.0 B (REL14-D2, DESIGN-AB-v2 §2): add the stick listed on `port` as a new USB radio: the lowest free id,
    the model's only band, the stick's serial (else its port), named `<short> <band>`. Fail-closed: no list, an
    invalid one, an unknown model, a stick not listed or held by a row, no free id, or the list's own save checks
    refuse it. (ok, message, copybox) — copybox when this account cannot open the stick's node."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    state = radios.load(svc._paths)
    if state.kind == radios.ABSENT and not usb_first_list_ok(svc._paths):
        return False, no_list_notice(svc._paths), False          # the old [radio] configuration's own text
    if state.kind not in (radios.VALID, radios.ABSENT):
        return False, "the hardware list is not valid: " + "; ".join(state.reasons), False
    models = radio_models.load()
    m = models.get(model_id) if isinstance(model_id, str) else None
    if m is None or m.transport == "spi":
        return False, f"unknown USB model {model_id!r}", False
    found = _scan(svc)
    choice = next((c for c in usb_flow.usb_choices(found, m).items if c.port == port), None)
    if choice is None:
        return False, f"no stick of {m.id} is listed on port {port}", False
    if not choice.selectable:
        return False, f"the stick on port {port} cannot be added: {choice.why}", False
    if holder := _holder(state.radios, choice):
        return False, f"the stick on port {port} is already {holder}'s: re-bind {holder} in its card instead", False
    if len(m.bands) != 1:
        return False, f"{m.id} runs {len(m.bands)} bands; adding it needs a band choice", False
    # DEC-W21: the stick's chip must answer as the picked model's before anything is written (Detect, on its bus).
    from .radio_detect import run as detect  # noqa: PLC0415 — it loads usb_access
    d = detect.detect_stick(svc, m.id, port)
    if d.outcome != "found":
        return False, "Not added: " + d.line + ("" if d.outcome == "refused" else
                                                " — check the model; nothing was written"), False
    try:
        rid = radios.next_id(state.radios, svc._paths)
    except ValueError as exc:
        return False, f"Not added: {exc}", False
    band = m.bands[0]
    name = f"{m.short} {band}"
    if any(r.name.casefold() == name.casefold() for r in state.radios):
        name = radios.default_name(state.radios, m)
    row = radios.Radio(rid, name, m.id, band, usb_serial=choice.serial, usb_port="" if choice.serial else port)
    reasons = (radios.check((*state.radios, row), models)
               or radios.save(svc._paths, (row, *state.radios), models))
    if reasons:
        return False, "; ".join(reasons), False
    device = next((d for d in found.devices if d.port == port), None)
    effective, _configured, euid = _groups(svc._system)
    access = usb_access.node_access(device, effective, euid) if device else usb_access.Probe.UNKNOWN
    added = f"{rid} added: {m.id} on {band} MHz, " + (f"serial {choice.serial}" if choice.serial
                                                      else f"port {port} (no serial)")
    return (True, *_access_line(svc, added, access is usb_access.Probe.ABSENT))


def bind_usb(svc, rid: str, port: str) -> tuple:
    """The Hardware page's bind (below), under the hardware list's lock (W217)."""
    return _with_list_lock(svc._paths, lambda why: (False, f"{rid}: {why}", False), _bind_usb, svc, rid, port)


def _bind_usb(svc, rid: str, port: str) -> tuple:
    """B5 U-4…U-7: bind radio `rid` to the stick listed on `port` now; (ok, message, copybox). The save is the
    hardware list's own (radios.save); while the radio is in use it is refused, and nothing re-binds by itself."""
    from . import usb_access, usb_flow  # noqa: PLC0415 — usb_access loads lazily
    state = radios.load(svc._paths)
    old = next((r for r in state.radios if r.id == rid), None)
    model = radio_models.load().get(old.model) if old else None
    if old is None or model is None:
        return False, f"there is no USB radio {rid}", False
    found = _scan(svc)
    choice = next((c for c in usb_flow.usb_choices(found, model).items if c.port == port), None)
    if choice is None:
        return False, f"no stick of {model.id} is listed on port {port}", False
    device = next((d for d in found.devices if d.port == port), None)
    effective, _configured, euid = _groups(svc._system)
    access = usb_access.node_access(device, effective, euid) if device else usb_access.Probe.UNKNOWN
    owned = frozenset(r["pid"] for r in svc._lifecycle().owned_records(svc.DAEMON_ID)
                      if svc._lifecycle().verify_owned(r)[0])
    b = usb_flow.bind_choice(state, rid, choice, _radio_users(svc, old), _daemon_procs(svc), owned, access=access)
    if b.outcome != "proceed":
        return False, f"{rid}: {b.reason}", False
    reasons = radios.save(svc._paths, b.radios)
    if reasons:
        return False, f"{rid}: " + "; ".join(reasons), False
    bound = f"{rid} bound to the stick on port {port}" + (f" ({choice.serial})" if choice.serial else "")
    return (True, *_access_line(svc, bound, b.copybox))


def setup_radios(paths, setup_id: str) -> tuple:
    """`lhpc hardware <setup>`'s list write (below), under the hardware list's lock (W217)."""
    return _with_list_lock(paths, lambda why: (False, f"hardware list: not written: {why}"), _setup_radios,
                           paths, setup_id)


def _setup_radios(paths, setup_id: str) -> tuple:
    """0.14.0 (REL14-D2 A): an explicit `lhpc hardware <setup>` also writes the hardware list when there is none:
    one row per band of the catalog setup in band order, each the model whose variant runs that band's preset. It
    runs BEFORE the setup itself is saved; a refused save changes nothing. A list that exists in any state (valid,
    invalid, unreadable, a dangling link) is never touched, and the setup is still saved (the list decides the bands,
    S2). `unset` writes no list. (ok, line)."""
    setup = cfgmod.HW_SETUPS.get(setup_id)
    try:
        present = radios.exists_at_all(radios.path(paths))
    except Exception:                                    # a path refusal: never read as "absent"
        present = True
    if present:
        return True, "hardware list: exists, not changed (config/radios.toml names the radios; the list decides the bands)"
    if setup is None or not setup[1]:
        return True, "hardware list: stays absent (no radio in this setup)"
    models, rows = radio_models.load(), []
    for band, preset in sorted(setup[1].items()):
        hit = [(m, v) for m in models.values() for v in m.variants if v.preset == preset and v.band in ("", band)]
        if len(hit) != 1:
            return False, f"hardware list: not written (preset {preset} on {band} MHz names {len(hit)} model variants)"
        m, v = hit[0]
        several = len([x for x in m.variants if x.band in ("", band)]) > 1
        name = f"{m.short} {band}"                   # the band's own name (default_name follows the model's bands)
        try:
            rid = radios.next_id(rows, paths)
        except ValueError as exc:
            return False, f"hardware list: not written: {exc}"
        rows.append(radios.Radio(rid, name, m.id, band, ce=v.key if several else ""))
    reasons = radios.save(paths, rows, models)
    if reasons:
        return False, "hardware list: not written: " + "; ".join(reasons)
    return True, "hardware list written: " + ", ".join(f"{r.id} {r.name!r} ({r.model}, {r.band} MHz)" for r in rows)


def band_rid(svc, band: str) -> radio_daemon.Target:
    """W1-3/4/5 for the daemon (every radio runs it): the one enabled radio of `band`, or a refusal naming why
    (none, or two or more). A fresh load of the hardware list (W1-10)."""
    state = radios.load(svc._paths)
    return radio_daemon.resolve_target(state, radio_models.load(), lambda _r, _m: True, band=band,
                                       old_config=radio_daemon.old_config_state(svc._paths))


def daemon_radio(svc, rid: str) -> tuple:
    """`--radio rN` of a daemon start, stop or restart (item 16): (the daemon's Instance on that radio, its band, "")
    or (None, "", why) when rN is not an enabled radio of the hardware list."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    if row is None or not row.enabled:
        return None, "", f"{rid} is " + ("not in the hardware list" if row is None else "disabled")
    return daemon_inst(rid), row.band, ""


def daemon_dependents(svc, sid: str, band, inst, stopped_bands) -> list:
    """The dependents a stop of `sid` stops first. For the daemon (`band` not None) by radio, as instance keys
    (radio_dependents): on `band`'s radios, or with band "" on every radio of the list (G1-C18), else, when the list
    names no radio there, by band as before item 16. For any other stack (`band` None): its running dependents."""
    if band is not None:
        bands = [band] if band else sorted({r.band for r in radios.load(svc._paths).radios if r.enabled})
        found = [radio_dependents(svc, b, inst) for b in bands]
        if found and None not in found:
            return list(dict.fromkeys(d for f in found for d in f))         # each key once, in band order
    return svc.stop_dependents(sid, bands=stopped_bands)


def radio_clients(svc, rid: str, sid: str) -> tuple:
    """Item 16 (G1-C18): (the other stacks' running clients, does stack `sid` itself run) on radio `rid`, the radio
    whose retained daemon a start would set: activity on another radio of the band keeps nothing. ([], False) for a
    rid that is no enabled radio of the list (no daemon of it is started or retuned)."""
    _inst, band, why = daemon_radio(svc, rid)
    on = None if why else radio_dependents(svc, band, daemon_inst(rid))
    if on is None:
        return [], False
    return [d for d in on if d.partition("@")[0] != sid], any(d.partition("@")[0] == sid for d in on)


def start_log_name(comp_id: str, band: str = "", rid: str = "") -> str:
    """The one name of a start's captured log (item 16): `start-<comp>[-<band>][-<rid>].log`. Every start that runs
    on a radio names it, a single radio's too, so a second radio on the band never renames a log."""
    return f"start-{comp_id}" + (f"-{band}" if band else "") + (f"-{rid}" if rid else "") + ".log"


def band_rids(paths, band: str) -> list:
    """The enabled radios of `band`, by rid ([] without a list)."""
    return [r[0] for r in view_radios(paths) if r[2] == band]


def post_power(svc, stack_id: str, rid: str) -> str:
    """The POWER instance `<stack_id>@<rid>` applies (its own set over its radio's row over the default,
    `_daemon_param_applies`); "" when `rid` is no enabled radio. The KISS file's `power` and MeshCom's `--txpower`."""
    return svc._daemon_param_applies(stack_id, rid).get("POWER", "")


def power_window(svc, rid: str, sid: str = "") -> tuple:
    """Radio `rid`'s model (power_default_dbm, power_max_dbm): the POWER every stack starts at, at most (USB 14, SPI
    17), and the raised top (the Meshstick's 22, else None = the chip range; None too for a stack `sid` whose own
    config takes at most 20); (None, None) without its row or model."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None) if rid else None
    model = radio_models.load().get(row.model) if row else None
    if not model:
        return None, None
    return model.power_default_dbm, None if "POWER" in daemon_params.OWN_KEYS.get(sid, {}) else model.power_max_dbm


def dp_updates(svc, sid: str, band: str, values: dict, chip, high_power, inherited=None, pwin=(None, None)) -> tuple:
    """The daemon-param edits of a settings save, ({PARAM: canonical value, or "" to clear}, ""), or ({}, why): a
    param not in `values` is left out; a blank clears; a value is validated for the chip, then canonicalised. A radio's
    save keeps each value, a default included; an instance's (`inherited`: what it inherits) clears one equal to what it
    would get anyway, its default else."""
    out = {}
    for name in daemon_params.ALL_PARAMS:
        if name not in values:
            continue
        raw = str(values[name]).strip()
        if raw and (err := daemon_control.validate_set(name, raw, chip, high_power, pwin[1])):
            return {}, f"{name}: {err}"
        canon = daemon_control.canonical_value(name, raw) if raw else ""
        same = inherited is not None and daemon_control.comparable(canon) == daemon_control.comparable(
            inherited.get(name, daemon_params.default_value(sid, band, name, pwin[0])))
        out[name] = "" if same else canon
    return out, ""


def _own_row(svc, sid: str, key: str) -> tuple:
    """(the Config row of an OWN_KEYS `key`, the second key a save of its component alone stores it under; that one wins)."""
    kind, name = ("file" if key.startswith("file_") else "run"), key.removeprefix("file_")
    comp, param, _err = svc._param_ref(sid, kind, name)
    return param, svc._scoped_key(kind[0], comp.id, name)


def card_keys(svc, sid: str) -> set:
    """The keys of `sid`'s settings that only its card shows (OWN_KEYS rows the Config page leaves out): its Reset's, never the
    Settings page's. KISS's and Chat's RX and TX frequency are on the Config page."""
    rows = [(key, *_own_row(svc, sid, key)) for key in daemon_params.OWN_KEYS.get(sid, {}).values()]
    return {k for key, param, scoped in rows if getattr(param, "from_panel", "") for k in (key, scoped)}


def split_freq(svc, sid: str, rid: str) -> tuple:
    """(RX, TX) of instance `<sid>@<rid>`, each stored or default, when the two differ; () for one frequency."""
    if sid not in daemon_params.TX_KEY:
        return ()
    both = []
    for key in (daemon_params.OWN_KEYS[sid]["FREQ"], daemon_params.TX_KEY[sid]):
        kind, name = ("file" if key.startswith("file_") else "run"), key.removeprefix("file_")
        comp, _param, _err = svc._param_ref(sid, kind, name)
        both.append(svc._resolved_param_value(sid, kind, comp.id, name, inst=commands.Instance(rid)))
    return tuple(both) if len({daemon_control.comparable(v) for v in both}) == 2 else ()


def instance_dp(svc, sid: str, rid: str) -> dict:
    """DEC-W384az: the daemon params instance `<sid>@<rid>`'s own set holds (`dp_<PARAM>` in its settings), the ones
    valid for rid's chip and grant; {} for the daemon (its radio's row is its store)."""
    if svc._is_daemon_target(sid):
        return {}
    sid = svc._owner_stack_id(sid)
    stored = cfgmod.load_stack_config(svc._paths, sid, inst=commands.Instance(rid))
    chip, grant, top = chip_family(svc, rid) or "", effective_high_power(svc, rid), power_window(svc, rid, sid)[1]
    own = {}                # the stack's own keys: what their Config row accepts is never replaced, the daemon refuses it by name
    for name, key in daemon_params.OWN_KEYS.get(sid, {}).items():
        param, scoped = _own_row(svc, sid, key)
        try:
            own[name] = daemon_params.own_value(sid, name, validators.validate_param(param, stored.get(scoped, stored.get(key, ""))))
        except validators.ValidationError:
            own[name] = ""                                                   # not a value of that row: its default, as before
    return {name: str(v) for name in daemon_params.ALL_PARAMS if (v := own.get(name, stored.get(f"dp_{name}"))) not in (None, "")
            and name not in daemon_params.APP_SETS.get(sid, ())
            and (name in own or daemon_control.validate_set(name, str(v), chip, grant, top) is None)}


def inherited_dp(svc, sid: str, rid: str) -> dict:
    """What instance `<sid>@<rid>`'s own daemon set inherits: its radio's row (`row_dp`). A SAVE_ONLY stack (Reticulum)
    inherits the row's POWER alone, at most its profile's band value (the interface's cap), so it never sends above
    the radio's POWER; every other row stays its profile's (CADIDLE etc., plan reti v21 §1d G1 row 180 B1)."""
    row = row_dp(svc, rid)
    if svc._is_daemon_target(sid):
        return row
    if sid not in daemon_params.SAVE_ONLY:      # a stack's radio values are its own; the radio's row gives LBT and POWER
        own = {*daemon_params.RADIO_PARAMS[:-1], *daemon_params.OWN_KEYS.get(sid, {}), *daemon_params.APP_SETS.get(sid, ())}
        preset = svc._resolved_param_value(sid, "file", "meshcore-node", "preset", inst=commands.Instance(rid)) if sid == "meshcore" else ""
        return {**{n: v for n, v in row.items() if n not in own}, **daemon_params.MESHCORE_PRESETS.get(preset, {})}
    cap = daemon_params.default_value(sid, daemon_radio(svc, rid)[1], "POWER")
    return {"POWER": str(min(int(row["POWER"]), int(cap)))} if row.get("POWER") and cap else {}


def panel_dp(svc, sid: str, rid: str) -> dict:
    """THE daemon overrides of instance `<sid>@<rid>`: its own set over what it inherits — what its panel shows, its
    start applies and (SAVE_ONLY) its interface's section renders."""
    return {**inherited_dp(svc, sid, rid), **instance_dp(svc, sid, rid)}


def dp_target(svc, target: str, rid: str) -> tuple:
    """(owner stack, is the daemon, rid's band, "") of `target`'s daemon settings on radio `rid`, or ("", False, "",
    why): rid is no enabled radio, or `target` is no daemon client able to run on it (a SAVE_ONLY or APP_APPLIED stack:
    only on the daemon backend)."""
    _inst, band, why = daemon_radio(svc, rid)
    sid, is_daemon = svc._owner_stack_id(target), svc._is_daemon_target(target)
    if not why and not is_daemon and not (daemon_params.is_client(sid) and rid in instances.radios_able(svc, sid)):
        why = f"{target} has no daemon parameters on {rid}"
    if (not why and sid in daemon_params.SAVE_ONLY | daemon_params.APP_APPLIED
            and instances.access(svc, svc.stack(sid), rid) != "daemon"):
        why = f"{sid}@{rid} uses backend spi: its radio settings are on its Config page"
    return (sid, is_daemon, band, "") if not why else ("", False, "", why)


def _panel_rows(svc, sid: str, rid: str, band: str, dp=None) -> list:
    """The panel rows of `<sid>@<rid>`: `dp` (a set not saved yet) or its own set, over what it inherits."""
    own = instance_dp(svc, sid, rid) if dp is None else dp
    return daemon_params.stack_view(sid, band, {**inherited_dp(svc, sid, rid), **own}, chip_family(svc, rid) or "",
                                    effective_high_power(svc, rid), *power_window(svc, rid, sid))


def panel_section(svc, sid: str, rid: str, dp=None, raw: bool = False) -> tuple:
    """({section key: value}, "") of instance `<sid>@<rid>` for its config file — its panel's rows (the same function the
    panel shows; `dp`: a set not saved yet instead of its own; `raw`: FREQ and BW as shown) — or ({}, why) when it has no
    panel there or, for Reticulum, its POWER is below the interface's floor (refused, never raised: that would send above
    the radio's POWER)
    or its PREAMBLE is outside the interface's range (an owner's refusal fails the node's render, a member's leaves
    that member out)."""
    _sid, _is_daemon, band, why = dp_target(svc, sid, rid)
    if why:
        return {}, why
    section, floor = daemon_params.section_values(_panel_rows(svc, sid, rid, band, dp), raw), daemon_params.RETICULUM_MIN_POWER
    if sid in daemon_params.SAVE_ONLY and section.get("txpower") and int(section["txpower"]) < floor:
        return {}, (f"{rid}'s POWER {section['txpower']} dBm is below Reticulum's minimum {floor} dBm — set POWER "
                    f"{floor} or more on the radio or on Reticulum's panel")
    lo, hi = daemon_params.RETICULUM_PREAMBLE
    if sid in daemon_params.SAVE_ONLY and section.get("preamble") and not int(lo) <= int(section["preamble"]) <= int(hi):
        return {}, (f"Reticulum's PREAMBLE {section['preamble']} symbols on {rid} is outside {lo}–{hi} — set PREAMBLE "
                    f"{lo}–{hi} on Reticulum's panel")
    return section, ""


def _save_only_gate(svc, sid: str, rid: str, edits: dict) -> tuple[str, list, bool]:
    """A SAVE_ONLY panel Save (plan v22 §8.3 B2b): (why not, the changed params, `rid` owns the running node). While the
    node runs on or with `rid`, its would-be section passes the interface's own check BEFORE the commit; the owner's
    interface keeps the section it started with, so the owner gets the restart-required marker (first: a failed write
    leaves a safe-side marker); a member reloads after the commit (the caller). A would-be section that does not
    render (its POWER below the floor, its PREAMBLE outside 6–512) is refused, running or not; one that did not render
    before counts as changed.
    Nothing changed: nothing to check."""
    after = {n: v for n, v in {**instance_dp(svc, sid, rid), **edits}.items() if v}
    (new, new_why), now = panel_section(svc, sid, rid, after), panel_section(svc, sid, rid)[0]
    if new_why:
        return new_why, [], False
    changed = [f"dp_{n}" for n, k in daemon_params.SECTION_KEYS.items() if now.get(k) != new.get(k)]
    if not changed:
        return "", [], False
    why, owner = reticulum_members.panel_refusal(svc, rid, new)
    if not why and owner:
        why = mark_ceiling_restart(svc, rid, [sid], cfgmod.apply_config_transaction, changed)
    return why, changed, owner


def params_view(svc, target: str, rid: str) -> dict:
    """DEC-W384az: the daemon settings panel of `target` on radio `rid`: the daemon's own shows rid's row dp_* over the
    defaults; a client stack's its instance set `<sid>@<rid>` over what it inherits over its defaults (`panel_dp`: what
    its start applies; SAVE_ONLY: what its interface's section renders, Save only). {} when `dp_target` refuses."""
    sid, is_daemon, band, why = dp_target(svc, target, rid)
    if why:
        return {}
    able = None if is_daemon else set(instances.radios_able(svc, sid))
    choose = [r for r in view_radios(svc._paths) if able is None or r[0] in able]     # the radios this panel can show
    save_only, app_applied = sid in daemon_params.SAVE_ONLY, sid in daemon_params.APP_APPLIED
    return {"stack": target, "band": band, "rid": rid, "is_daemon": is_daemon, "save_only": save_only,
            "app_applied": app_applied, "can_apply": not (save_only or app_applied)
            and (is_daemon or _apply_open(radio_clients(svc, rid, sid))), "radios": choose,
            "high_power": svc.high_power_state(band, daemon_control.read_view(svc._system, rid), rid),
            "rows": _panel_rows(svc, sid, rid, band),
            "setter": daemon_params.setter(sid) if sid in daemon_params.APP_SETS else ""}


def _apply_open(clients) -> bool:
    """G1-K8D N2: an app instance's Apply is open while it runs on its radio and no other stack's instance does — the
    same two answers of radio_clients the Apply itself checks."""
    others, runs = clients
    return runs and not others


def apply_result(rid: str, data: dict, details: list):
    """What an Apply live of radio `rid` reports from its `data`: ok when every attempted SET landed. An at-start POWER as
    the only change of the daemon's page (nothing sent, nothing saved) is not ok."""
    where, n, applied, failed = f"on {rid} ({data['band']} MHz)", len(data["attempted"]), data["applied"], data["failed"]
    if n == 0 and not data["persisted"]:
        return ActionResult(False, details[0], data=data)
    if n == 0:
        return ActionResult(True, f"no daemon parameters to apply {where}", data=data)
    if not failed:
        return ActionResult(True, f"applied {n}/{n} {where} ({len(data['confirmed'])} confirmed, "
                            f"{len(data['sent_unconfirmed'])} sent-unconfirmed)", details=details, data=data)
    if not applied:
        return ActionResult(False, f"FAILED to apply any of {n} daemon params {where} (saved profile unchanged)",
                            details=details, data=data)
    return ActionResult(False, f"PARTIAL: applied {len(applied)}/{n}, {len(failed)} FAILED on {data['band']} MHz "
                        "(saved profile unchanged)", details=details, data=data)


def reset_values(svc, target: str, rid: str) -> dict:
    """What "Reset to defaults" saves: nothing of its own ("" clears); a client stack's LBT rows: the stack's defaults,
    so a value saved for the whole radio does not come back. Its POWER falls back to the one saved for the radio
    (an OWN_KEYS one: to the stack's default). A greyed row (APP_SETS) is left blank, as the save drops it."""
    sid, is_daemon, band, why = dp_target(svc, target, rid)
    lbt = () if why or is_daemon else set(daemon_params.LBT_PARAMS) - set(daemon_params.APP_SETS.get(sid, ()))
    return {n: daemon_params.default_value(sid, band, n) if n in lbt else "" for n in daemon_params.ALL_PARAMS}


def save_params(svc, target: str, rid: str, values: dict, shown: dict | None = None):
    """DEC-W384az: save `target`'s daemon settings on radio `rid`, never applied live. The daemon's own: rid's row (its
    dp_* fields only, under the list's lock, W217). A client stack's: its instance set `dp_<PARAM>` in
    `<sid>@<rid>.toml` (locked merge; other keys survive): only what differs from what the card shows; a changed
    value equal to what it inherits (the row, else the default) clears. A radio value that changes for a running stack
    sets its restart-required marker first, as the Config page does."""
    sid, is_daemon, band, why = dp_target(svc, target, rid)
    if why:
        return ActionResult(False, f"Cannot save the daemon settings of {target} on {rid}: {why}")
    if is_daemon:
        return set_row_dp(svc, rid, None, (target, values))
    left = [n for n in values if n in daemon_params.APP_SETS.get(sid, ())]
    named = [n for n in left if str(values[n]).strip()]
    note = f"{', '.join(named)}: not saved, {daemon_params.setter(sid)} sets {'them' if named[1:] else 'it'}" if named else ""
    values = {n: v for n, v in values.items() if n not in left}
    if note and not values:
        return ActionResult(False, note)
    if sid in daemon_params.SAVE_ONLY and str(values.get("MODE", "")).strip().upper() not in ("", "LORA"):
        return ActionResult(False, f"the daemon settings of {sid}@{rid} not saved: MODE stays LORA for {sid}")
    inherits = inherited_dp(svc, sid, rid)
    edits, err = dp_updates(svc, sid, band, values, chip_family(svc, rid) or "", effective_high_power(svc, rid),
                            inherited=inherits, pwin=power_window(svc, rid, sid))
    if err:
        return ActionResult(False, err)
    own, tx = daemon_params.OWN_KEYS.get(sid, {}), daemon_params.TX_KEY.get(sid)
    for n in (n for n in own if str(values.get(n, "")).strip()):    # the Config row's own limits, for the value as typed
        typed = daemon_control.canonical_value(n, str(values[n]))
        try:
            validators.validate_param(_own_row(svc, sid, own[n])[0], daemon_params.own_value(sid, n, typed, store=True))
        except validators.ValidationError as exc:
            return ActionResult(False, f"the daemon settings of {sid}@{rid} not saved: {n}: {exc}")
    # A value as the card shows it is no change: what is stored stays.
    now, dflt = shown or panel_dp(svc, sid, rid), power_window(svc, rid, sid)[0]
    edits = {n: v for n, v in edits.items() if not str(values[n]).strip() or daemon_control.comparable(str(values[n]))
             != daemon_control.comparable(now.get(n, daemon_params.default_value(sid, band, n, dflt)))}
    gate = _save_only_gate(svc, sid, rid, edits) if sid in daemon_params.SAVE_ONLY else ("", [], False)
    if gate[0]:
        return ActionResult(False, f"the daemon settings of {sid}@{rid} not saved: {gate[0]}")
    if "POWER" in edits and sid in running_ceiling_stacks(svc, rid):
        why = ceiling_change(svc, rid, {sid: edits["POWER"] or inherits.get("POWER", "")},
                             cfgmod.apply_config_transaction)
        if why:
            return ActionResult(False, f"the daemon settings of {sid}@{rid} not saved: {why}")
    unset = {**{n: daemon_params.default_value(sid, band, n, dflt) for n in edits}, **inherits}
    before = {**unset, **instance_dp(svc, sid, rid)}
    changed = [own.get(n, f"dp_{n}").removeprefix("file_") for n, v in edits.items() if n in daemon_params.RADIO_PARAMS
               and (daemon_control.comparable(v or unset[n]) != daemon_control.comparable(before[n])
                    or (n == "FREQ" and split_freq(svc, sid, rid)))]
    runs = (changed and sid not in daemon_params.SAVE_ONLY
            and svc.active_config_consumer(sid, fresh=True, inst=commands.Instance(rid, band=band))[0])
    if runs and (why := mark_ceiling_restart(svc, rid, [sid], cfgmod.apply_config_transaction, changed)):
        return ActionResult(False, f"the daemon settings of {sid}@{rid} not saved: {why}")
    new = {own.get(n, f"dp_{n}"): daemon_params.own_value(sid, n, v, store=True) for n, v in edits.items()}
    try:
        if tx and "FREQ" in edits:
            new[tx] = edits["FREQ"]
        new |= {_own_row(svc, sid, k)[1]: "" for k in list(new) if k in own.values() or k == tx}
        cfgmod.update_stack_config(svc._paths, sid, new, inst=commands.Instance(rid))
    except (OSError, cfgmod.ConfigError, PathContainmentError) as exc:
        return ActionResult(False, f"could not save the daemon settings of {sid}@{rid}: {exc}")
    svc._invalidate_config()
    return ActionResult(True, f"saved the daemon settings of {sid}@{rid}" + (
        " — the Reticulum node runs on it: they take effect at its restart" if gate[2] else "") + (note and f"; {note}"),
        data={"changed": gate[1]})


def _radio_updates(svc, target: str, rid: str, values: dict) -> tuple:
    """(updates, why) of a radio's save, judged on the list as it reads under its lock (G1-C21 B1): the radio's band,
    chip and high-power permission."""
    _inst, band, why = daemon_radio(svc, rid)
    if why:
        return {}, f"Cannot save the settings of {rid}: {why}"
    return dp_updates(svc, svc._owner_stack_id(target), band, values, svc.radio_chip_family(rid), effective_high_power(svc, rid),
                      pwin=power_window(svc, rid))


def effective_high_power(svc, rid: str) -> bool:
    """THE power check (W311, CLEANUP-DESIGN-v13 13.12.2): radio `rid`'s row grant, given on the band the row is on
    now, on a model with a high-power switch (radios.radio_settings). The daemon's argv and every live POWER SET read
    it. False for no such radio and for settings that do not resolve: default denied."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None)
    model = radio_models.load().get(row.model) if row else None
    try:
        return bool(model and _settings(svc, row, model).hipower)
    except ValueError:
        return False


def has_high_power_switch(svc, rid: str) -> bool:
    """Radio `rid`'s model has a high-power switch (radio_models `high_power_switch`); False for no such radio."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None) if rid else None
    model = radio_models.load().get(row.model) if row else None
    return bool(model and model.high_power_switch)


def set_row_fields(svc, rid: str, fields, done: str, restart=()):
    """Write `fields(row)` (row settings, e.g. high_power, read from the row as it is under the lock) into radio
    `rid`'s row and nothing else, under the hardware list's lock (W217). `restart` names the fields its daemon reads
    only at start: a change of one while that daemon runs sets the restart-required marker first (G1-C59). `done` is
    the success summary; `{band}` in it names the row's band."""
    return _with_list_lock(svc._paths, lambda why: ActionResult(False, why), _save_row, svc, rid, fields, done, restart)


def set_row_dp(svc, rid: str, updates, save=None):
    """Write `updates` ({PARAM: value, "" clears}) into the dp_* fields of radio `rid`'s row and nothing else, under
    the hardware list's lock; radios.save checks the whole list and writes it whole.
    `save` = (target, values): the updates of a settings save, validated under that lock (_radio_updates)."""
    return _with_list_lock(svc._paths, lambda why: ActionResult(False, why), _set_row_dp, svc, rid, updates, save)


def _set_row_dp(svc, rid: str, updates, save=None):
    if save is not None:
        updates, why = _radio_updates(svc, save[0], rid, save[1])
        if why:
            return ActionResult(False, why)
    if "POWER" in updates and updates["POWER"] != row_dp(svc, rid).get("POWER", ""):
        # A running stack that inherits the row's POWER (no own dp_POWER) launched its ceiling from the old one.
        heirs = {s: updates["POWER"] for s in running_ceiling_stacks(svc, rid)
                 if not cfgmod.load_stack_config(svc._paths, s, inst=commands.Instance(rid)).get("dp_POWER")}
        why = ceiling_change(svc, rid, heirs, cfgmod._apply_config_transaction_locked)   # the list lock IS the config lock
        if why:
            return ActionResult(False, f"{rid}'s settings not saved: {why}")
    return _save_row(svc, rid, lambda row: {"dp": tuple(sorted({k: v for k, v in {**dict(row.dp), **updates}.items()
                                                                  if v}.items()))},
                     f"saved the daemon settings of {rid}")


def _save_row(svc, rid: str, fields, done: str, restart=()):
    """The one locked row change (the caller holds the list lock): read the row, apply `fields(row)`, check the whole
    list, set the restart-required marker for a changed `restart` field while the radio's daemon runs, write."""
    state = radios.load(svc._paths)
    row = next((r for r in state.radios if r.id == rid), None) if state.kind == radios.VALID else None
    if row is None:
        return ActionResult(False, f"{rid}'s settings not saved: " + (f"{rid} is not in the hardware list"
                                   if state.kind == radios.VALID else "the hardware list does not read back"))
    new, models = dataclasses.replace(row, **fields(row)), radio_models.load()
    rows = radios.with_row(state.radios, new)
    reasons = radios.check(rows, models)
    changed = [f for f in restart if getattr(row, f) != getattr(new, f)]
    if not reasons and changed and daemon_running(svc, row):
        why = _mark_restart(svc, row, changed)            # first: a crash before the write leaves a safe-side marker
        if why:
            return ActionResult(False, f"{rid}'s settings not saved: the restart-required marker failed ({why})")
    reasons = reasons or radios.save(svc._paths, rows, models)
    if reasons:
        return ActionResult(False, f"{rid}'s settings not saved: " + "; ".join(reasons))
    return ActionResult(True, done.format(band=row.band))


def _mark_restart(svc, row, changed) -> str:
    """The daemon's durable restart-required marker for `changed` fields of `row` (one config transaction under the
    held list lock, merged with the marker as it stands); "" when written, or when an unreadable marker already
    demands attention; else why."""
    key = f"{svc.stack_of(svc.DAEMON_ID) or 'daemon'}@{row.id}"        # the radio's own marker (G1-C60-RE)
    if (pre := svc.restart_required(key)) is not None and pre.get("unsafe"):
        return ""
    target = ("state", restart_required.marker_path(svc._paths, key),
              svc.restart_marker_payload(key, list(changed), row.band), 0o600)
    try:                                                 # the list lock IS the config lock, held here (W217)
        cfgmod._apply_config_transaction_locked(svc._paths, [target])
    except (OSError, cfgmod.ConfigError) as exc:
        return str(exc)
    return ""


def view_radios(paths) -> list:
    """Every enabled radio of the hardware list as (rid, name, band), by rid: the per-radio views' chooser."""
    return [(r.id, r.name, r.band) for r in sorted(radios.load(paths).radios, key=lambda r: commands.rid_number(r.id)) if r.enabled]


def daemon_values(svc, stack_id: str, inst) -> dict:
    """The `{daemon:…}` values of instance `inst` of `stack_id`: the POWER it applies to its radio's daemon, the one
    value both the MeshCom bridge's --max-power and the node's --txpower take. {} without a radio."""
    return {"power": post_power(svc, stack_id, inst.rid)} if inst is not None and inst.rid else {}


# The MeshCom bridge's own log lines (meshcom-loraham-bridge 0.3.0): its start, a connection it configured, one it
# refused for a power above --max-power. The last of them since the bridge's start is the radio's state.
_BRIDGE_START = "meshcom-loraham-bridge: listening on "
_BRIDGE_CONFIGURED = "[bridge] XR configured: power "
_BRIDGE_REFUSED = re.compile(r"^(\S{1,40}) \[bridge\] XR CONFIGURE refused: power (-?[0-9]{1,3}) dBm is above "
                             r"--max-power ([0-9]{1,2}) dBm$")


def ceiling_outcomes(svc, comp_id: str) -> list:
    """A running instance of a component launched with `{daemon:power}` (the MeshCom bridge's --max-power) whose last
    XR connection the bridge refused: the node asks more power than the panel's ceiling, so it has NO RADIO until its power
    is set (read from the bridge's own log, never inferred)."""
    stack = svc.stack(sid := svc.stack_of(comp_id) or comp_id)
    comp = next((c for c in stack.components if c.id == comp_id), None) if stack else None
    if comp is None or "{daemon:power}" not in comp.run_argv:
        return []
    life, lines = svc._lifecycle(), []
    for rec in life.owned_records(comp_id):
        if life._original_ceased(rec) or not commands.is_rid(rid := rec.get("rid")):
            continue
        refused = None
        for ln in runtime_fs.tail(life.paths, life.logs_dir() / start_log_name(comp_id, rec.get("band", ""), rid),
                                  lines=400):
            if _BRIDGE_START in ln or _BRIDGE_CONFIGURED in ln:
                refused = None
            elif m := _BRIDGE_REFUSED.match(ln):
                refused = m
        if refused:
            at, asked, cap = refused.groups()
            at = "".join(c for c in at if c.isprintable())[:19]
            lines.append(f"radio: NO RADIO: power above panel — the node asks {asked} dBm, the panel's ceiling is {cap} "
                         f"dBm (the bridge refused it at {at}); set the node's power with: lhpc stack poststart "
                         f"{instances.named(svc, sid, commands.Instance(rid))}")
    return lines


def running_ceiling_stacks(svc, rid: str) -> list:
    """The stacks running on radio `rid` whose launch takes `{daemon:power}` (the MeshCom bridge's --max-power): their
    TX power ceiling is fixed at their start, so a POWER change reaches it only through a restart."""
    _inst, band, why = daemon_radio(svc, rid)
    on = None if why else radio_dependents(svc, band, daemon_inst(rid))
    sids = sorted({d.partition("@")[0] for d in on or ()})
    return [s for s in sids if (st := svc.stack(s)) is not None
            and any("{daemon:power}" in c.run_argv for c in st.components)]


def ceiling_change(svc, rid: str, new: dict, apply) -> str:
    """A POWER change for running stacks with a ceiling on radio `rid` (`new`: stack -> its new own-or-row value, ""
    for the default). Lower than the running ceiling: refused (why), as the bridge would keep the old, higher one until
    a restart (never above the panel on air). Higher: the restart-required marker. "" when allowed. It compares with
    the SAVED POWER, not the ceiling the bridge was launched with: safe, at worst over-restrictive (start at 10, save 15,
    then 12 is refused though the live ceiling is 10; a restart clears it)."""
    band, pdef, raised = daemon_radio(svc, rid)[1], power_window(svc, rid)[0], []
    for sid, value in new.items():
        now, after = post_power(svc, sid, rid), value or daemon_params.default_value(sid, band, "POWER", pdef)
        if now and after and int(after) < int(now):
            return (f"{sid}@{rid} runs with its TX power ceiling at {now} dBm, and a lower POWER takes effect only "
                    f"with a restart: stop it (lhpc stack stop {sid}@{rid}), save, then start it")
        if after != now:
            raised.append(sid)
    return mark_ceiling_restart(svc, rid, raised, apply)


def mark_ceiling_restart(svc, rid: str, sids, apply, params=("dp_POWER",)) -> str:
    """Each `<sid>@<rid>`'s restart-required marker for `params` (its POWER; one config transaction through `apply`,
    merged with the marker as it stands; an unreadable marker already demands attention); "" when written or nothing
    to mark."""
    band = daemon_radio(svc, rid)[1]
    targets = [("state", restart_required.marker_path(svc._paths, key),
                svc.restart_marker_payload(key, list(params), band), 0o600)
               for sid in sids if not (svc.restart_required(key := f"{sid}@{rid}") or {}).get("unsafe")]
    try:
        if targets:
            apply(svc._paths, targets)
    except (OSError, cfgmod.ConfigError) as exc:
        return f"could not mark the stack for restart ({exc})"
    return ""


def radio_dependents(svc, band: str, inst=None):
    """Item 16: the running clients a stop of `band`'s daemons leaves without a daemon, by instance key
    `<stack>@<rid>`, on radio `inst.rid` alone when given, else on each enabled radio of the band; fail-safe, a
    dependent running on the band with no instance told by its token or record by its bare id. None when the
    hardware list names no enabled radio of the band (the band's dependents are then read by band, as before)."""
    rows = {r.id for r in radios.load(svc._paths).radios if r.enabled and r.band == band}
    rids = {inst.rid} if inst is not None and inst.rid else rows
    if not rows or not rids <= rows:
        return None
    daemon_sid = svc.stack_of(svc.DAEMON_ID) or "daemon"
    table = svc._system.procfs.cmdlines()
    procs = instances.instance_processes(svc, table)
    told = {sid for sid, _r, _c, _p in procs}

    def bare(sid):
        """G1-K4B 4: a running dependent is named by its bare id unless every process of it is an instance's: none
        told, or one no instance claims (an instance on another radio does not vouch for it)."""
        stk = svc.stack(sid)
        return sid not in told or stk is None or any(instances.unclaimed(svc, c, table, procs)
                                                     for c in stk.components if c.process is not None)
    out = [s for s in svc.stop_dependents(daemon_sid, bands={band}) if bare(s)]          # fail-safe
    for stk in (instances.stack_as(svc, s, instances.live) for s in svc.stacks()):     # B1 note C3: live
        if stk.id == daemon_sid or not any(svc.DAEMON_ID in c.depends_on for c in stk.components):
            continue
        insts = commands.stack_instances(stk, svc._paths)
        if instances.fixed_ports_only(stk):      # the one node: its owner and each live member on the daemon, members
            own, cfg = instances.recorded_radio(svc._paths, stk.id, rids), svc.stack(stk.id)          # first (R6)
            insts = tuple(commands.Instance(r) for r in sorted({i.rid for i in insts} | instances.recorded(svc, stk.id),
                                                               key=lambda r: (r == own, commands.rid_number(r)))
                          if instances.access(svc, cfg, r) == "daemon")
        for i in insts:
            if i.rid in rids and any(instances.instance_runs(svc, c, i, band) for c in stk.components if c.process):
                out.append(f"{stk.id}@{i.rid}")
    return out


def daemon_units(svc, bands, rid: str = "") -> tuple:
    """Item 16: (the (band, rid) daemons a start makes ready, one per radio, in band then rid order; "") — `rid`
    alone on its band, else every enabled radio of each band. A band without one gives (band, ""), whose launch is
    refused with band_rid's reason (no hardware list, no enabled radio). A `rid` that is no enabled radio of the
    bands is refused: ([], why) (G1-C18), never every radio's start."""
    rows = radios.load(svc._paths).radios
    out = []
    for b in bands:
        on = [r.id for r in sorted(rows, key=lambda r: commands.rid_number(r.id)) if r.enabled and r.band == b]
        out += [(b, rid)] if rid in on else [] if rid else [(b, x) for x in on] or [(b, "")]
    if rid and not out:
        return [], f"{rid} is no enabled radio of {' or '.join(bands)} MHz"
    return out, ""


def daemon_inst(rid: str, band: str = ""):
    """The Instance a radio's daemon launches as, `daemon@<rid>`: its ownership record names the radio, so one radio's
    daemon can be stopped alone (item 16); `band` its radio row's (D3 N3: the launch knows it)."""
    return commands.Instance(rid, band=band)


def ensure_radio(svc, life, stack, comp, unit, label: str, lines: list, *, requested_target: str = "",
                 start_scope: str = "") -> bool:
    """Launch one radio's daemon (`unit` = (band, rid)) and wait for it READY, its lines appended; False when it
    is refused or fails. Stage L5 / item 16: the radio's start plan from the hardware list (--id, --hw from the
    model, the radio's own settings and RF-log path: W7-1, W7-7, W7-8); a band without a radio is refused with
    band_rid's reason. Its record names the radio (daemon_inst)."""
    band, rid = unit
    params, refusal, _notes = launch_plan(svc, rid) if rid else (None, band_rid(svc, band).reason, ())
    if params is None or refusal:
        lines.append(f"  [BLOCKED] daemon on {label}: {refusal}")
        return False
    res = life.start(stack, instances.on_radio(svc, comp, rid),
                     {**svc.stack_config("daemon", inst=(di := daemon_inst(rid, band))), **params}, band=band,
                     requested_target=requested_target, start_scope=start_scope, inst=di)
    base = f"start daemon {rid} --radio {band}"
    if not res.ok:
        lines.append(f"  [fail] {base}: {res.detail}")
        return False
    lines.append(f"  [ok] {base}")
    if not svc._verify_band_up(rid):
        lines.append(f"  [fail] {label}: the daemon did not get ready "
                     "(radio/SPI busy or a stale lock); see its log.")
        return False
    if why := verify_identity(svc, rid):                                    # W3-7: refused, never signalled
        lines.append(f"  [fail] daemon {rid}: {why}")
        return False
    return True


def daemon_claimed(svc, band: str, rid: str) -> bool:
    """Item 16: does an observed daemon process hold radio `rid` (or, with no rid, `band`)? A process with its own
    `--id` holds that radio; one without (a 0.13.x daemon) holds its band; one that cannot be told holds every radio."""
    for p in _daemon_procs(svc):
        if p.kind == "unknown" or (p.kind == "id" and rid and p.rid == rid) or (
                (p.kind != "id" or not rid) and p.band in (band, "")):
            return True
    return False


def own_daemon_runs(svc, band: str) -> bool:
    """Whether a daemon process with the `--id` of `band`'s radio (or of the radio id given) runs, its socket answering or
    not. Stricter than daemon_claimed: a process without `--id`, or one that cannot be told, is no radio's own daemon."""
    rid = daemon_key(svc, band)
    return any(p.kind == "id" and p.rid == rid for p in _daemon_procs(svc))


def read_daemon_radio(svc, band: str, rid: str, view) -> dict[str, str]:
    """The radio params in effect (`GET RADIO`, daemon 1.5.0) for a band `view` read by `svc.daemon_view`: {} when
    the daemon is unreachable, older (no `RADIOERR=` in its STATUS: never asked) or gave no complete reply."""
    if not view.reachable:
        return {}
    return daemon_control.read_radio(svc._system, daemon_key(svc, rid or band), view.status)


def daemon_key(svc, band: str) -> str:
    """The key of a band's daemon sockets (daemon_control.conf_socket), every read and every SET: socket_key."""
    return socket_key(svc._paths, band)


def socket_key(paths, band: str) -> str:
    """The key of a band's daemon SOCKETS (CONF and data): the rid of the band's one enabled radio when the hardware
    list resolves the band (stage L5, `loraconf-<rid>.sock`); the band itself only when there is NO hardware list
    (`loraconf<band>.sock`, which a systemd daemon started without `--id` has in /run/loraham); "" — no socket at all —
    when a list exists and does not resolve the band to one radio (two enabled radios, none, or an invalid list: ledger
    L27), so no read and no SET ever reaches the band form there. A key that is not a band passes through (a radio id)."""
    if not known_bands.is_known(band):
        return band
    state = radios.load(paths)
    if state.kind == radios.ABSENT:                      # no hardware list: the band socket
        return band
    t = radio_daemon.resolve_target(state, radio_models.load(), lambda _r, _m: True, band=band)
    return t.rid if t.outcome == "proceed" else ""


def socket_refusal(paths, band: str, rid: str = "") -> str:
    """Why `band` has no daemon socket (socket_key ""), naming the radios; "" when it has one. With `rid` (K8e): that
    radio's daemon is not running, never the band's radios."""
    if rid:
        return f"the daemon of {rid} is not running — start it first: lhpc stack start daemon@{rid}"
    if not known_bands.is_known(band) or socket_key(paths, band):
        return ""
    state = radios.load(paths)
    t = radio_daemon.resolve_target(state, radio_models.load(), lambda _r, _m: True, band=band)
    reason = t.reason.removesuffix("; name one") + (f"; {radio_daemon.SHARED_BAND_TEXT}"
                                                    if t.kind == radio_daemon.SEVERAL else "")
    return f"the hardware list has no single radio for {band} MHz: {reason}"


def key_for(paths, band: str) -> str:
    """daemon_key from the runtime paths alone (the lifecycle has no service)."""
    if not known_bands.is_known(band):
        return band                                       # a radio id, or a key daemon_control refuses
    t = radio_daemon.resolve_target(radios.load(paths), radio_models.load(), lambda _r, _m: True, band=band)
    return t.rid if t.outcome == "proceed" else band


def rf_path(paths, job: str):
    """The RF log's path under logs/ (W7-8a): a radio's `<rid>/rf-daemon.log` only below a real `logs/<rid>`
    directory, never through a symlinked one; PathContainmentError otherwise, as for any other escape."""
    if not rflog.radio_dir_ok(paths, job):
        raise PathContainmentError(f"logs/{job.split('/', 1)[0]} is not a directory")
    return paths.under("logs", job)


def rf_band(svc, key: str) -> str:
    """The band behind a job's key: a radio id's band from the hardware list, else the key as given."""
    if isinstance(key, str) and key[:1] == "r":
        state = radios.load(svc._paths)
        r = next((x for x in state.radios if x.id == key), None)
        if r is not None:
            return r.band
    return key


def daemon_rf_links(svc, e, band: str) -> list:
    """The dashboard's daemon RF-log links for `band` (W7-8a): rflog.list_jobs over the hardware list, kept to the
    radios of `band`. A logs/ that exists but cannot be listed is one entry naming that (`error`, no job), never
    "no files" (ledger L23); an absent logs/ has no files."""
    state = radios.load(svc._paths)
    try:
        next(svc._paths.under("logs").iterdir(), None)
    except FileNotFoundError:
        pass
    except (OSError, PathContainmentError) as exc:
        return [{"label": "", "target": e.writer, "job": "",
                 "error": f"logs/ cannot be listed ({type(exc).__name__})"}]
    mine = {r.id for r in state.radios if r.band == band} if state.startable else set()
    return [{"label": j.label, "target": e.writer, "job": j.job, "stack": svc.stack_of(e.writer) or e.surface}
            for j in rflog.list_jobs(state.radios if state.startable else ()) if j.key in mine]


def verify_identity(svc, rid: str) -> str:
    """After READY (A:170-176, W3-7): the socket's STATUS must name this radio (`ID=`) and its binding (`BOUND=`);
    the reason it does not, or "". The process on that socket is never signalled for it."""
    status = daemon_control.read_view(svc._system, rid).status
    why = radio_daemon.check_status_id(status, rid)
    if why:
        return why
    state = radios.load(svc._paths)
    radio = next((r for r in state.radios if r.id == rid), None)
    if radio is None:
        return f"radio {rid} is no longer in the hardware list"
    model = radio_models.load()[radio.model]
    port = stick_port(radio.usb_serial, radio.usb_port, _scan(svc))[0] if model.transport != "spi" else ""
    return radio_daemon.check_bound(status, radio, model, port) or ""


def radio_name(paths, band: str) -> str:
    """A band's radio as a message names it (W4-2): its one enabled radio's id; with two or more, the band and
    every radio sharing its key (B4-D39: "868 (radios r1, r2)"); else the band."""
    key = key_for(paths, band)
    rids = [r.id for r in radios.load(paths).radios if r.enabled and r.band == band] if key == band else []
    return f"{band} (radios {', '.join(rids)})" if len(rids) > 1 else key


def claim_key(paths, band: str, prefix: str = "loraham.radio.") -> str:
    """The radio claim key of `band` by name (W4-4): its one enabled radio's id, else the band (key_for)."""
    return f"{prefix}{key_for(paths, band)}"


def row_preset(paths, rid: str) -> str:
    """The daemon preset of radio `rid`'s row (its model variant), "" when it has none (K6: a pin default's)."""
    row = next((r for r in radios.load(paths).radios if r.id == rid), None)
    model = radio_models.load().get(row.model) if row else None
    v = radios.variant(row, model) if model else None
    return v.preset if v else ""


def chip_family(svc, rid: str):
    """W5-2: the chip family of radio `rid` from its row's model variant (the preset its daemon runs with); None when
    the hardware list has no such radio (W400: per radio, no band)."""
    row = next((r for r in radios.load(svc._paths).radios if r.id == rid), None) if rid else None
    model = radio_models.load().get(row.model) if row else None
    v = radios.variant(row, model) if model else None
    return None if row is None else cfgmod.hw_preset_family(v.preset if v else "")


def running_instances_on(svc, rids) -> list:
    """[(stack, instance)] of each instance on a radio of `rids` with a process (instances.instance_processes, any
    component): the one instance-ownership answer for Home's cards and a radio's users."""
    runs = {(sid, rid) for sid, rid, _c, _p in instances.instance_processes(svc, svc._system.procfs.cmdlines())}
    return [(stk, inst) for stk in svc.stacks() for inst in commands.stack_instances(stk, svc._paths)
            if inst.rid in rids and (stk.id, inst.rid) in runs]



def link_kinds(c) -> dict:
    """A component row's link kinds, one rule for the band entries and the instance rows (A23): tunables -> a config
    link; a start log lhpc captures (a non-interactive run) or one it declares -> a log link."""
    return {"configurable": c.show_config_link if c.show_config_link is not None else bool(c.run_params or c.config_file),
            "writes_log": (c.show_log_link if c.show_log_link is not None
                           else bool(c.log_paths) or bool(c.run_argv and not c.interactive))}


def row_version(svc, c, cs) -> str:
    """The installed version of part `c` for its Home row (B12), "" when none is known: the Meshtastic web client's
    recorded version (the one part without a git source whose version lhpc records); a binary install's part its
    manifest pin_tag when the artifact was built from this lhpc's pin of it (its own `binary@<hash>` is the file's
    hash, no version); else the checkout's `git describe` from status (`cs`: the part's ComponentStatus or None)."""
    if c.id == web_client.COMPONENT:
        return web_client.read_provenance(svc._paths).get("web_version", "")
    if cs is None:
        return ""
    if cs.source_state == SourceState.BINARY:
        return c.source.pin_tag if c.source and cs.source_head == c.source.pin_commit else ""
    return cs.source_version


def component_row(svc, c, *, state: str, note: str, interfaces: list, commands: dict, version: str = "") -> dict:
    """One component row of Home's cards (K1, E3-4): the one schema for an instance's rows and the band entries'
    (an orphan's) rows. The caller passes what its scope reads: the instance's or the band's state, note and client
    interfaces, and the run commands of the cards the row shows on (an interactive part's only). `runnable`: the card
    may offer the part's own Run, by the operator surfaces' one rule (optional_role): never a library or firmware, a
    production GPS feed (its position plan starts it) or a test fixture (run deliberately, by name). `kind`: the
    manifest kind (Home labels a library / firmware row by it; `state` stays for the action rules).
    `has_password`: the component declares a UI password file (the row links its Apps Password
    section) — a flag only, no secret file is read for Home. `version`: row_version's answer (the page shows it only
    in a row with nothing else to show)."""
    return {"id": c.id, "name": c.name, "kind": c.kind.value, "optional": c.optional, "runnable": svc.optional_role(c) != "hidden",
            # Interactive components (GUI/CLI/REPL) are run by the operator, never by lhpc: the command to copy.
            "interactive": c.interactive, "commands": commands if c.interactive else {},
            "blocker": svc.install_blocker(c) if c.interactive else "",
            "has_password": bool(c.ui_password_file),
            **link_kinds(c), "state": state, "note": note, "interfaces": interfaces, "version": version}


STARTING_S = 60       # his "first minute": a just-launched part's missing listener reads 'starting', not 'degraded'


def shown_state(svc, comp, run_state, endpoints, rid=None) -> str:
    """B11: the state a Home row shows for an up part (`run_state` RUNNING or DEGRADED, its `endpoints`), the one rule
    for the radio cards' and the band cards' rows: 'booting' while a post-start runner of the part (on `rid`; None =
    any) still applies settings; 'starting' when it is DEGRADED by absent TCP listeners only and its newest main
    launch record (on `rid`; None = any) is less than STARTING_S old; else the state itself. A display word only, like
    'booting': start and stop logic never read it."""
    if svc._component_booting(comp.id, rid):
        return "booting"
    if run_state == RunState.DEGRADED and all(o.spec.kind == "tcp" for o in endpoints or () if not o.present):
        times = [r["launched_at"] for r in svc._lifecycle().owned_records(comp.id, role="", rid=rid)
                 if isinstance(r.get("launched_at"), (int, float))]
        if times and 0 <= time.time() - max(times) < STARTING_S:
            return "starting"
    return run_state.value


def relocate_card_interfaces(rows: list) -> list:
    """F25: move each client interface whose endpoint names a `card_component` from its own row to that row of the
    SAME entry (the manifest guarantees the component is in the stack). ONE rule for both row builders (an instance's
    rows and the band entries'), so no entry keeps the link on the serving component's row. Returns `rows`."""
    by_id = {r["id"]: r for r in rows}
    for r in rows:
        moved = [i for i in r["interfaces"] if i.get("card_component") and i["card_component"] in by_id
                 and i["card_component"] != r["id"]]
        if moved:
            r["interfaces"] = [i for i in r["interfaces"] if i not in moved]
            for i in moved:
                by_id[i["card_component"]]["interfaces"] = by_id[i["card_component"]]["interfaces"] + [i]
    return rows


def card_ident(svc, stk, inst) -> str:
    """F30: the name / call LHPC sets for instance `inst` of `stk`, for the Home card's Running on line: the values of the
    stack's `card_ident` params in their order, empty ones dropped, joined with " · ", each the instance's own saved
    value (the operator callsign fallback and openHop's own file included: `_resolved_param_value`). MeshCore follows
    its RUNNING mode: the chat node's name only while the companion runs, the repeater's name only in repeater modes.
    A failing read gives "" (never breaks the card)."""
    try:
        mode = svc.meshcore_running_mode(inst) if stk.id == meshcore_mode.STACK_ID else ""
        picks = []
        for c in stk.components:
            for kind, params in (("run", c.run_params), ("file", c.config_file.params if c.config_file else ())):
                for p in params:
                    if not p.card_ident:
                        continue
                    if mode and p.name == "node_name" and not meshcore_mode.chat_identity_required(mode):
                        continue
                    if mode and p.name == "repeater_name" and not meshcore_mode.repeater_on(mode):
                        continue
                    picks.append((p.card_ident, svc._resolved_param_value(stk.id, kind, c.id, p.name, inst=inst)))
        return " · ".join(v.strip() for _o, v in sorted(picks, key=lambda t: t[0]) if v and v.strip())
    except Exception:                                   # a card shows no name rather than no card
        return ""


def _live_instances(svc, rids, live: dict, procs):
    """(stack, instance, ids of the parts that run as it) for each instance on a radio of `rids` that runs at least
    one part of `live`, by process membership (`procs`: ONE read of the instances' processes). Home's radio cards and
    the dash signature share this walk, so the rows shown and the rows watched cannot drift."""
    runs = {(sid, rid, comp) for sid, rid, comp, _pid in procs}
    for stk, inst in ((s, i) for s in svc.stacks() for i in commands.stack_instances(s, svc._paths) if i.rid in rids):
        up = {c.id for c in stk.components if (stk.id, inst.rid, c.id) in runs and c.id in live}
        if up:                                           # an instance that runs no component shows nowhere
            yield stk, inst, up


def _instance_state(svc, c, cs, inst, listeners, resolve_owner=True) -> tuple:
    """(shown state, own status) of part `c` running as instance `inst` (`cs`: its snapshot status), judged as the
    core's already_healthy does (G1-C49): RUNNING, or DEGRADED when one of its own TCP listeners is absent (`listeners`:
    the caller's one tcp_listeners() snapshot); own = `cs` with its own endpoints only (G1-B1-PLAN-RE2 B2)."""
    eps = instances.endpoint_statuses(svc, cs, inst, listeners=listeners, resolve_owner=resolve_owner)
    st = RunState.DEGRADED if any(o.spec.kind == "tcp" and not o.present for o in eps) else RunState.RUNNING
    return shown_state(svc, c, st, eps, inst.rid), dataclasses.replace(cs, run_state=st, endpoints=eps)


def shown_signature(svc, snap) -> str:
    """B11: the sorted `<row>=<state>` of every Home row whose shown state is not 'running', for the dash signature:
    the radio cards' instance rows `<stack>@<rid>/<part>` (running_instances' walk and rule: every part of a live
    instance, a part off its `up` "stopped"; presence only, no owner lookups) and the band cards' rows `<part>` (every
    up part of `snap`). A row's flip (degraded -> running, starting ->
    running or -> degraded) changes it, so Home reloads once."""
    live = {cid: st for ss in snap.stacks for cid, st in ss.components.items()}
    procs = instances.instance_processes(svc, svc._system.procfs.cmdlines())
    insts = list(_live_instances(svc, {r.id for r in radios.load(svc._paths).radios}, live, procs))
    listeners = svc._system.procfs.tcp_listeners() if insts else None     # no /proc read without an instance row
    rows = [(f"{stk.id}@{inst.rid}/{c.id}", _instance_state(svc, c, live[c.id], inst, listeners, False)[0]
             if c.id in up else "stopped") for stk, inst, up in insts for c in stk.components]
    rows += [(cid, shown_state(svc, ss.stack.component(cid), st.run_state, st.endpoints)) for ss in snap.stacks
             for cid, st in ss.components.items() if st.run_state in UP_STATES]
    return ",".join(sorted({f"{k}={state}" for k, state in rows if state != "running"}))


def running_instances(svc, band: str, live: dict, procs=None) -> list:
    """Cleanup C7c (W286, W290; K5: decision B out), K1: Home's entry for each instance that runs on a radio of
    `band` (`<sid>@<rid>`, for its own radio's card only), with a row per component of its stack. A row's state is
    process membership, from ONE read of the instances' processes (instances.instance_processes, G1-C51: no second
    probe to race): a component that runs as the instance is judged as the core's already_healthy does (G1-C49):
    RUNNING, or DEGRADED when one of its own TCP listeners is absent, noted in component_note's words; one that does
    not is `stopped` (never another instance's state in `live`), without interfaces. The entry shows while at least
    one of its components runs. `live` is the snapshot's component statuses."""
    from .status import component_note  # noqa: PLC0415 — status cycle
    on, out = {r.id for r in radios.load(svc._paths).radios if r.band == band}, []
    procs = instances.instance_processes(svc, svc._system.procfs.cmdlines()) if procs is None else procs
    listeners = None                                     # one /proc read for every row, only once an instance runs
    for stk, inst, up in _live_instances(svc, on, live, procs):
        listeners = svc._system.procfs.tcp_listeners() if listeners is None else listeners
        rows = []
        for c in stk.components:
            state, note, itfs = "stopped", "", []
            if c.id in up:
                state, own = _instance_state(svc, c, live[c.id], inst, listeners)
                note, itfs = component_note(own), svc._client_interfaces(own, stk.id, inst.rid)
            rows.append(component_row(svc, c, state=state, note=note, interfaces=itfs,
                                      commands=commands_by_radio(svc, c, [inst.rid]) if c.interactive else {},
                                      version=row_version(svc, c, own if c.id in up else live.get(c.id))))
        out.append({"id": instances.key(stk.id, inst), "sid": stk.id, "rid": inst.rid, "name": stk.name,
                    "main": stk.main, "components": relocate_card_interfaces(rows), "multi_band": False,
                    # F29: the MeshCore instance's RUNNING mode (the saved one when the running role is unknown)
                    "mode": svc.meshcore_running_mode(inst) if stk.id == meshcore_mode.STACK_ID else "",
                    "ident": card_ident(svc, stk, inst), "license": stk.license})          # F30, F32
    return out + reticulum_members.member_entries(svc, band)        # B6: the node's member radios, one card each


def band_radios(svc, band: str) -> list:
    """W6-2/W6-3: every enabled radio of `band` in list order, each with its own daemon's view (its rid's CONF
    socket), so two radios of one band are two entries, never one band view; [] without a valid list. `log`: its daemon's
    start log (G1-C28 N3), `radio_state` its radio's (REMOVALS row 11)."""
    out = []
    for r in (r for r in radios.load(svc._paths).radios if r.enabled and r.band == band):
        v = daemon_control.read_view(svc._system, r.id)
        out.append({"rid": r.id, "name": r.name, "model": r.model, "reachable": v.reachable, "ready": v.ready,
                    "radio_state": v.radio_state, "log": start_log_name(svc.DAEMON_ID, band, r.id)})
    return out


def radio_endpoints(paths, specs) -> list:
    """Each `{rid}` endpoint once per enabled radio of the hardware list (W6-2: two radios of one band are two
    entries); none without a valid list. Every other endpoint passes through unchanged."""
    rids = [r.id for r in radios.load(paths).radios if r.enabled]
    return [dataclasses.replace(s, address=s.address.replace("{rid}", rid))
            for s in specs for rid in (rids if "{rid}" in s.address else ("",))]


def client_instance(svc, comp, band: str, inst=None) -> tuple:
    """(instance, refusal) for a component's start (W3, stage L5; item 7c2). The instance `inst` (its radio) is used as
    given. Without one (a band caller until K6), a daemon client (a run param whose value template names `{rid}`)
    runs on the band's first enabled radio; any other component keeps the manifest's template values."""
    if inst is not None and inst.rid:
        return inst, ""
    if not any("{rid}" in str(getattr(p, "default", "") or "") for p in getattr(comp, "run_params", ())):
        return commands.TEMPLATE, ""
    if band and (rid := instances.band_radio(svc._paths, band)):   # no band given: band_rid names the choice
        return commands.Instance(rid), ""
    t = band_rid(svc, band)
    if t.outcome != "proceed":
        return None, f"no radio for its daemon sockets: {t.reason}"
    return commands.Instance(t.rid), ""


ON_BOX = ("match", "dirty", "differs", "unknown", "not-a-repo", "binary")    # a main's source_state: on the box


def stack_installed(svc, stack, statuses) -> bool:
    """`stack` is installed (the Apps page rows, a radio card's Start dropdown): a component runs, its main's source or
    binary is on the box (`unknown`, a failed probe, counts), or a source-less main's fetched artifact is on disk.
    `statuses` = {component id: ComponentStatus}; a sourced main without a status is not installed."""
    if any(statuses[c.id].run_state in UP_STATES for c in stack.components if c.id in statuses):
        return True
    main = stack.main_component
    if main is None or not main.source:
        return main is not None and svc.fetched_artifacts_present(stack.id)
    return main.id in statuses and statuses[main.id].source_state.value in ON_BOX


def installed_stacks(svc, statuses) -> list:
    """The manifest's stacks that are installed (stack_installed), in manifest order."""
    return [s for s in svc.stacks() if stack_installed(svc, s, statuses)]


def overview_entry(svc, row, e: dict) -> dict:
    """DEC-W384bu: radio `row`'s dashboard entry from its band's rows `e` (service._band_entries): its own daemon view,
    the stacks running on it (and, fail-safe, the band's processes no instance claims: rid ""), the stacks startable
    on it (also those running only on another radio of the band), its interactive apps, RF logs and conflicts."""
    rid, band, dv = row.id, row.band, daemon_control.read_view(svc._system, row.id)
    ch = svc.daemon_channel(band, rid) if dv.reachable else {}
    running = [x for x in e["running"] if x.get("rid") in (rid, "", None)]
    here = {x.get("sid", x["id"]) for x in running}                       # an instance's entry: id "<sid>@<rid>"
    elsewhere = [x.get("sid", x["id"]) for x in e["running"] if x.get("rid") and x.get("sid", x["id"]) not in here]
    startable = [x for x in e["startable"] + [e["entries"][sid] for sid in dict.fromkeys(elsewhere) if sid in e["entries"]]
                 if rid in instances.eligible(svc.stack(x["id"]), svc, instances.radios_able(svc, x["id"]))]   # an offer
    interactive = [x for x in e["interactive"] if rid in x.get("on_rids", ()) or "" in x.get("on_rids", ())    # G1-K8D3 N1
                   or (not x.get("on_rids") and rid in instances.eligible(svc.stack(x["id"]), svc,
                                                                          instances.radios_able(svc, x["id"])))]
    up, procs = dv.reachable, _daemon_procs_once(svc)
    own = any(p.rid == rid for p in procs)                                # G1-K8D3 B1: this radio's own process
    told = all(p.kind == "id" for p in procs)
    return {"rid": rid, "name": row.name, "band": band, "model": row.model, "stray": False, "shared_with": [],
            "radios": [x for x in e["radios"] if x["rid"] == rid],
            "daemon": {**e["daemon"], "reachable": up, "occupied": up, "ready": dv.ready, "usable": dv.ready,
                       "process": "running" if own else "stopped" if told else "unknown", "process_up": own,
                       "radio_state": dv.radio_state or None,
                       "state_label": "usable" if dv.ready else "occupied" if up else "offline",
                       **{k: dv.status.get(k.upper()) if up else None for k in ("radio", "txmode", "cadrssi", "cadwait")},
                       "liverssi": ch.get("LIVERSSI") if up else None,
                       "high_power": svc.high_power_state(band, dv, rid)},
            "running": running, "startable": startable, "interactive": interactive, "usb": usb_pin(svc, row),
            "installed_any": e["installed_any"],
            "rflogs": [x for x in e["rflogs"] if not ("/" in (x.get("job") or "") and not x["job"].startswith(rid + "/"))],
            "conflict": svc._radio_competitors(running + [x for x in interactive if x.get("running")])}


def commands_by_radio(svc, comp, rids) -> dict:
    """{rid: the command `comp`'s instance on radio rid runs} for the radio cards `rids` (K8f S4-3, D2-CTX B4, D3 B2: two
    radios of one band are two commands, never one band value); a radio its stack cannot address says why, and so does
    an instance whose settings file does not read (that line instead of its command)."""
    out = {}
    for rid in rids:
        inst, why = instances.copy_of(svc, svc.stack_of(comp.id) or comp.id, rid)
        try:
            out[rid] = svc.manual_start_command(comp, inst) if inst is not None else f"(no run command: {why})"
        except ConfigError as exc:                  # that instance's file does not read: the value says why
            out[rid] = f"(no run command: {exc})"
    return out


def strays(entries) -> list[dict]:
    """The stray rows of service._band_entries (DEC-W384bv): {band, daemon, shared_with, rflogs} each."""
    return [{k: e[k] for k in ("band", "daemon", "shared_with", "rflogs")} for e in entries if e["stray"]]
